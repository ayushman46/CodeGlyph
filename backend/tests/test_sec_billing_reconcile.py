"""A person who paid gets Team exactly once, even if the browser lost the payment.

Regression tests for: payments only the browser knew about, payments left
'authorized', Razorpay calls without a timeout, the process-wide order lock,
and non-ASCII signatures answered with a 500.

Razorpay is always a MagicMock; nothing here reaches the network. The store is
a real embedded libsql file in a temporary directory.
"""

import asyncio
import os
import shutil
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

USER = SimpleNamespace(id="user-1")
BILLING_SCHEMA = Path(__file__).resolve().parents[2] / "turso" / "02_billing.sql"


def _payment(payment_id="pay_1", order_id="order_1", **overrides):
    return {
        "id": payment_id, "order_id": order_id, "amount": 30_000, "currency": "INR",
        "status": "captured", "amount_refunded": 0, **overrides,
    }


def _client(payments=None, *, fetch=(), new_order="order_new"):
    """A mocked SDK client. ``payments`` maps an order id to its payments."""
    client = MagicMock()
    client.order.payments.side_effect = lambda order_id, **_: {"items": (payments or {}).get(order_id, [])}
    client.payment.fetch.side_effect = list(fetch)
    client.order.create.return_value = {"id": new_order, "amount": 30_000, "currency": "INR"}
    return client


async def _usage_without_repositories(store, user_id):
    """The real entitlement read; the repository tables are not part of this schema."""
    row = await store.fetch_one("SELECT plan FROM account_entitlements WHERE user_id = ?", [user_id])
    return {"plan": (row or {}).get("plan") or "explorer"}


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        from api import billing_router
        from database import TursoStore

        self.billing = billing_router
        self._dir = tempfile.mkdtemp(prefix="codeglyph-reconcile-")
        self.addCleanup(shutil.rmtree, self._dir, True)
        self.store = TursoStore(f"file:{os.path.join(self._dir, 'billing.db')}", "local-test-token")
        asyncio.run(self._prepare())
        billing_router._usage_reconciled_at.clear()
        self.addCleanup(billing_router._usage_reconciled_at.clear)
        for patcher in (
            patch("api.billing_router.assert_turso_schema", new=AsyncMock()),
            patch("api.billing_router.get_turso_store", return_value=self.store),
            patch("api.billing_router._require_credentials", return_value=("rzp_test", "test-secret")),
            patch("api.billing_router._CAPTURE_RECHECK_DELAYS", ()),
            patch("api.billing_router.get_account_usage", new=_usage_without_repositories),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _prepare(self):
        for statement in BILLING_SCHEMA.read_text(encoding="utf-8").split(";"):
            sql = "\n".join(
                line for line in statement.splitlines() if line.strip() and not line.strip().startswith("--")
            ).strip()
            if sql and not sql.upper().startswith("PRAGMA"):
                await self.store.execute(sql)

    def _add_order(self, order_id="order_1", *, user_id="user-1", age=timedelta(minutes=5), amount=30_000):
        created = (datetime.now(UTC) - age).isoformat()
        asyncio.run(self.store.execute(
            "INSERT INTO billing_orders "
            "(id, user_id, plan, razorpay_order_id, amount, currency, status, created_at, updated_at) "
            "VALUES (?, ?, 'team', ?, ?, 'INR', 'created', ?, ?)",
            [f"row-{order_id}", user_id, order_id, amount, created, created],
        ))

    def _create(self, client, user=USER):
        with patch("api.billing_router.get_razorpay_client", return_value=client):
            return asyncio.run(self.billing.create_order(self.billing.CreateOrderRequest(), user))

    def _create_rejected(self, client):
        with self.assertRaises(HTTPException) as context:
            self._create(client)
        client.order.create.assert_not_called()
        return context.exception

    def _usage(self, client, user=USER):
        with patch("api.billing_router.get_razorpay_client", return_value=client):
            return asyncio.run(self.billing.account_usage(user))

    def _verify(self, client, signature=None):
        import hashlib
        import hmac

        signature = signature or hmac.new(b"test-secret", b"order_1|pay_1", hashlib.sha256).hexdigest()
        payload = self.billing.VerifyPaymentRequest(
            razorpay_payment_id="pay_1", razorpay_order_id="order_1", razorpay_signature=signature,
        )
        with patch("api.billing_router.get_razorpay_client", return_value=client):
            return asyncio.run(self.billing.verify_payment(payload, USER))

    def _entitlement(self, user_id="user-1"):
        return asyncio.run(self.store.fetch_one("SELECT * FROM account_entitlements WHERE user_id = ?", [user_id]))

    def _order(self, order_id="order_1"):
        return asyncio.run(self.store.fetch_one(
            "SELECT status, razorpay_payment_id FROM billing_orders WHERE razorpay_order_id = ?", [order_id],
        ))

    # -- a captured payment the browser lost -------------------------------

    def test_create_order_grants_a_lost_captured_payment_exactly_once(self):
        self._add_order()
        client = _client({"order_1": [_payment("pay_0", status="failed"), _payment()]})
        self.assertEqual(self._create(client), {"already_paid": True, "plan": "team"})
        client.order.create.assert_not_called()
        client.payment.capture.assert_not_called()
        client.order.payments.assert_called_once_with("order_1", timeout=self.billing._RAZORPAY_TIMEOUT)
        first = self._entitlement()
        self.assertEqual((first["plan"], first["razorpay_payment_id"]), ("team", "pay_1"))
        self.assertEqual(self._order(), {"status": "paid", "razorpay_payment_id": "pay_1"})

        # The settled order is never used again: a new purchase needs a new order.
        self.assertEqual(self._create(client)["order_id"], "order_new")
        self.assertEqual(self._usage(client)["plan"], "team")
        self.assertEqual(self._entitlement(), first)
        # A late confirmation from the browser succeeds without renewing.
        self.assertEqual(self._verify(client), {"verified": True, "plan": "team"})
        self.assertEqual(self._entitlement(), first)

    def test_usage_grants_a_lost_captured_payment_exactly_once(self):
        self._add_order()
        client = _client({"order_1": [_payment()]})
        self.assertEqual(self._usage(client), {"plan": "team"})
        client.order.payments.assert_called_once_with("order_1", timeout=self.billing._USAGE_RECONCILE_TIMEOUT)
        first = self._entitlement()
        self.billing._usage_reconciled_at.clear()
        self.assertEqual(self._usage(client), {"plan": "team"})
        self.assertEqual(client.order.payments.call_count, 1)
        self.assertEqual(self._entitlement(), first)

    def test_paid_older_order_behind_a_newer_unpaid_one_is_found(self):
        self._add_order("order_1", age=timedelta(hours=3))
        self._add_order("order_2", age=timedelta(minutes=1))
        client = _client({"order_1": [_payment()]})
        self.assertEqual(self._create(client), {"already_paid": True, "plan": "team"})
        self.assertEqual(self._order("order_1")["status"], "paid")
        self.assertEqual(self._order("order_2")["status"], "created")

    def test_only_one_payment_is_granted_per_call(self):
        self._add_order("order_1", age=timedelta(hours=3))
        self._add_order("order_2")
        client = _client({"order_1": [_payment()], "order_2": [_payment("pay_2", "order_2")]})
        self._create(client)
        self.assertEqual(self._order("order_2")["status"], "paid")
        self.assertEqual(self._order("order_1")["status"], "created")

    def test_concurrent_recovery_and_verification_grant_once(self):
        self._add_order()
        client = _client({"order_1": [_payment()]}, fetch=[_payment()])
        grants = []
        real_batch = self.store.batch

        async def batch(statements):
            await real_batch(statements)
            grants.append(await self.store.fetch_one("SELECT updated_at FROM account_entitlements"))

        async def run():
            request = self.billing.CreateOrderRequest()
            return await asyncio.gather(
                self.billing.account_usage(USER), self.billing.create_order(request, USER),
            )

        with patch("api.billing_router.get_razorpay_client", return_value=client), \
             patch.object(self.store, "batch", new=batch):
            asyncio.run(run())
        self.assertGreaterEqual(len(grants), 1)
        self.assertTrue(all(grant == grants[0] for grant in grants))

    # -- payments that must never grant ------------------------------------

    def test_unusable_payments_are_never_granted(self):
        self._add_order(age=timedelta(hours=1))
        for payment in (
            _payment(status="refunded", amount_refunded=30_000),
            _payment(amount_refunded=100),
            _payment(amount=100),
            _payment(amount=None),
            _payment(currency="USD"),
            _payment(order_id="order_other"),
            _payment(status="failed"),
            _payment(status="created"),
            _payment(payment_id=None),
        ):
            with self.subTest(payment=payment):
                client = _client({"order_1": [payment]})
                self.billing._usage_reconciled_at.clear()
                self.assertEqual(self._usage(client), {"plan": "explorer"})
                self.assertEqual(self._create(client)["order_id"], "order_new")
                client.payment.capture.assert_not_called()
                self.assertIsNone(self._entitlement())
                self.assertEqual(self._order(), {"status": "created", "razorpay_payment_id": None})
                asyncio.run(self.store.execute("DELETE FROM billing_orders WHERE razorpay_order_id = 'order_new'"))

    def test_another_users_payment_is_not_granted(self):
        self._add_order("order_1", user_id="user-2")
        self._add_order("order_2")
        client = _client({"order_1": [_payment()]})
        self.assertEqual(self._create(client)["order_id"], "order_2")
        self.assertEqual(self._usage(client), {"plan": "explorer"})
        self.assertEqual({call.args[0] for call in client.order.payments.call_args_list}, {"order_2"})
        self.assertIsNone(self._entitlement())
        self.assertIsNone(self._entitlement("user-2"))

    def test_an_order_with_another_stored_amount_is_not_granted(self):
        self._add_order(amount=100)
        client = _client({"order_1": [_payment()]})
        self.assertEqual(self._create(client)["order_id"], "order_new")
        self.assertIsNone(self._entitlement())

    def test_a_refunded_order_is_not_offered_for_payment_again(self):
        self._add_order()
        client = _client({"order_1": [_payment(status="refunded", amount_refunded=30_000)]})
        self.assertEqual(self._create(client)["order_id"], "order_new")

    # -- authorised payments -----------------------------------------------

    def test_create_order_captures_an_authorized_payment_then_grants(self):
        self._add_order()
        client = _client({"order_1": [_payment(status="authorized")]}, fetch=[_payment()])
        self.assertEqual(self._create(client), {"already_paid": True, "plan": "team"})
        client.payment.capture.assert_called_once_with(
            "pay_1", 30_000, {"currency": "INR"}, timeout=self.billing._RAZORPAY_TIMEOUT,
        )
        self.assertEqual(self._order()["status"], "paid")

    def test_create_order_opens_no_second_order_while_a_payment_is_authorized(self):
        self._add_order(age=timedelta(hours=1))
        client = _client({"order_1": [_payment(status="authorized")]}, fetch=[_payment(status="authorized")])
        client.payment.capture.side_effect = RuntimeError("capture failed")
        error = self._create_rejected(client)
        self.assertEqual(error.status_code, 409)
        self.assertIn("still confirming", error.detail)
        self.assertIsNone(self._entitlement())

    def test_captured_money_is_used_before_another_payment_is_captured(self):
        self._add_order("order_1", age=timedelta(hours=1))
        self._add_order("order_2")
        client = _client({
            "order_1": [_payment()], "order_2": [_payment("pay_2", "order_2", status="authorized")],
        })
        self.assertEqual(self._create(client), {"already_paid": True, "plan": "team"})
        client.payment.capture.assert_not_called()

    def test_usage_never_captures(self):
        self._add_order()
        client = _client({"order_1": [_payment(status="authorized")]})
        self.assertEqual(self._usage(client), {"plan": "explorer"})
        client.payment.capture.assert_not_called()

    def test_verify_captures_an_authorized_payment_once(self):
        self._add_order()
        client = _client(fetch=[_payment(status="authorized"), _payment()])
        # Automatic capture may win the race, so the error itself is ignored.
        client.payment.capture.side_effect = RuntimeError("already captured")
        self.assertEqual(self._verify(client), {"verified": True, "plan": "team"})
        client.payment.capture.assert_called_once_with(
            "pay_1", 30_000, {"currency": "INR"}, timeout=self.billing._RAZORPAY_TIMEOUT,
        )

    def test_verify_keeps_the_409_when_capture_does_not_work(self):
        self._add_order()
        client = _client(fetch=[_payment(status="authorized"), _payment(status="authorized")])
        with self.assertRaises(HTTPException) as context:
            self._verify(client)
        self.assertEqual(context.exception.status_code, 409)
        self.assertEqual(client.payment.capture.call_count, 1)
        self.assertIsNone(self._entitlement())

    def test_verify_never_captures_a_payment_that_does_not_qualify(self):
        self._add_order()
        for payment, status in (
            (_payment(status="created"), 409),
            (_payment(status="authorized", amount=100), 400),
            (_payment(status="authorized", order_id="order_other"), 400),
        ):
            with self.subTest(payment=payment):
                client = _client(fetch=[payment])
                with self.assertRaises(HTTPException) as context:
                    self._verify(client)
                self.assertEqual(context.exception.status_code, status)
                client.payment.capture.assert_not_called()

    # -- provider failures -------------------------------------------------

    def test_razorpay_outage_does_not_break_usage(self):
        self._add_order()
        for failure in (ConnectionError("reset"), TimeoutError("timed out"), RuntimeError("Authentication failed")):
            with self.subTest(failure=failure):
                self.billing._usage_reconciled_at.clear()
                client = _client()
                client.order.payments.side_effect = failure
                self.assertEqual(self._usage(client), {"plan": "explorer"})

    def test_usage_asks_razorpay_only_every_so_often_per_account(self):
        self._add_order()
        client = _client()
        for _ in range(3):
            self._usage(client)
        self.assertEqual(client.order.payments.call_count, 1)

    def test_usage_skips_razorpay_without_credentials_or_orders(self):
        client = _client()
        self.assertEqual(self._usage(client), {"plan": "explorer"})
        self._add_order()
        with patch("api.billing_router._require_credentials", side_effect=self.billing.BillingConfigurationError("x")):
            self.assertEqual(self._usage(client), {"plan": "explorer"})
        client.order.payments.assert_not_called()

    def test_create_order_does_not_open_an_order_while_razorpay_is_unreachable(self):
        self._add_order(age=timedelta(hours=1))
        for failure, status in ((ConnectionError("reset"), 503), (RuntimeError("Authentication failed"), 401)):
            with self.subTest(failure=failure):
                client = _client()
                client.order.payments.side_effect = failure
                error = self._create_rejected(client)
                self.assertEqual(error.status_code, status)
                self.assertNotIn("reset", error.detail)

    def test_an_order_unknown_to_these_credentials_does_not_block_a_purchase(self):
        self._add_order(age=timedelta(hours=1))
        from razorpay.errors import BadRequestError

        client = _client()
        client.order.payments.side_effect = ConnectionError("host does not exist")
        self.assertEqual(self._create_rejected(client).status_code, 503)
        client.order.payments.side_effect = BadRequestError("The id provided does not exist")
        self.assertEqual(self._create(client)["order_id"], "order_new")

    # -- locking and signatures --------------------------------------------

    def test_one_users_stalled_order_does_not_delay_another_user(self):
        release = threading.Event()
        self.addCleanup(release.set)
        entered = threading.Event()
        slow, fast = _client(new_order="order_slow"), _client(new_order="order_fast")

        def stall(*_args, **_kwargs):
            entered.set()
            release.wait(10)
            return {"id": "order_slow", "amount": 30_000, "currency": "INR"}

        slow.order.create.side_effect = stall
        clients = iter([slow, fast])

        async def run():
            request = self.billing.CreateOrderRequest()
            blocked = asyncio.create_task(self.billing.create_order(request, USER))
            await asyncio.to_thread(entered.wait, 5)
            other = await asyncio.wait_for(
                self.billing.create_order(request, SimpleNamespace(id="user-2")), timeout=5,
            )
            self.assertFalse(blocked.done())
            release.set()
            return other, await blocked

        with patch("api.billing_router.get_razorpay_client", side_effect=lambda: next(clients)):
            other, blocked = asyncio.run(run())
        self.assertEqual((other["order_id"], blocked["order_id"]), ("order_fast", "order_slow"))

    def test_one_user_cannot_create_duplicate_orders_concurrently(self):
        client = _client()

        async def run():
            request = self.billing.CreateOrderRequest()
            return await asyncio.gather(*(self.billing.create_order(request, USER) for _ in range(3)))

        with patch("api.billing_router.get_razorpay_client", return_value=client):
            results = asyncio.run(run())
        self.assertEqual({result["order_id"] for result in results}, {"order_new"})
        self.assertEqual(client.order.create.call_count, 1)

    def test_non_ascii_signature_is_a_400(self):
        self._add_order()
        client = _client(fetch=[_payment()])
        with self.assertRaises(HTTPException) as context:
            self._verify(client, signature="é" * 64)
        self.assertEqual(context.exception.status_code, 400)
        self.assertEqual(context.exception.detail, "Payment signature could not be verified.")
        client.payment.fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
