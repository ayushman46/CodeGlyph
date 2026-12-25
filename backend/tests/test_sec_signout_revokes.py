"""Sign-out reaches the user's other cached tokens (r2-supabase-auth-3).

The browser used to revoke the session first and call the API second. When
its token was not cached (an idle user), the API could no longer verify it,
answered 401, and another cached token of that user kept working until its
entry expired. The browser now asks the API first, which revokes the sessions
upstream itself and then evicts. Supabase is always mocked here.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient

import api.auth as auth
from config import settings

OWNERS = {"token-a1": "user-a", "token-a2": "user-a", "token-b1": "user-b"}


def authenticate(token: str) -> auth.AuthenticatedUser:
    return auth.get_current_user(HTTPAuthorizationCredentials(scheme="Bearer", credentials=token))


class SignOutRevokesTests(unittest.TestCase):
    def setUp(self):
        auth.clear_auth_cache()
        self.addCleanup(auth.clear_auth_cache)
        self.revoked = set()

        def get_user(token):
            if token in self.revoked or token not in OWNERS:
                raise RuntimeError("session not found")
            return SimpleNamespace(user=SimpleNamespace(id=OWNERS[token]))

        def revoke(token, _scope):
            self.revoked.update(other for other, owner in OWNERS.items() if owner == OWNERS[token])

        self.supabase = MagicMock()
        self.supabase.auth.get_user.side_effect = get_user
        self.supabase.auth.admin.sign_out.side_effect = revoke
        for target in (patch.object(auth, "supabase", self.supabase), patch.object(settings, "auth_cache_seconds", 120)):
            target.start()
            self.addCleanup(target.stop)

    def sign_out(self, token: str):
        import main

        return TestClient(main.app).post("/api/auth/signout", headers={"Authorization": f"Bearer {token}"})

    def test_an_uncached_token_still_ends_the_users_other_cached_session(self):
        authenticate("token-a2")
        authenticate("token-b1")
        self.assertEqual(self.sign_out("token-a1").status_code, 204)
        self.supabase.auth.admin.sign_out.assert_called_once_with("token-a1", "global")
        # Never the shared client's own session.
        self.supabase.auth.sign_out.assert_not_called()
        for token in ("token-a1", "token-a2"):
            with self.assertRaises(HTTPException) as refused:
                authenticate(token)
            self.assertEqual(refused.exception.status_code, 401)
        self.assertEqual(authenticate("token-b1").id, "user-b")

    def test_a_token_cached_during_the_revocation_is_evicted_too(self):
        def revoke(_token, _scope):
            authenticate("token-a2")
            self.revoked.update({"token-a1", "token-a2"})

        self.supabase.auth.admin.sign_out.side_effect = revoke
        self.assertEqual(self.sign_out("token-a1").status_code, 204)
        self.assertNotIn("user-a", auth._auth_cache_keys_by_user)

    def test_eviction_happens_when_supabase_cannot_revoke_and_the_log_has_no_token(self):
        authenticate("token-a2")
        self.supabase.auth.admin.sign_out.side_effect = RuntimeError("failed for token-a1")
        with self.assertLogs("api.auth", level="WARNING") as logs:
            self.assertEqual(self.sign_out("token-a1").status_code, 204)
        self.assertNotIn("user-a", auth._auth_cache_keys_by_user)
        self.assertNotIn("token-a1", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
