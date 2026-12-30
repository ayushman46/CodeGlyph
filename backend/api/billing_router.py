"""Authenticated Team-plan billing endpoints for Razorpay Standard Checkout."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from typing import Literal, NamedTuple
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.auth import get_current_user, limit_requests
from api.repository_state import storage_error_detail
from config import UserRequestLimiter, account_usage_request_limiter, settings
from database import (
    DatabaseConfigurationError,
    Statement,
    assert_turso_schema,
    get_turso_store,
)
from quota import get_account_usage

logger = logging.getLogger(__name__)
router = APIRouter()
# One lock per user: a slow order for one account must not hold up the others.
# An entry disappears by itself once no request is using its lock.
_order_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_PENDING_ORDER_WINDOW = timedelta(minutes=15)
# (connect, read) seconds. The SDK sends no timeout of its own, so every call
# has to pass one or a stalled connection would never return.
_RAZORPAY_TIMEOUT = (5, 15)
# Orders that may hold a payment the browser never reported back. A purchase
# looks further back than the usage check, which runs on ordinary page loads.
_RECONCILE_WINDOW = timedelta(days=30)
_RECONCILE_LIMIT = 5
_USAGE_RECONCILE_WINDOW = timedelta(days=7)
_USAGE_RECONCILE_LIMIT = 3
_USAGE_RECONCILE_TIMEOUT = (2, 3)
_USAGE_RECONCILE_INTERVAL_SECONDS = 30.0
_usage_reconciled_at: dict[str, float] = {}
# With automatic capture a payment can still read 'authorized' for a moment
# after Checkout returns. Re-check briefly before asking the browser to retry.
_CAPTURE_RECHECK_DELAYS: tuple[float, ...] = (1.0, 2.0)
# One order request can ask Razorpay about several earlier orders and open a new
# one, all on the shared server credentials, so each account gets a few a minute.
# Concurrent requests stay allowed: they wait on the user's lock above.
_ORDER_REQUESTS_PER_MINUTE = 10
_order_request_limiter = UserRequestLimiter(_ORDER_REQUESTS_PER_MINUTE, max_concurrent=_ORDER_REQUESTS_PER_MINUTE)
# Shown for any server-side setup problem; the cause goes to the log only.
_PAYMENTS_UNAVAILABLE = "Payments are temporarily unavailable. Try again later."


class BillingConfigurationError(RuntimeError):
    """Raised when Razorpay server credentials are not configured."""


class CreateOrderRequest(BaseModel):
    plan: Literal["team"] = "team"


class VerifyPaymentRequest(BaseModel):
    razorpay_payment_id: str = Field(min_length=1, max_length=128)
    razorpay_order_id: str = Field(min_length=1, max_length=128)
    razorpay_signature: str = Field(min_length=1, max_length=128)


def _timestamp() -> str:
    return datetime.now(UTC).isoformat()


def _require_credentials() -> tuple[str, str]:
    key_id = settings.razorpay_key_id.strip()
    secret = settings.razorpay_key_secret.strip()
    if not key_id or not secret:
        raise BillingConfigurationError(
            "Razorpay is not configured. Set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET on the backend."
        )
    return key_id, secret


def get_razorpay_client():
    """Create the SDK client lazily so the API can still import without secrets."""
    key_id, secret = _require_credentials()
    try:
        import razorpay
    except ImportError as error:  # pragma: no cover - exercised by deployment setup
        raise BillingConfigurationError("The Razorpay SDK is not installed. Install the backend requirements and restart.") from error
    return razorpay.Client(auth=(key_id, secret))


def verify_signature(order_id: str, payment_id: str, signature: str, secret: str) -> bool:
    """Verify the exact server-created order with a timing-safe comparison."""
    payload = f"{order_id}|{payment_id}".encode("utf-8")
    generated = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    # Compare bytes: compare_digest raises TypeError for non-ASCII text, and the
    # signature comes from the caller.
    try:
        return hmac.compare_digest(generated.encode("ascii"), str(signature).encode("utf-8"))
    except (TypeError, ValueError):
        return False


def _is_razorpay_auth_error(error: Exception) -> bool:
    """Recognize SDK auth failures without returning provider internals."""
    message = str(error).lower()
    return any(marker in message for marker in ("authentication", "unauthorized", "invalid api key", "invalid key", "401"))


class PaymentConfirmationUnavailable(RuntimeError):
    """Raised when Razorpay could not be asked about a payment right now."""


def _as_paise(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def _order_lock_for(user_id: str) -> asyncio.Lock:
    """Return this user's lock. Keep the result referenced while it is in use."""
    lock = _order_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _order_locks[user_id] = lock
    return lock


async def _fetch_payment(payment_id: str) -> dict:
    """Read the payment from Razorpay; the browser's word is never enough."""
    client = get_razorpay_client()
    try:
        payment = await asyncio.to_thread(client.payment.fetch, payment_id, timeout=_RAZORPAY_TIMEOUT)
    except Exception as error:
        if _is_razorpay_auth_error(error):
            logger.warning("Razorpay rejected the configured server credentials")
        else:
            logger.warning("Could not fetch the Razorpay payment: %s", type(error).__name__)
        raise PaymentConfirmationUnavailable() from error
    if not isinstance(payment, dict):
        raise PaymentConfirmationUnavailable()
    return payment


async def _fetch_order_payments(order_id: str, timeout: tuple[int, int]) -> list[dict]:
    """List the payments Razorpay holds for one of our orders."""
    client = get_razorpay_client()
    try:
        response = await asyncio.to_thread(client.order.payments, order_id, timeout=timeout)
    except Exception as error:
        # Only Razorpay's own answer counts here, never a network error's text.
        if type(error).__name__ == "BadRequestError" and "does not exist" in str(error).lower():
            # The order belongs to other credentials, for example test keys used
            # before the live ones. It can never be paid on this account, and
            # it must not block a new purchase.
            return []
        logger.warning("Could not list the payments of a Razorpay order: %s", type(error).__name__)
        raise PaymentConfirmationUnavailable() from error
    items = response.get("items") if isinstance(response, dict) else None
    if not isinstance(items, list):
        raise PaymentConfirmationUnavailable()
    return [item for item in items if isinstance(item, dict)]


async def _capture_payment(payment_id: str) -> None:
    """Ask Razorpay to capture an authorised Team payment.

    A failure is only logged. Automatic capture may have won the race, so the
    caller reads the payment again and trusts nothing but its new status.
    """
    client = get_razorpay_client()
    try:
        # The SDK writes the amount into this dict, so pass a fresh one.
        await asyncio.to_thread(
            client.payment.capture,
            payment_id,
            int(settings.team_plan_amount_paise),
            {"currency": "INR"},
            timeout=_RAZORPAY_TIMEOUT,
        )
    except Exception as error:
        logger.warning("Could not capture the Razorpay payment: %s", type(error).__name__)


async def _confirm_captured_payment(payment_id: str, order_id: str) -> None:
    """Allow the grant only for a captured, unrefunded Team payment on this order.

    A payment that is still only authorised after the re-checks is captured
    here once, because the account may not capture automatically.

    Raises HTTPException(400) for a payment that can never qualify,
    HTTPException(409) while Razorpay has authorised but not yet captured it,
    and PaymentConfirmationUnavailable when Razorpay cannot be reached.
    """
    delays = iter(_CAPTURE_RECHECK_DELAYS)
    capture_requested = False
    while True:
        payment = await _fetch_payment(payment_id)
        if str(payment.get("id") or "") != payment_id or str(payment.get("order_id") or "") != order_id:
            raise HTTPException(status_code=400, detail="This payment does not belong to this order.")
        if (
            _as_paise(payment.get("amount")) != int(settings.team_plan_amount_paise)
            or str(payment.get("currency") or "") != "INR"
        ):
            raise HTTPException(status_code=400, detail="This payment does not match the Team plan.")
        status = str(payment.get("status") or "").lower()
        if status == "captured":
            if _as_paise(payment.get("amount_refunded") or 0) != 0:
                raise HTTPException(status_code=400, detail="This payment was refunded, so Team was not activated.")
            return
        if status == "refunded":
            raise HTTPException(status_code=400, detail="This payment was refunded, so Team was not activated.")
        if status == "failed":
            raise HTTPException(status_code=400, detail="This payment failed, so Team was not activated.")
        if status in {"authorized", "created"}:
            delay = next(delays, None)
            if delay is not None:
                await asyncio.sleep(delay)
                continue
            if status == "authorized" and not capture_requested:
                capture_requested = True
                await _capture_payment(payment_id)
                continue
            raise HTTPException(
                status_code=409,
                detail="Razorpay is still confirming this payment. Try again in a few seconds.",
            )
        raise HTTPException(status_code=400, detail="This payment is not complete, so Team was not activated.")


async def _settle_order(store, user_id: str, order: dict, payment_id: str) -> dict | None:
    """Grant Team for a confirmed payment and return the order as now stored.

    Callers must have confirmed the payment with Razorpay first, and must trust
    only the returned row: a concurrent request may have settled the order.
    """
    now = _timestamp()
    # One atomic transaction: the grant happens only while the order is
    # still 'created', and the same transaction marks it 'paid'. A failure
    # can therefore never leave a granted plan next to a replayable order.
    await store.batch([
        Statement(
            "INSERT INTO account_entitlements "
            "(user_id, plan, quota_bytes, status, razorpay_order_id, razorpay_payment_id, updated_at) "
            "SELECT ?, 'team', ?, 'active', ?, ?, ? "
            "WHERE EXISTS (SELECT 1 FROM billing_orders WHERE id = ? AND user_id = ? AND status = 'created') "
            "ON CONFLICT(user_id) DO UPDATE SET plan = 'team', quota_bytes = excluded.quota_bytes, "
            "status = 'active', razorpay_order_id = excluded.razorpay_order_id, "
            "razorpay_payment_id = excluded.razorpay_payment_id, updated_at = excluded.updated_at",
            [
                user_id, settings.team_codebase_bytes, order["razorpay_order_id"], payment_id, now,
                order["id"], user_id,
            ],
        ),
        Statement(
            "UPDATE billing_orders SET status = 'paid', razorpay_payment_id = ?, updated_at = ? "
            "WHERE id = ? AND user_id = ? AND status = 'created'",
            [payment_id, now, order["id"], user_id],
        ),
    ])
    return await store.fetch_one(
        "SELECT status, razorpay_payment_id FROM billing_orders WHERE id = ? AND user_id = ?",
        [order["id"], user_id],
    )


class Reconciliation(NamedTuple):
    granted: bool = False
    # An authorised payment exists that could not be captured yet.
    still_confirming: bool = False
    # Orders Razorpay already took money for; Checkout cannot pay them again.
    closed_order_ids: frozenset[str] = frozenset()


def _is_team_payment(payment: dict, order_id: str) -> bool:
    return (
        bool(payment.get("id"))
        and str(payment.get("order_id") or "") == order_id
        and _as_paise(payment.get("amount")) == int(settings.team_plan_amount_paise)
        and str(payment.get("currency") or "") == "INR"
        and _as_paise(payment.get("amount_refunded") or 0) == 0
    )


def _payment_status(payment: dict) -> str:
    return str(payment.get("status") or "").lower()


async def _unsettled_orders(store, user_id: str, window: timedelta, limit: int) -> list[dict]:
    """This user's recent Team orders that were never marked paid, newest first."""
    return await store.fetch_all(
        "SELECT id, razorpay_order_id FROM billing_orders "
        "WHERE user_id = ? AND plan = 'team' AND status = 'created' "
        "AND amount = ? AND currency = 'INR' AND created_at >= ? "
        "ORDER BY created_at DESC LIMIT ?",
        [user_id, int(settings.team_plan_amount_paise), (datetime.now(UTC) - window).isoformat(), limit],
    )


async def _reconcile_orders(
    store, user_id: str, orders: list[dict], *, allow_capture: bool, timeout: tuple[int, int] = _RAZORPAY_TIMEOUT,
) -> Reconciliation:
    """Grant Team for a payment Razorpay has but the browser never reported.

    ``orders`` must come from ``_unsettled_orders``. Everything else is read
    from Razorpay, and at most one order is settled. Raises
    PaymentConfirmationUnavailable when Razorpay cannot be asked.
    """
    async def settle(order: dict, payment: dict) -> Reconciliation:
        settled = await _settle_order(store, user_id, order, str(payment["id"]))
        if not settled or settled.get("status") != "paid":
            raise HTTPException(status_code=409, detail="This payment could not be recorded yet. Try again in a few seconds.")
        return Reconciliation(granted=True)

    authorized: list[tuple[dict, dict]] = []
    closed: set[str] = set()
    # Look for money already taken on every order before capturing anything.
    for order in orders:
        order_id = order["razorpay_order_id"]
        for payment in await _fetch_order_payments(order_id, timeout):
            status = _payment_status(payment)
            if status in {"captured", "refunded"}:
                closed.add(order_id)
            if not _is_team_payment(payment, order_id):
                continue
            if status == "captured":
                return await settle(order, payment)
            if status == "authorized":
                authorized.append((order, payment))

    if not allow_capture:
        return Reconciliation(still_confirming=bool(authorized), closed_order_ids=frozenset(closed))

    still_confirming = False
    for order, payment in authorized:
        payment_id = str(payment["id"])
        await _capture_payment(payment_id)
        current = await _fetch_payment(payment_id)
        if str(current.get("id") or "") != payment_id or not _is_team_payment(current, order["razorpay_order_id"]):
            continue
        status = _payment_status(current)
        if status == "captured":
            return await settle(order, current)
        still_confirming = still_confirming or status == "authorized"
    return Reconciliation(still_confirming=still_confirming, closed_order_ids=frozenset(closed))


async def _recover_payment_for_usage(store, user_id: str) -> bool:
    """Best-effort recovery on a page load; it must never break the usage read."""
    try:
        _require_credentials()
    except BillingConfigurationError:
        return False
    try:
        orders = await _unsettled_orders(store, user_id, _USAGE_RECONCILE_WINDOW, _USAGE_RECONCILE_LIMIT)
        if not orders:
            return False
        # Page loads are frequent and most open orders are abandoned checkouts,
        # so ask Razorpay about one account only every so often.
        now = time.monotonic()
        for key in [k for k, at in _usage_reconciled_at.items() if now - at >= _USAGE_RECONCILE_INTERVAL_SECONDS]:
            del _usage_reconciled_at[key]
        if user_id in _usage_reconciled_at:
            return False
        _usage_reconciled_at[user_id] = now
        result = await _reconcile_orders(
            store, user_id, orders, allow_capture=False, timeout=_USAGE_RECONCILE_TIMEOUT,
        )
        return result.granted
    except Exception as error:
        logger.warning("Could not check for an unrecorded Team payment: %s", type(error).__name__)
        return False


def _is_recent(created_at: str | None) -> bool:
    if not created_at:
        return False
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    return created >= datetime.now(UTC) - _PENDING_ORDER_WINDOW


@router.get("/account/usage", dependencies=[Depends(limit_requests(account_usage_request_limiter))])
async def account_usage(current_user=Depends(get_current_user)):
    """Return quota information for the signed-in profile only."""
    try:
        await assert_turso_schema()
        store = get_turso_store()
        usage = await get_account_usage(store, current_user.id)
        if usage["plan"] != "team" and await _recover_payment_for_usage(store, current_user.id):
            usage = await get_account_usage(store, current_user.id)
        return usage
    except Exception as error:
        status_code = 503 if isinstance(error, DatabaseConfigurationError) else 502
        detail = storage_error_detail(error, "load your usage", logger)
        raise HTTPException(status_code=status_code, detail=detail) from error


@router.post("/create-order", dependencies=[Depends(limit_requests(_order_request_limiter))])
async def create_order(payload: CreateOrderRequest, current_user=Depends(get_current_user)):
    """Create (or reuse) the fixed ₹300 Team-plan order on the server.

    If an earlier order turns out to be paid already, Team is activated from
    that payment and no new order is opened.
    """
    if payload.plan != "team":  # defensive; Literal validation already enforces this
        raise HTTPException(status_code=422, detail="Unsupported plan.")
    amount = int(settings.team_plan_amount_paise)
    if amount < 100:
        raise HTTPException(status_code=500, detail="The Team plan amount is below Razorpay's minimum order value.")
    try:
        await assert_turso_schema()
        store = get_turso_store()
        key_id, _ = _require_credentials()
        user_lock = _order_lock_for(current_user.id)
        async with user_lock:
            pending = await store.fetch_one(
                "SELECT razorpay_order_id, amount, currency, created_at FROM billing_orders "
                "WHERE user_id = ? AND plan = 'team' AND status = 'created' "
                "ORDER BY created_at DESC LIMIT 1",
                [current_user.id],
            )
            recovered = Reconciliation()
            if pending:
                recovered = await _reconcile_orders(
                    store,
                    current_user.id,
                    await _unsettled_orders(store, current_user.id, _RECONCILE_WINDOW, _RECONCILE_LIMIT),
                    allow_capture=True,
                )
            if recovered.granted:
                return {"already_paid": True, "plan": "team"}
            if recovered.still_confirming:
                raise HTTPException(
                    status_code=409,
                    detail="Razorpay is still confirming your earlier payment. Do not pay again; try again in a few seconds.",
                )
            if (
                pending
                and pending["razorpay_order_id"] not in recovered.closed_order_ids
                and _is_recent(pending.get("created_at"))
                and int(pending.get("amount") or 0) == amount
                and str(pending.get("currency") or "") == "INR"
            ):
                return {
                    "order_id": pending["razorpay_order_id"],
                    "amount": int(pending["amount"]),
                    "currency": pending["currency"],
                    # The public key is safe to return and keeps the browser
                    # in sync with the backend even when a Vite build was
                    # created before its local environment was refreshed.
                    "key_id": key_id,
                }

            receipt = f"team-{uuid4().hex[:24]}"
            order = await asyncio.to_thread(
                get_razorpay_client().order.create,
                {"amount": amount, "currency": "INR", "receipt": receipt},
                timeout=_RAZORPAY_TIMEOUT,
            )
            order_id = str(order.get("id") or "").strip()
            if not order_id:
                raise BillingConfigurationError("Razorpay returned an invalid order response.")
            currency = str(order.get("currency") or "")
            returned_amount = int(order.get("amount") or 0)
            if returned_amount != amount or currency != "INR":
                raise BillingConfigurationError("Razorpay returned an unexpected Team-plan amount.")
            now = _timestamp()
            await store.execute(
                "INSERT INTO billing_orders "
                "(id, user_id, plan, razorpay_order_id, amount, currency, status, created_at, updated_at) "
                "VALUES (?, ?, 'team', ?, ?, ?, 'created', ?, ?)",
                [str(uuid4()), current_user.id, order_id, amount, currency, now, now],
            )
            return {"order_id": order_id, "amount": amount, "currency": currency, "key_id": key_id}
    except HTTPException:
        raise
    except PaymentConfirmationUnavailable as error:
        if error.__cause__ is not None and _is_razorpay_auth_error(error.__cause__):
            logger.warning("Razorpay rejected the configured server credentials")
            raise HTTPException(status_code=401, detail=_PAYMENTS_UNAVAILABLE) from error
        raise HTTPException(
            status_code=503,
            detail="Could not reach Razorpay to check your earlier order. No new order was opened; try again in a few seconds.",
        ) from error
    except (BillingConfigurationError, DatabaseConfigurationError) as error:
        logger.error("Could not create a Team order: %s", error)
        raise HTTPException(status_code=503, detail=_PAYMENTS_UNAVAILABLE) from error
    except Exception as error:
        if _is_razorpay_auth_error(error):
            logger.warning("Razorpay rejected the configured server credentials")
            raise HTTPException(status_code=401, detail=_PAYMENTS_UNAVAILABLE) from error
        logger.exception("Could not create Razorpay order")
        raise HTTPException(status_code=500, detail="Razorpay could not create the order. Please try again.") from error


@router.post("/verify-payment")
async def verify_payment(payload: VerifyPaymentRequest, current_user=Depends(get_current_user)):
    """Activate Team only for a signed payment that Razorpay reports as captured."""
    values = (
        payload.razorpay_payment_id.strip(),
        payload.razorpay_order_id.strip(),
        payload.razorpay_signature.strip(),
    )
    if not all(values):
        raise HTTPException(status_code=400, detail="Payment verification fields are required.")
    try:
        await assert_turso_schema()
        store = get_turso_store()
        _, secret = _require_credentials()
        order = await store.fetch_one(
            "SELECT id, razorpay_order_id, amount, currency, status, razorpay_payment_id FROM billing_orders "
            "WHERE user_id = ? AND razorpay_order_id = ? AND plan = 'team'",
            [current_user.id, values[1]],
        )
        if not order:
            raise HTTPException(status_code=400, detail="This payment order is not valid for your account.")
        if int(order.get("amount") or 0) != int(settings.team_plan_amount_paise) or order.get("currency") != "INR":
            raise HTTPException(status_code=400, detail="This payment order does not match the Team plan.")
        # Use the order id stored on our server, not an untrusted client value,
        # when constructing the HMAC payload.
        if not verify_signature(order["razorpay_order_id"], values[0], values[2], secret):
            raise HTTPException(status_code=400, detail="Payment signature could not be verified.")
        if order.get("status") == "paid":
            if order.get("razorpay_payment_id") != values[0]:
                raise HTTPException(status_code=400, detail="This order has already been verified with another payment.")
            return {"verified": True, "plan": "team"}

        # The checkout signature is issued when a payment is authorised, not
        # when the money is captured, so ask Razorpay before granting anything.
        await _confirm_captured_payment(values[0], order["razorpay_order_id"])

        # A concurrent request may have settled the order first; trust only
        # what is stored now.
        settled = await _settle_order(store, current_user.id, order, values[0])
        if not settled or settled.get("status") != "paid":
            raise HTTPException(status_code=409, detail="This payment could not be recorded yet. Try again in a few seconds.")
        if settled.get("razorpay_payment_id") != values[0]:
            raise HTTPException(status_code=400, detail="This order has already been verified with another payment.")
        return {"verified": True, "plan": "team"}
    except HTTPException:
        raise
    except PaymentConfirmationUnavailable as error:
        raise HTTPException(
            status_code=503,
            detail="Could not reach Razorpay to confirm this payment. Team is not active yet; try again in a few seconds.",
        ) from error
    except (BillingConfigurationError, DatabaseConfigurationError) as error:
        # The person may already have been charged, so never suggest paying again.
        logger.error("Could not verify a Team payment: %s", error)
        raise HTTPException(
            status_code=503,
            detail="Your payment could not be confirmed right now. Do not pay again; try again in a few minutes.",
        ) from error
    except Exception as error:
        logger.exception("Could not verify Razorpay payment")
        raise HTTPException(status_code=500, detail="Payment verification could not be completed. Please try again.") from error
