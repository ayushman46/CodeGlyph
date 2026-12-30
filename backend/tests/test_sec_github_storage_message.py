"""Unusable GitHub token storage: users get neutral text, operators get a log line."""

import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from api import github_router
from config import settings
from github.token_crypto import TokenCryptoError

STORED = "test-only-legacy-plaintext-value"
SHORT_KEY = "short-key"


class GithubStorageMessageTests(unittest.TestCase):
    def assert_neutral(self, coro):
        with self.assertLogs("api.github_router", level="ERROR") as logs, self.assertRaises(HTTPException) as caught:
            asyncio.run(coro)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(caught.exception.detail, github_router.GITHUB_UNAVAILABLE)
        for word in ("configured", "server", "token", "KEY"):
            self.assertNotIn(word, caught.exception.detail)
        output = "\n".join(logs.output)
        self.assertIn("GITHUB_TOKEN_ENCRYPTION_KEY", output)
        self.assertNotIn(STORED, output)
        self.assertNotIn(SHORT_KEY, output)

    def test_loading_a_token_without_a_usable_key(self):
        store = SimpleNamespace(
            fetch_one=AsyncMock(return_value={"access_token": STORED, "github_username": "octo"}),
            execute=AsyncMock(),
        )
        for key in ("", SHORT_KEY):
            with self.subTest(key=key), patch.object(settings, "github_token_encryption_key", key):
                self.assert_neutral(github_router._load_token(store, "user-a"))
        store.execute.assert_not_awaited()

    def test_pull_request_status(self):
        with (
            patch.object(github_router, "get_turso_store"),
            patch.object(github_router, "_ensure_github_table", AsyncMock()),
            patch.object(github_router, "_load_token", AsyncMock(side_effect=TokenCryptoError("unusable"))),
        ):
            self.assert_neutral(github_router.pull_request_status("demo", 1, SimpleNamespace(id="user-a")))

    def test_no_route_returns_the_operator_text(self):
        source = Path(github_router.__file__).read_text(encoding="utf-8")
        self.assertNotIn("token storage is not configured", source)


if __name__ == "__main__":
    unittest.main()
