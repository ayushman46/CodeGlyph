"""The large-body gate keeps the Retry-After of a failed token check.

When Supabase is unreachable, api.auth answers 503 with Retry-After. The gate
turns that error into its own response, which must carry the header too.
Supabase is always mocked.
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

import api.auth as auth
import main
from api.auth import get_current_user


class LargeBodyGateRetryAfterTests(unittest.TestCase):
    def refuse(self, error):
        """Send one large push whose token check raises error."""
        auth.clear_auth_cache()
        self.addCleanup(auth.clear_auth_cache)
        self.assertNotIn(get_current_user, main.app.dependency_overrides)
        supabase = MagicMock()
        supabase.auth.get_user.side_effect = error
        downstream, receive, send = AsyncMock(), AsyncMock(), AsyncMock()
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/github/push-pr",
            "headers": [
                (b"content-length", str(main.DEFAULT_MAX_BODY_BYTES + 1).encode()),
                (b"authorization", b"Bearer some-token"),
            ],
        }
        with patch.object(auth, "supabase", supabase):
            asyncio.run(main.BodySizeLimitMiddleware(downstream)(scope, receive, send))
        downstream.assert_not_awaited()
        receive.assert_not_awaited()
        start = send.await_args_list[0].args[0]
        return start["status"], dict(start["headers"])

    def test_a_sign_in_outage_keeps_its_retry_after(self):
        status, headers = self.refuse(httpx.ConnectError("unreachable"))
        self.assertEqual(status, 503)
        self.assertEqual(headers.get(b"retry-after"), b"5")
        self.assertEqual(headers.get(b"connection"), b"close")

    def test_a_rejected_token_gets_no_retry_after(self):
        status, headers = self.refuse(RuntimeError("bad jwt"))
        self.assertEqual(status, 401)
        self.assertNotIn(b"retry-after", headers)
        self.assertEqual(headers.get(b"connection"), b"close")


if __name__ == "__main__":
    unittest.main()
