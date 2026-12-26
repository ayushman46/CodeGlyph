"""Opening a Team order is rate limited per account.

Every call can make several Razorpay requests on the shared credentials, yet
one signed-in account could repeat it without any limit.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import billing_router
from api.auth import get_current_user
from config import settings


class CreateOrderRateLimitTests(unittest.TestCase):
    def setUp(self):
        self.user_id = "s3-billing-user-1"
        app = FastAPI()
        app.include_router(billing_router.router)
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=self.user_id)
        self.client = TestClient(app)
        store = MagicMock()
        store.fetch_one = AsyncMock(return_value=None)
        store.execute = AsyncMock()
        self.razorpay = MagicMock()
        self.razorpay.order.create.return_value = {
            "id": "order_s3", "amount": settings.team_plan_amount_paise, "currency": "INR",
        }
        for patcher in (
            patch.object(billing_router, "assert_turso_schema", AsyncMock()),
            patch.object(billing_router, "get_turso_store", return_value=store),
            patch.object(billing_router, "_require_credentials", return_value=("key", "secret")),
            patch.object(billing_router, "get_razorpay_client", return_value=self.razorpay),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _order(self):
        return self.client.post("/create-order", json={"plan": "team"})

    def test_one_account_cannot_open_orders_without_limit(self):
        responses = [self._order() for _ in range(30)]
        self.assertEqual(responses[0].status_code, 200)
        self.assertEqual(responses[-1].status_code, 429)
        self.assertIn("Retry-After", responses[-1].headers)
        self.assertLess(self.razorpay.order.create.call_count, 30)
        # Another account is not affected.
        self.user_id = "s3-billing-user-2"
        self.assertEqual(self._order().status_code, 200)


if __name__ == "__main__":
    unittest.main()
