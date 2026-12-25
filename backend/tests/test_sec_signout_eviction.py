"""Signing out evicts the user's cached sessions at once (sec-authz-1).

A verified session is reused for up to AUTH_CACHE_SECONDS without asking
Supabase. Before this, nothing told the API about a sign-out, so a copied
token kept working for that window after the session was revoked upstream.
Supabase is always mocked here.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient

import api.auth as auth
from config import settings


def bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


OWNERS = {"token-a1": "user-a", "token-a2": "user-a", "token-b1": "user-b"}


class SignOutEvictionTests(unittest.TestCase):
    def setUp(self):
        auth.clear_auth_cache()
        self.addCleanup(auth.clear_auth_cache)
        self.revoked = set()

        def get_user(token):
            if token in self.revoked or token not in OWNERS:
                raise RuntimeError("session not found")
            return SimpleNamespace(user=SimpleNamespace(id=OWNERS[token]))

        self.supabase = MagicMock()
        self.supabase.auth.get_user.side_effect = get_user
        for target in (patch.object(auth, "supabase", self.supabase), patch.object(settings, "auth_cache_seconds", 120)):
            target.start()
            self.addCleanup(target.stop)

    def calls(self) -> int:
        return self.supabase.auth.get_user.call_count

    def warm(self):
        for token in OWNERS:
            auth.get_current_user(bearer(token))
        self.assertEqual(self.calls(), 3)
        # Cached: a second use does not reach Supabase.
        for token in OWNERS:
            auth.get_current_user(bearer(token))
        self.assertEqual(self.calls(), 3)

    def test_forgetting_a_user_evicts_all_of_their_tokens_and_nobody_elses(self):
        self.warm()
        self.assertEqual(auth.forget_user_sessions("user-a"), 2)
        self.assertNotIn("user-a", auth._auth_cache_keys_by_user)
        self.assertEqual(len(auth._auth_cache), 1)
        self.assertEqual(set(auth._auth_cache_keys_by_user), {"user-b"})
        # The other user's session is still served from the cache...
        auth.get_current_user(bearer("token-b1"))
        self.assertEqual(self.calls(), 3)
        # ...while each of the forgotten user's tokens is verified again.
        auth.get_current_user(bearer("token-a1"))
        auth.get_current_user(bearer("token-a2"))
        self.assertEqual(self.calls(), 5)
        # Forgetting a user with nothing cached is a no-op.
        self.assertEqual(auth.forget_user_sessions("nobody"), 0)

    def test_revoked_token_stops_working_right_after_sign_out(self):
        import main

        client = TestClient(main.app)
        self.warm()
        # Supabase has revoked every session of user-a (its default scope).
        self.revoked.update({"token-a1", "token-a2"})
        # Without the sign-out call the cached token would still be honoured.
        self.assertEqual(auth.get_current_user(bearer("token-a2")).id, "user-a")

        response = client.post("/api/auth/signout", headers={"Authorization": "Bearer token-a1"})
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.content, b"")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn("user-a", auth._auth_cache_keys_by_user)
        # Both of the user's tokens, not only the one presented, are refused.
        for token in ("token-a1", "token-a2"):
            with self.assertRaises(HTTPException) as refused:
                auth.get_current_user(bearer(token))
            self.assertEqual(refused.exception.status_code, 401)
        self.assertNotIn("user-a", auth._auth_cache_keys_by_user)
        self.assertEqual(auth.get_current_user(bearer("token-b1")).id, "user-b")

    def test_sign_out_with_an_uncached_revoked_token_is_refused_and_caches_nothing(self):
        import main

        client = TestClient(main.app)
        self.revoked.add("token-a1")
        response = client.post("/api/auth/signout", headers={"Authorization": "Bearer token-a1"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(len(auth._auth_cache), 0)
        self.assertEqual(auth._auth_cache_keys_by_user, {})

    def test_sign_out_requires_a_bearer_token(self):
        import main

        self.warm()
        response = TestClient(main.app).post("/api/auth/signout")
        self.assertIn(response.status_code, {401, 403})
        self.assertEqual(len(auth._auth_cache), 3)


if __name__ == "__main__":
    unittest.main()
