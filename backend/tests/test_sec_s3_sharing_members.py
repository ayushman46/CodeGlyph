"""An owner's role change or removal is confirmed only when it was stored.

A member can leave between the owner's lookup and the write. Nothing is
recorded then, and a link that still works brings them back with the link's
own role, so the owner must not be told that the change was made.
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

# Works both as tests.<module> from backend/ and under discovery in tests/.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_000_environment  # noqa: E402,F401  (isolate from real services first)

import api.sharing_router as sharing  # noqa: E402
from api.auth import AuthenticatedUser  # noqa: E402
from test_team_access import OWNER, REPO, VIEWER, TeamAccessCase  # noqa: E402


class MemberLeavesDuringOwnerChangeTests(TeamAccessCase):
    def setUp(self):
        super().setUp()
        token = self.invite()["token"]
        self.assertEqual(self.call(VIEWER, "POST", f"/invites/{token}/accept").status_code, 200)

    def while_leaving(self, method, **request):
        """The owner's request; the member leaves after its lookup, before its write."""
        real = sharing._active_member

        async def lookup_then_left(store, repo_id, member_id):
            member = await real(store, repo_id, member_id)
            await sharing.leave_repository(
                REPO, AuthenticatedUser(id=VIEWER, access_token="test", raw_user={}))
            return member

        with patch.object(sharing, "_active_member", lookup_then_left):
            return self.call(OWNER, method, f"/repos/{REPO}/members/{VIEWER}", **request)

    def test_a_removal_that_stored_nothing_is_not_confirmed(self):
        self.assertEqual(self.while_leaving("DELETE").status_code, 404)

    def test_a_role_change_that_stored_nothing_is_not_confirmed(self):
        self.assertEqual(self.while_leaving("PATCH", json={"role": "editor"}).status_code, 404)

    def test_changes_to_a_current_member_still_succeed(self):
        path = f"/repos/{REPO}/members/{VIEWER}"
        self.assertEqual(self.call(OWNER, "PATCH", path, json={"role": "editor"}).status_code, 200)
        self.assertEqual(self.call(OWNER, "DELETE", path).status_code, 200)


if __name__ == "__main__":
    unittest.main()
