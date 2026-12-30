"""Key handling for stored GitHub tokens and editing tickets.

Covers key separation, startup checks, connecting with an unusable key or a
failing database, key rotation, and tokens bound to their owner. GitHub is
always mocked.
"""

import asyncio
import base64
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

from cryptography.fernet import Fernet
from fastapi import HTTPException

from agent.code_edit import EditingAuthorizationError, create_edit_ticket, verify_edit_ticket
from api.github_router import CompleteGithubRequest, _ensure_github_table, _load_token, github_complete, github_disconnect, github_login
from config import get_editing_ticket_secret, settings, validate_secret_configuration
from database import TursoStore
from github.github_client import GitHubAPIError
from github.token_crypto import TokenCryptoError, decrypt_token, encrypt_token

KEY = "test-only-current-encryption-secret-0001"
OLD_KEY = "test-only-retired-encryption-secret-0002"
USER = "user-a"
OTHER = "user-b"
TICKET_SCOPE = {"user_id": USER, "repo_name": "demo", "file_path": "src/auth.py"}


def run(coro):
    return asyncio.run(coro)


class SettingsCase(unittest.TestCase):
    def set(self, **values):
        for name, value in values.items():
            item = patch.object(settings, name, value)
            item.start()
            self.addCleanup(item.stop)


class EditingTicketSecretTests(SettingsCase):
    def test_fallback_ticket_is_not_signed_with_the_encryption_key(self):
        self.set(editing_ticket_secret="", github_token_encryption_key=KEY)
        ticket = create_edit_ticket(get_editing_ticket_secret(), ttl_seconds=60, **TICKET_SCOPE)
        self.assertTrue(verify_edit_ticket(get_editing_ticket_secret(), ticket, **TICKET_SCOPE))
        with self.assertRaises(EditingAuthorizationError):
            verify_edit_ticket(KEY, ticket, **TICKET_SCOPE)

    def test_empty_or_short_encryption_key_still_means_not_configured(self):
        for key in ("", "   ", "short-key"):
            with self.subTest(key=key):
                self.set(editing_ticket_secret="", github_token_encryption_key=key)
                with self.assertRaises(EditingAuthorizationError):
                    create_edit_ticket(get_editing_ticket_secret(), ttl_seconds=60, **TICKET_SCOPE)
                with self.assertRaises(EditingAuthorizationError):
                    verify_edit_ticket(get_editing_ticket_secret(), "v1.a.b", **TICKET_SCOPE)

    def test_dedicated_secret_is_used_as_it_is(self):
        self.set(editing_ticket_secret=" dedicated-ticket-secret ", github_token_encryption_key=KEY)
        self.assertEqual(get_editing_ticket_secret(), "dedicated-ticket-secret")


class StartupValidationTests(SettingsCase):
    def messages(self, *, client_id="app-id", key=KEY, previous="", ticket=""):
        self.set(
            github_client_id=client_id,
            github_token_encryption_key=key,
            github_token_encryption_key_previous=previous,
            editing_ticket_secret=ticket,
        )
        with patch("config.logger") as logger:
            validate_secret_configuration()
        found = [(call[0], call.args[0]) for call in logger.method_calls]
        for _, message in found:
            for secret in (key, previous, ticket):
                if secret:
                    self.assertNotIn(secret, message)
        return found

    def assert_one(self, found, level, name):
        self.assertEqual([item[0] for item in found], [level])
        self.assertIn(name, found[0][1])

    def test_good_values_log_nothing(self):
        for key in (KEY, Fernet.generate_key().decode(), "0123456789" * 4):
            self.assertEqual(self.messages(key=key, ticket="t1" * 16, previous=OLD_KEY), [])

    def test_missing_or_short_key_is_one_error(self):
        for key in ("", "too-short", "aaaa"):
            self.assert_one(self.messages(key=key), "error", "GITHUB_TOKEN_ENCRYPTION_KEY")

    def test_repeated_character_key_is_one_warning(self):
        same_bytes = base64.urlsafe_b64encode(b"\x07" * 32).decode()
        for key in ("a" * 32, "A" * 43 + "=", same_bytes):
            self.assert_one(self.messages(key=key), "warning", "GITHUB_TOKEN_ENCRYPTION_KEY")

    def test_github_key_is_not_checked_when_github_is_off(self):
        self.assertEqual(self.messages(client_id="", key=""), [])

    def test_short_ticket_secret_and_bad_previous_key_are_warnings(self):
        self.assert_one(self.messages(ticket="test-editing-secret"), "warning", "EDITING_TICKET_SECRET")
        self.assert_one(self.messages(previous="stub"), "warning", "GITHUB_TOKEN_ENCRYPTION_KEY_PREVIOUS")

    def test_startup_runs_the_check_and_continues_with_a_bad_key(self):
        from main import app, lifespan

        self.set(github_client_id="app-id", github_token_encryption_key="bad", local_ingestion_worker=False)

        async def start():
            async with lifespan(app):
                return True

        with patch("main._bootstrap_schema", AsyncMock()), patch("main.close_async_client", AsyncMock()), \
             patch("main.get_turso_store", return_value=SimpleNamespace(close=AsyncMock())), \
             self.assertLogs("config", level="ERROR"):
            self.assertTrue(run(start()))


class TokenFormatTests(unittest.TestCase):
    def test_owned_token_opens_only_for_its_owner(self):
        value = encrypt_token("gho_a", KEY, user_id=USER)
        self.assertTrue(value.startswith("v2:"))
        self.assertEqual(decrypt_token(value, KEY, user_id=USER), "gho_a")
        for owner in (OTHER, "", None):
            with self.assertRaises(TokenCryptoError):
                decrypt_token(value, KEY, user_id=owner)

    def test_relabelling_the_format_does_not_drop_the_owner_check(self):
        owned = encrypt_token("gho_a", KEY, user_id=USER)
        self.assertNotEqual(decrypt_token("v1:" + owned[3:], KEY, user_id=OTHER), "gho_a")
        unowned = encrypt_token("gho_a", KEY)
        with self.assertRaises(TokenCryptoError):
            decrypt_token("v2:" + unowned[3:], KEY, user_id=OTHER)

    def test_previous_keys_only_help_when_listed(self):
        value = encrypt_token("gho_a", OLD_KEY, user_id=USER)
        with self.assertRaises(TokenCryptoError):
            decrypt_token(value, KEY, user_id=USER)
        self.assertEqual(decrypt_token(value, KEY, user_id=USER, previous_keys=["bad", OLD_KEY]), "gho_a")
        with self.assertRaises(TokenCryptoError):
            decrypt_token(value, KEY, user_id=OTHER, previous_keys=[OLD_KEY])


class StoredTokenTests(SettingsCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = TursoStore(f"file:{Path(self.tmp.name) / 'test.db'}", "local-token")
        self.user = SimpleNamespace(id=USER)
        self.revoke = AsyncMock(return_value=True)
        self.exchange = AsyncMock(return_value={"access_token": "gho_new", "scope": "public_repo"})
        self.profile = AsyncMock(return_value={"login": "hubuser", "id": 123})
        for name, value in (
            ("get_turso_store", lambda: self.store),
            ("revoke_token", self.revoke),
            ("exchange_code_for_token", self.exchange),
            ("get_authenticated_user", self.profile),
        ):
            item = patch(f"api.github_router.{name}", value)
            item.start()
            self.addCleanup(item.stop)
        self.set(
            github_client_id="app-id",
            github_client_secret="app-secret",
            github_token_encryption_key=KEY,
            github_token_encryption_key_previous="",
            github_redirect_uri="https://api.example.test/api/github/callback",
        )
        run(_ensure_github_table(self.store))

    def store_token(self, value, user_id=USER):
        run(self.store.execute(
            "INSERT INTO user_github_tokens VALUES (?, ?, ?, ?, ?, ?)",
            [user_id, "123", "hubuser", value, "public_repo", "2026-09-03T12:00:00Z"],
        ))

    def stored(self, user_id=USER):
        row = run(self.store.fetch_one("SELECT access_token FROM user_github_tokens WHERE user_id = ?", [user_id]))
        return row and row["access_token"]

    def load(self, user_id=USER):
        return run(_load_token(self.store, user_id))[0]

    # ---------------------------------------------------- rotation and owner

    def test_row_under_a_previous_key_loads_and_is_rewritten(self):
        self.set(github_token_encryption_key_previous=f"stub, {OLD_KEY}")
        for value in (encrypt_token("gho_a", OLD_KEY), encrypt_token("gho_a", OLD_KEY, user_id=USER)):
            with self.subTest(prefix=value[:3]):
                run(self.store.execute("DELETE FROM user_github_tokens"))
                self.store_token(value)
                self.assertEqual(self.load(), "gho_a")
                self.assertEqual(decrypt_token(self.stored(), KEY, user_id=USER), "gho_a")

    def test_a_previous_key_that_contains_a_comma_still_opens_its_rows(self):
        comma_key = "test-only-retired,encryption-secret-with-a-comma-0003"
        self.set(github_token_encryption_key_previous=comma_key)
        self.store_token(encrypt_token("gho_a", comma_key))
        self.assertEqual(self.load(), "gho_a")
        self.assertEqual(decrypt_token(self.stored(), KEY, user_id=USER), "gho_a")

    def test_row_under_a_previous_key_is_revoked_on_disconnect(self):
        self.set(github_token_encryption_key_previous=OLD_KEY)
        self.store_token(encrypt_token("gho_a", OLD_KEY))
        run(github_disconnect(self.user))
        self.revoke.assert_awaited_once_with("app-id", "app-secret", "gho_a")
        self.assertIsNone(self.stored())

    def test_without_previous_keys_an_old_row_needs_a_reconnect(self):
        value = encrypt_token("gho_a", OLD_KEY)
        self.store_token(value)
        with self.assertRaises(HTTPException) as refused:
            self.load()
        self.assertEqual(refused.exception.status_code, 401)
        self.assertEqual(self.stored(), value)

    def test_v1_and_plaintext_rows_load_and_become_owned(self):
        for value in (encrypt_token("gho_a", KEY), "gho_a"):
            with self.subTest(prefix=value[:3]):
                run(self.store.execute("DELETE FROM user_github_tokens"))
                self.store_token(value)
                self.assertEqual(self.load(), "gho_a")
                self.assertTrue(self.stored().startswith("v2:"))
                self.assertEqual(self.load(), "gho_a")

    def test_a_current_row_is_not_rewritten(self):
        value = encrypt_token("gho_a", KEY, user_id=USER)
        self.store_token(value)
        self.load()
        self.assertEqual(self.stored(), value)

    def test_a_failed_rewrite_does_not_block_the_token(self):
        self.store_token(encrypt_token("gho_a", KEY))
        with self.failing("UPDATE user_github_tokens"):
            self.assertEqual(self.load(), "gho_a")

    def test_a_ciphertext_copied_to_another_user_is_refused_and_never_sent(self):
        value = encrypt_token("gho_a", KEY, user_id=USER)
        self.store_token(value, OTHER)
        with self.assertRaises(HTTPException) as refused:
            self.load(OTHER)
        self.assertEqual(refused.exception.status_code, 401)
        self.assertEqual(self.stored(OTHER), value)
        run(github_disconnect(SimpleNamespace(id=OTHER)))
        self.revoke.assert_not_awaited()

    # ------------------------------------------------------------ connecting

    def start(self):
        url = run(github_login(redirect_to="/app", current_user=self.user))["authorization_url"]
        return CompleteGithubRequest(code="CODE", state=parse_qs(urlparse(url).query)["state"][0])

    def refuse(self, payload, status_code):
        with self.assertRaises(HTTPException) as refused:
            run(github_complete(payload, current_user=self.user))
        self.assertEqual(refused.exception.status_code, status_code)
        # Server variable names belong in the log, not in the answer.
        self.assertNotRegex(refused.exception.detail, r"GITHUB_|Render")

    def failing(self, statement):
        real = self.store.execute

        async def execute(sql, *args, **kwargs):
            if sql.startswith(statement):
                raise RuntimeError("database is down")
            return await real(sql, *args, **kwargs)

        return patch.object(self.store, "execute", execute)

    def test_an_unusable_key_leaves_the_state_unused_and_asks_github_nothing(self):
        payload = self.start()
        for key in ("", "too-short"):
            with patch.object(settings, "github_token_encryption_key", key), self.assertLogs("api.github_router", "ERROR") as logs:
                self.refuse(payload, 503)
            self.assertIn("GITHUB_TOKEN_ENCRYPTION_KEY", logs.output[0])
        self.exchange.assert_not_awaited()
        self.assertTrue(run(github_complete(payload, current_user=self.user))["connected"])
        self.assertEqual(decrypt_token(self.stored(), KEY, user_id=USER), "gho_new")

    def test_a_failed_insert_revokes_the_new_token_and_keeps_the_old_row(self):
        old = encrypt_token("gho_old", KEY, user_id=USER)
        self.store_token(old)
        payload = self.start()
        with self.failing("INSERT INTO user_github_tokens"), self.assertLogs("api.github_router", "ERROR") as logs:
            self.refuse(payload, 500)
        self.revoke.assert_awaited_once_with("app-id", "app-secret", "gho_new")
        self.assertEqual(self.stored(), old)
        self.assertNotIn("gho_new", "\n".join(logs.output))

    def test_a_failed_insert_never_revokes_the_token_already_stored(self):
        self.store_token(encrypt_token("gho_new", KEY, user_id=USER))
        payload = self.start()
        with self.failing("INSERT INTO user_github_tokens"):
            self.refuse(payload, 500)
        self.revoke.assert_not_awaited()

    def test_a_failed_profile_call_revokes_the_new_token(self):
        self.profile.side_effect = GitHubAPIError("profile failed")
        self.refuse(self.start(), 400)
        self.revoke.assert_awaited_once_with("app-id", "app-secret", "gho_new")
        self.assertIsNone(self.stored())

    def test_an_encryption_failure_revokes_the_new_token(self):
        payload = self.start()
        with patch("api.github_router.encrypt_token", side_effect=TokenCryptoError("bad")):
            self.refuse(payload, 503)
        self.revoke.assert_awaited_once_with("app-id", "app-secret", "gho_new")

    def test_a_failed_exchange_has_nothing_to_revoke(self):
        self.exchange.side_effect = GitHubAPIError("bad code")
        self.refuse(self.start(), 400)
        self.revoke.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
