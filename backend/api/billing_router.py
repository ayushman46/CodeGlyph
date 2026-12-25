"""Authenticated Team-plan billing endpoints for Razorpay Standard Checkout."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.auth import get_current_user
from config import settings
from database import (
    DatabaseConfigurationError,
    Statement,
    assert_turso_schema,
    explain_database_error,
    get_turso_store,
)
from quota import get_account_usage

logger = logging.getLogger(__name__)
router = APIRouter()
_order_lock = asyncio.Lock()
_PENDING_ORDER_WINDOW = timedelta(minutes=15)
# With automatic capture a payment can still read 'authorized' for a moment
# after Checkout returns. Re-check briefly before asking the browser to retry.
_CAPTURE_RECHECK_DELAYS: tuple[float, ...] = (1.0, 2.0)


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
    return hmac.compare_digest(generated, signature)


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


async def _fetch_payment(payment_id: str) -> dict:
    """Read the payment from Razorpay; the browser's word is never enough."""
    client = get_razorpay_client()
    try:
        payment = await asyncio.to_thread(client.payment.fetch, payment_id)
    except Exception as error:
        if _is_razorpay_auth_error(error):
            logger.warning("Razorpay rejected the configured server credentials")
        else:
            logger.warning("Could not fetch the Razorpay payment: %s", type(error).__name__)
        raise PaymentConfirmationUnavailable() from error
    if not isinstance(payment, dict):
        raise PaymentConfirmationUnavailable()
    return payment


async def _confirm_captured_payment(payment_id: str, order_id: str) -> None:
    """Allow the grant only for a captured, unrefunded Team payment on this order.

    Raises HTTPException(400) for a payment that can never qualify,
    HTTPException(409) while Razorpay has authorised but not yet captured it,
    and PaymentConfirmationUnavailable when Razorpay cannot be reached.
    """
    delays = iter(_CAPTURE_RECHECK_DELAYS)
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
            if delay is None:
                raise HTTPException(
                    status_code=409,
                    detail="Razorpay is still confirming this payment. Try again in a few seconds.",
                )
            await asyncio.sleep(delay)
            continue
        raise HTTPException(status_code=400, detail="This payment is not complete, so Team was not activated.")


def _is_recent(created_at: str | None) -> bool:
    if not created_at:
        return False
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    return created >= datetime.now(UTC) - _PENDING_ORDER_WINDOW


@router.get("/account/usage")
async def account_usage(current_user=Depends(get_current_user)):
    """Return quota information for the signed-in profile only."""
    try:
        await assert_turso_schema()
        return await get_account_usage(get_turso_store(), current_user.id)
    except DatabaseConfigurationError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except Exception as error:
        logger.exception("Could not fetch account usage")
        raise HTTPException(status_code=502, detail=explain_database_error(error)) from error


@router.post("/create-order")
async def create_order(payload: CreateOrderRequest, current_user=Depends(get_current_user)):
    """Create (or reuse) the fixed ₹300 Team-plan order on the server."""
    if payload.plan != "team":  # defensive; Literal validation already enforces this
        raise HTTPException(status_code=422, detail="Unsupported plan.")
    amount = int(settings.team_plan_amount_paise)
    if amount < 100:
        raise HTTPException(status_code=500, detail="The Team plan amount is below Razorpay's minimum order value.")
    try:
        await assert_turso_schema()
        store = get_turso_store()
        key_id, _ = _require_credentials()
        async with _order_lock:
            pending = await store.fetch_one(
                "SELECT razorpay_order_id, amount, currency, created_at FROM billing_orders "
                "WHERE user_id = ? AND plan = 'team' AND status = 'created' "
                "ORDER BY created_at DESC LIMIT 1",
                [current_user.id],
            )
            if (
                pending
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
    except (BillingConfigurationError, DatabaseConfigurationError) as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except Exception as error:
        if _is_razorpay_auth_error(error):
            logger.warning("Razorpay rejected the configured server credentials")
            raise HTTPException(status_code=401, detail="Razorpay rejected the server credentials. Check the backend configuration.") from error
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
                    current_user.id, settings.team_codebase_bytes, order["razorpay_order_id"], values[0], now,
                    order["id"], current_user.id,
                ],
            ),
            Statement(
                "UPDATE billing_orders SET status = 'paid', razorpay_payment_id = ?, updated_at = ? "
                "WHERE id = ? AND user_id = ? AND status = 'created'",
                [values[0], now, order["id"], current_user.id],
            ),
        ])
        # A concurrent request may have settled the order first; trust only
        # what is stored now.
        settled = await store.fetch_one(
            "SELECT status, razorpay_payment_id FROM billing_orders WHERE id = ? AND user_id = ?",
            [order["id"], current_user.id],
        )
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
        raise HTTPException(status_code=503, detail=str(error)) from error
    except Exception as error:
        logger.exception("Could not verify Razorpay payment")
        raise HTTPException(status_code=500, detail="Payment verification could not be completed. Please try again.") from error
