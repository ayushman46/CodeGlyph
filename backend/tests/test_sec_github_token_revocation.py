"""Disconnecting or reconnecting GitHub revokes the old token at GitHub.

Deleting the stored row alone left the OAuth token valid at GitHub for ever,
so an old database copy plus the encryption key still gave write access.
Revocation is best-effort: it never blocks or fails the local delete. No test
here reaches the network: GitHub is always mocked.
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx

from api.github_router import CompleteGithubRequest, _ensure_github_table, github_complete, github_disconnect, github_login
from config import settings
from database import TursoStore
from github.github_client import revoke_token
from github.token_crypto import encrypt_token

TOKEN_KEY = "test-only-github-token-encryption-secret"
USER = "user-revoke"


def run(coro):
    return asyncio.run(coro)


class _FakeClient:
    """Stands in for httpx.AsyncClient and records the one request made."""

    def __init__(self, response=None, error=None):
        self.request = AsyncMock(return_value=response, side_effect=error)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class RevokeTokenClientTests(unittest.TestCase):
    def call(self, status_code=204, error=None, **overrides):
        fake = _FakeClient(response=MagicMock(status_code=status_code), error=error)
        args = {"client_id": " app-id ", "client_secret": " app-secret ", "access_token": "gho_old"}
        args.update(overrides)
        with patch("github.github_client.httpx.AsyncClient", return_value=fake) as factory:
            result = run(revoke_token(**args))
        return result, fake, factory

    def test_revokes_the_single_token_with_app_credentials(self):
        result, fake, factory = self.call()
        self.assertTrue(result)
        self.assertLessEqual(factory.call_args.kwargs["timeout"], 5.0)
        method, url = fake.request.await_args.args
        kwargs = fake.request.await_args.kwargs
        self.assertEqual(method, "DELETE")
        # The single-token endpoint, never /grant (that ends every session).
        self.assertEqual(url, "https://api.github.com/applications/app-id/token")
        self.assertEqual(kwargs["auth"], ("app-id", "app-secret"))
        self.assertEqual(kwargs["json"], {"access_token": "gho_old"})
        # The user token is sent in the body only, never as a bearer header.
        self.assertNotIn("Authorization", kwargs["headers"])

    def test_an_already_unknown_token_counts_as_revoked(self):
        for status_code in (404, 422):
            self.assertTrue(self.call(status_code=status_code)[0], status_code)

    def test_other_answers_and_network_errors_return_false_without_raising(self):
        for status_code in (401, 403, 500):
            self.assertFalse(self.call(status_code=status_code)[0], status_code)
        for error in (httpx.ConnectError("down"), httpx.ReadTimeout("slow")):
            self.assertFalse(self.call(error=error)[0])

    def test_blank_arguments_make_no_request(self):
        for blank in ("client_id", "client_secret", "access_token"):
            result, fake, factory = self.call(**{blank: "  "})
            self.assertFalse(result)
            factory.assert_not_called()
            fake.request.assert_not_awaited()

    def test_the_token_is_never_logged(self):
        with self.assertLogs("github.github_client", level="WARNING") as logs:
            self.call(status_code=500)
            self.call(error=httpx.ConnectError("failed for gho_old"))
        self.assertNotIn("gho_old", "\n".join(logs.output))


class RouterRevocationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = TursoStore(f"file:{Path(self.tmp.name) / 'test.db'}", "local-token")
        self.user = SimpleNamespace(id=USER)
        self.revoke = AsyncMock(return_value=True)
        for item in (
            patch("api.github_router.get_turso_store", return_value=self.store),
            patch("api.github_router.revoke_token", self.revoke),
            patch.object(settings, "github_client_id", "app-id"),
            patch.object(settings, "github_client_secret", "app-secret"),
            patch.object(settings, "github_token_encryption_key", TOKEN_KEY),
            patch.object(settings, "github_redirect_uri", "https://api.example.test/api/github/callback"),
        ):
            item.start()
            self.addCleanup(item.stop)
        run(_ensure_github_table(self.store))

    def store_token(self, value):
        run(self.store.execute(
            "INSERT INTO user_github_tokens VALUES (?, ?, ?, ?, ?, ?)",
            [USER, "123", "hubuser", value, "public_repo", "2026-09-03T12:00:00Z"],
        ))

    def row(self):
        return run(self.store.fetch_one("SELECT access_token FROM user_github_tokens WHERE user_id = ?", [USER]))

    # ------------------------------------------------------------ disconnect

    def test_disconnect_revokes_the_stored_token_then_deletes_it(self):
        self.store_token(encrypt_token("gho_stored", TOKEN_KEY))
        self.assertEqual(run(github_disconnect(self.user)), {"disconnected": True})
        self.revoke.assert_awaited_once_with("app-id", "app-secret", "gho_stored")
        self.assertIsNone(self.row())

    def test_disconnect_revokes_a_legacy_plaintext_row(self):
        self.store_token("gho_legacy_plain")
        run(github_disconnect(self.user))
        self.revoke.assert_awaited_once_with("app-id", "app-secret", "gho_legacy_plain")
        self.assertIsNone(self.row())

    def test_disconnect_still_deletes_when_revocation_fails(self):
        for outcome in ({"return_value": False}, {"side_effect": RuntimeError("GitHub is down")}, {"side_effect": httpx.ConnectError("down")}):
            with self.subTest(outcome=outcome):
                self.revoke.reset_mock(return_value=True, side_effect=True)
                self.revoke.configure_mock(**outcome)
                self.store_token(encrypt_token("gho_stored", TOKEN_KEY))
                self.assertEqual(run(github_disconnect(self.user)), {"disconnected": True})
                self.revoke.assert_awaited_once()
                self.assertIsNone(self.row())

    def test_disconnect_deletes_an_undecryptable_row_without_sending_ciphertext(self):
        self.store_token(encrypt_token("gho_stored", "some-other-key-that-was-rotated-away"))
        self.assertEqual(run(github_disconnect(self.user)), {"disconnected": True})
        self.revoke.assert_not_awaited()
        self.assertIsNone(self.row())

    def test_disconnect_deletes_when_the_encryption_key_is_missing(self):
        self.store_token(encrypt_token("gho_stored", TOKEN_KEY))
        with patch.object(settings, "github_token_encryption_key", ""):
            self.assertEqual(run(github_disconnect(self.user)), {"disconnected": True})
        self.revoke.assert_not_awaited()
        self.assertIsNone(self.row())

    def test_disconnect_without_oauth_credentials_makes_no_revocation_attempt(self):
        self.store_token(encrypt_token("gho_stored", TOKEN_KEY))
        with patch.object(settings, "github_client_secret", ""):
            self.assertEqual(run(github_disconnect(self.user)), {"disconnected": True})
        self.revoke.assert_not_awaited()
        self.assertIsNone(self.row())

    def test_disconnect_with_nothing_connected_is_a_quiet_success(self):
        self.assertEqual(run(github_disconnect(self.user)), {"disconnected": True})
        self.revoke.assert_not_awaited()

    # ------------------------------------------------------------- reconnect

    def complete(self, new_token):
        url = run(github_login(redirect_to="/app", current_user=self.user))["authorization_url"]
        state = parse_qs(urlparse(url).query)["state"][0]
        exchange = AsyncMock(return_value={"access_token": new_token, "scope": "public_repo"})
        profile = AsyncMock(return_value={"login": "hubuser", "id": 123})
        with patch("api.github_router.exchange_code_for_token", exchange), patch("api.github_router.get_authenticated_user", profile):
            return run(github_complete(CompleteGithubRequest(code="CODE", state=state), current_user=self.user))

    def stored_plaintext(self):
        from github.token_crypto import decrypt_token

        return decrypt_token(self.row()["access_token"], TOKEN_KEY, user_id=USER)

    def test_reconnect_revokes_the_previous_token_and_keeps_the_new_one(self):
        self.store_token(encrypt_token("gho_old", TOKEN_KEY))
        result = self.complete("gho_new")
        self.assertEqual(result, {"connected": True, "github_username": "hubuser", "redirect_to": "/app"})
        self.revoke.assert_awaited_once_with("app-id", "app-secret", "gho_old")
        self.assertEqual(self.stored_plaintext(), "gho_new")

    def test_reconnect_does_not_revoke_when_github_returns_the_same_token(self):
        self.store_token(encrypt_token("gho_same", TOKEN_KEY))
        self.complete("gho_same")
        self.revoke.assert_not_awaited()
        self.assertEqual(self.stored_plaintext(), "gho_same")

    def test_first_connection_revokes_nothing(self):
        self.complete("gho_first")
        self.revoke.assert_not_awaited()
        self.assertEqual(self.stored_plaintext(), "gho_first")

    def test_reconnect_succeeds_when_revocation_fails(self):
        self.revoke.side_effect = RuntimeError("GitHub is down")
        self.store_token(encrypt_token("gho_old", TOKEN_KEY))
        self.assertTrue(self.complete("gho_new")["connected"])
        self.assertEqual(self.stored_plaintext(), "gho_new")


if __name__ == "__main__":
    unittest.main()
