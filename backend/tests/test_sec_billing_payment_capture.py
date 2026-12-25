"""Team is granted only for a captured Razorpay payment, in one atomic write.

Regression tests for two billing findings:

* the checkout signature alone used to activate Team, although Razorpay issues
  it when a payment is authorised, not when the money is captured;
* the entitlement grant and the order's 'paid' marker were two separate
  writes, so a failure between them left a granted plan next to an order that
  could be replayed to renew Team for free.

Razorpay is always a MagicMock here; nothing in this module reaches the
network. The store is a real embedded libsql file in a temporary directory.
"""

import asyncio
import hashlib
import hmac
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

SECRET = "test-secret"
USER = SimpleNamespace(id="user-1")
ORDER_ID = "order_test_1"
PAYMENT_ID = "pay_test_1"
BILLING_SCHEMA = Path(__file__).resolve().parents[2] / "turso" / "02_billing.sql"


def _signature(order_id=ORDER_ID, payment_id=PAYMENT_ID):
    return hmac.new(SECRET.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()


def _payment(**overrides):
    payment = {
        "id": PAYMENT_ID,
        "order_id": ORDER_ID,
        "amount": 30_000,
        "currency": "INR",
        "status": "captured",
        "amount_refunded": 0,
    }
    payment.update(overrides)
    return payment


def _client(*responses):
    """A mocked Razorpay SDK client whose payment.fetch returns each response in turn."""
    client = MagicMock()
    client.payment.fetch.side_effect = list(responses)
    return client


class _FailingBatchStore:
    """Delegates to a real store but makes the order update fail inside the batch."""

    def __init__(self, store):
        self._store = store

    def __getattr__(self, name):
        return getattr(self._store, name)

    async def batch(self, statements):
        from database import Statement

        statements = list(statements)
        broken = [
            Statement(s.sql.replace("UPDATE billing_orders", "UPDATE billing_orders_missing"), s.args)
            for s in statements
        ]
        await self._store.batch(broken)


class VerifyPaymentCaptureTests(unittest.TestCase):
    def setUp(self):
        from database import TursoStore

        self._dir = tempfile.mkdtemp(prefix="codeglyph-billing-")
        self.addCleanup(shutil.rmtree, self._dir, True)
        self.store = TursoStore(f"file:{os.path.join(self._dir, 'billing.db')}", "local-test-token")
        asyncio.run(self._prepare())

    async def _prepare(self):
        for statement in BILLING_SCHEMA.read_text(encoding="utf-8").split(";"):
            lines = [line for line in statement.splitlines() if line.strip() and not line.strip().startswith("--")]
            sql = "\n".join(lines).strip()
            if sql and not sql.upper().startswith("PRAGMA"):
                await self.store.execute(sql)
        await self._add_order()

    async def _add_order(self, row_id="billing-1", order_id=ORDER_ID, user_id="user-1"):
        await self.store.execute(
            "INSERT INTO billing_orders "
            "(id, user_id, plan, razorpay_order_id, amount, currency, status, created_at, updated_at) "
            "VALUES (?, ?, 'team', ?, 30000, 'INR', 'created', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
            [row_id, user_id, order_id],
        )

    def _verify(self, client, *, store=None, payment_id=PAYMENT_ID, order_id=ORDER_ID, signature=None, delays=()):
        from api.billing_router import VerifyPaymentRequest, verify_payment

        payload = VerifyPaymentRequest(
            razorpay_payment_id=payment_id,
            razorpay_order_id=order_id,
            razorpay_signature=signature or _signature(order_id, payment_id),
        )
        with patch("api.billing_router.assert_turso_schema", new=AsyncMock()), \
             patch("api.billing_router.get_turso_store", return_value=store or self.store), \
             patch("api.billing_router._require_credentials", return_value=("rzp_test", SECRET)), \
             patch("api.billing_router.get_razorpay_client", return_value=client), \
             patch("api.billing_router._CAPTURE_RECHECK_DELAYS", delays), \
             patch("api.billing_router.asyncio.sleep", new=AsyncMock()):
            return asyncio.run(verify_payment(payload, USER))

    def _rejected(self, client, **kwargs):
        with self.assertRaises(HTTPException) as context:
            self._verify(client, **kwargs)
        return context.exception

    def _entitlement(self, user_id="user-1"):
        return asyncio.run(self.store.fetch_one(
            "SELECT plan, status, quota_bytes, razorpay_order_id, razorpay_payment_id, updated_at "
            "FROM account_entitlements WHERE user_id = ?",
            [user_id],
        ))

    def _order(self, row_id="billing-1"):
        return asyncio.run(self.store.fetch_one(
            "SELECT status, razorpay_payment_id FROM billing_orders WHERE id = ?", [row_id],
        ))

    def _assert_nothing_granted(self):
        self.assertIsNone(self._entitlement())
        self.assertEqual(self._order(), {"status": "created", "razorpay_payment_id": None})

    # -- finding 1: the payment must be captured ---------------------------

    def test_captured_payment_activates_team_and_marks_the_order_paid(self):
        from api.billing_router import _RAZORPAY_TIMEOUT
        from config import settings

        client = _client(_payment())
        self.assertEqual(self._verify(client), {"verified": True, "plan": "team"})
        client.payment.fetch.assert_called_once_with(PAYMENT_ID, timeout=_RAZORPAY_TIMEOUT)
        entitlement = self._entitlement()
        self.assertEqual(entitlement["plan"], "team")
        self.assertEqual(entitlement["status"], "active")
        self.assertEqual(entitlement["quota_bytes"], settings.team_codebase_bytes)
        self.assertEqual(entitlement["razorpay_payment_id"], PAYMENT_ID)
        self.assertEqual(self._order(), {"status": "paid", "razorpay_payment_id": PAYMENT_ID})

    def test_authorized_payment_is_not_granted_and_asks_for_a_retry(self):
        client = _client(_payment(status="authorized"), _payment(status="authorized"))
        error = self._rejected(client)
        self.assertEqual(error.status_code, 409)
        self.assertIn("Try again", error.detail)
        self._assert_nothing_granted()

    def test_authorized_payment_is_rechecked_and_granted_once_captured(self):
        client = _client(_payment(status="authorized"), _payment(status="captured"))
        self.assertEqual(self._verify(client, delays=(0.0,)), {"verified": True, "plan": "team"})
        self.assertEqual(client.payment.fetch.call_count, 2)
        self.assertEqual(self._order()["status"], "paid")

    def test_retry_after_a_409_succeeds_once_razorpay_captures(self):
        self.assertEqual(self._rejected(_client(_payment(status="authorized"), _payment(status="authorized"))).status_code, 409)
        self.assertEqual(self._verify(_client(_payment())), {"verified": True, "plan": "team"})
        self.assertEqual(self._entitlement()["plan"], "team")

    def test_failed_refunded_and_unknown_statuses_are_rejected_without_a_write(self):
        for payment in (
            _payment(status="failed"),
            _payment(status="refunded", amount_refunded=30_000),
            _payment(status="captured", amount_refunded=30_000),
            _payment(status="captured", amount_refunded=100),
            _payment(status="something_new"),
            _payment(status=None),
        ):
            with self.subTest(payment=payment):
                self.assertEqual(self._rejected(_client(payment)).status_code, 400)
                self._assert_nothing_granted()

    def test_wrong_amount_currency_or_order_is_rejected_without_a_write(self):
        for payment in (
            _payment(amount=100),
            _payment(amount="not-a-number"),
            _payment(amount=None),
            _payment(currency="USD"),
            _payment(order_id="order_someone_else"),
            _payment(order_id=None),
            _payment(id="pay_other"),
        ):
            with self.subTest(payment=payment):
                self.assertEqual(self._rejected(_client(payment)).status_code, 400)
                self._assert_nothing_granted()

    def test_razorpay_outage_does_not_grant_and_returns_a_retryable_503(self):
        for failure in (ConnectionError("connection reset"), TimeoutError("timed out"), RuntimeError("Authentication failed")):
            with self.subTest(failure=failure):
                error = self._rejected(_client(failure))
                self.assertEqual(error.status_code, 503)
                self.assertIn("try again", error.detail.lower())
                self.assertNotIn("connection reset", error.detail)
                self._assert_nothing_granted()
        # The same signed payment succeeds once Razorpay answers again.
        self.assertEqual(self._verify(_client(_payment())), {"verified": True, "plan": "team"})

    def test_malformed_razorpay_response_does_not_grant(self):
        self.assertEqual(self._rejected(_client(None)).status_code, 503)
        self._assert_nothing_granted()

    def test_invalid_signature_never_reaches_razorpay(self):
        client = _client(_payment())
        self.assertEqual(self._rejected(client, signature="0" * 64).status_code, 400)
        client.payment.fetch.assert_not_called()
        self._assert_nothing_granted()

    # -- finding 2: grant and 'paid' marker are one transaction ------------

    def test_failed_order_update_rolls_back_the_grant(self):
        error = self._rejected(_client(_payment()), store=_FailingBatchStore(self.store))
        self.assertEqual(error.status_code, 500)
        self._assert_nothing_granted()
        # Nothing was half-written, so the honest retry still works.
        self.assertEqual(self._verify(_client(_payment())), {"verified": True, "plan": "team"})
        self.assertEqual(self._order()["status"], "paid")

    def test_replaying_a_paid_order_does_not_renew_the_plan(self):
        self._verify(_client(_payment()))
        first = self._entitlement()
        client = _client(_payment())
        self.assertEqual(self._verify(client), {"verified": True, "plan": "team"})
        client.payment.fetch.assert_not_called()
        self.assertEqual(self._entitlement(), first)

    def test_grant_statement_is_a_no_op_once_the_order_is_paid(self):
        """Even if the early 'paid' return is raced, the batch cannot renew Team."""
        from api.billing_router import verify_payment  # noqa: F401 - ensures the module is importable
        from database import Statement

        self._verify(_client(_payment()))
        first = self._entitlement()
        captured = []
        real_batch = self.store.batch

        async def record(statements):
            statements = list(statements)
            captured.extend(statements)
            await real_batch(statements)

        # Put the order back to 'created' only for the read that the handler
        # does first, as a concurrent request would have seen it.
        stale = {
            "id": "billing-1", "razorpay_order_id": ORDER_ID, "amount": 30_000,
            "currency": "INR", "status": "created", "razorpay_payment_id": None,
        }
        real_fetch_one = self.store.fetch_one
        reads = []

        async def fetch_one(sql, args=None):
            reads.append(sql)
            if len(reads) == 1:
                return stale
            return await real_fetch_one(sql, args)

        with patch.object(self.store, "batch", new=record), patch.object(self.store, "fetch_one", new=fetch_one):
            self.assertEqual(self._verify(_client(_payment())), {"verified": True, "plan": "team"})
        self.assertEqual(len(captured), 2)
        self.assertTrue(all(isinstance(statement, Statement) for statement in captured))
        self.assertIn("account_entitlements", captured[0].sql)
        self.assertIn("status = 'created'", captured[0].sql)
        self.assertIn("UPDATE billing_orders", captured[1].sql)
        self.assertEqual(self._entitlement(), first)

    def test_second_payment_on_a_settled_order_is_rejected(self):
        self._verify(_client(_payment()))
        first = self._entitlement()
        other = _client(_payment(id="pay_test_2"))
        error = self._rejected(other, payment_id="pay_test_2")
        self.assertEqual(error.status_code, 400)
        other.payment.fetch.assert_not_called()
        self.assertEqual(self._entitlement(), first)

    def test_a_new_paid_order_renews_an_existing_entitlement(self):
        self._verify(_client(_payment()))
        asyncio.run(self._add_order(row_id="billing-2", order_id="order_test_2"))
        client = _client(_payment(id="pay_test_2", order_id="order_test_2"))
        result = self._verify(client, payment_id="pay_test_2", order_id="order_test_2")
        self.assertEqual(result, {"verified": True, "plan": "team"})
        entitlement = self._entitlement()
        self.assertEqual(entitlement["razorpay_order_id"], "order_test_2")
        self.assertEqual(entitlement["razorpay_payment_id"], "pay_test_2")

    def test_another_users_order_cannot_be_verified(self):
        asyncio.run(self._add_order(row_id="billing-9", order_id="order_other", user_id="user-2"))
        client = _client(_payment(order_id="order_other"))
        self.assertEqual(self._rejected(client, order_id="order_other").status_code, 400)
        client.payment.fetch.assert_not_called()
        self.assertIsNone(self._entitlement("user-2"))


if __name__ == "__main__":
    unittest.main()
