"""Encrypting a legacy plaintext GitHub token must not undo a reconnect."""

from __future__ import annotations

import base64
import unittest
from unittest.mock import patch

from api import github_router


class _Store:
    """One token row; a reconnect lands right after the row is read."""

    def __init__(self, reconnect_to: str | None):
        self.token = "legacy-plaintext-token"
        self.reconnect_to = reconnect_to

    async def fetch_one(self, sql, args):
        row = {"access_token": self.token, "github_username": "octo"}
        if self.reconnect_to:
            self.token = self.reconnect_to
        return row

    async def execute(self, sql, args):
        if "AND access_token = ?" not in sql or args[-1] == self.token:
            self.token = args[0]


class LegacyTokenUpgradeTests(unittest.IsolatedAsyncioTestCase):
    async def _load(self, store):
        key = base64.urlsafe_b64encode(b"k" * 32).decode()
        with patch.object(github_router, "_token_key", return_value=key), patch.object(
            github_router, "get_previous_token_encryption_keys", return_value=[]
        ):
            return await github_router._load_token(store, "user-1")

    async def test_upgrade_keeps_a_token_stored_by_a_concurrent_reconnect(self):
        store = _Store("newer-encrypted-token")
        await self._load(store)
        self.assertEqual(store.token, "newer-encrypted-token")

    async def test_upgrade_still_encrypts_an_unchanged_legacy_token(self):
        store = _Store(None)
        token, _ = await self._load(store)
        self.assertEqual(token, "legacy-plaintext-token")
        self.assertTrue(store.token.startswith(github_router.ENCRYPTED_PREFIXES))


if __name__ == "__main__":
    unittest.main()
