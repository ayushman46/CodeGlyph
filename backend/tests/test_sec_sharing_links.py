"""Invite and shared-answer links: races, caps, listing, erasure and privacy.

* Accepting an invite re-checks the revoke/removal in the write itself, so a
  request in flight cannot undo what the owner just did.
* Sharing an answer by its text refuses to guess between identical answers.
* Every active answer link is listed, so every one can be stopped.
* Caps hold under parallel requests, creation is rate limited, and stopping a
  share erases its copy.
* A link holder never sees the sharer's email or account id.
* The access log never holds GitHub's authorization code or state.
"""

import asyncio
import json
import logging
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

# Works both as tests.<module> from backend/ and under discovery in tests/.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_000_environment  # noqa: E402,F401  (isolate from real services first)

from fastapi import HTTPException  # noqa: E402

import api.sharing_router as sharing  # noqa: E402
from api.auth import AuthenticatedUser  # noqa: E402
from config import SHARE_LINKS_PER_MINUTE, UserRequestLimiter  # noqa: E402
from test_team_access import OWNER, REPO, REPO_ID, STRANGER, VIEWER, TeamAccessCase, run  # noqa: E402

ANSWER = "No evidence was found for this question in the indexed code."


def user(user_id, **metadata):
    return AuthenticatedUser(
        id=user_id, access_token="test", raw_user={"email": f"{user_id}@example.test", "user_metadata": metadata},
    )


def ago(**delta):
    return (datetime.now(UTC) - timedelta(**delta)).isoformat()


class SharingCase(TeamAccessCase):
    def message(self, message_id, role, content, created_at, conversation_id):
        run(self.store.execute(
            "INSERT INTO chat_messages (id, repo_id, user_id, role, content, created_at, conversation_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [message_id, REPO_ID, OWNER, role, content, created_at, conversation_id],
        ))

    def share_row(self, share_id, created_at=None, revoked_at=None, snapshot=None):
        run(self.store.execute(
            "INSERT INTO answer_shares (id, user_id, repo_id, message_id, token_hash, snapshot_json, created_at, revoked_at) "
            "VALUES (?, ?, ?, 'a-1', ?, ?, ?, ?)",
            [share_id, OWNER, REPO_ID, sharing.hash_token(share_id), json.dumps(snapshot or {"question": share_id}),
             created_at or ago(), revoked_at],
        ))

    def share(self, **body):
        return self.call(OWNER, "POST", "/answers/share", json={"repo_name": REPO, **body})


class AcceptRaceTests(SharingCase):
    def accept_while(self, token, change):
        """Accept as VIEWER; ``change`` runs after the checks and before the write."""
        real = sharing.taken_repository_names

        async def interrupted(store, user_id):
            with patch.object(sharing, "taken_repository_names", real):
                await change()
            return await real(store, user_id)

        with patch.object(sharing, "taken_repository_names", interrupted):
            return self.call(VIEWER, "POST", f"/invites/{token}/accept")

    def test_a_link_revoked_during_the_request_does_not_join(self):
        created = self.invite()

        async def revoke():
            await sharing.revoke_invite(REPO, created["invite"]["id"], user(OWNER))

        refused = self.accept_while(created["token"], revoke)
        self.assertEqual((refused.status_code, refused.headers.get("x-error-code")), (410, "invite_revoked"))
        self.assertEqual(self.rows("SELECT * FROM repo_members"), [])
        self.assertEqual(self.rows("SELECT accepted_count FROM repo_invites"), [{"accepted_count": 0}])

    def test_a_link_revoked_during_a_rejoin_does_not_bring_them_back(self):
        created = self.invite()
        self.call(VIEWER, "POST", f"/invites/{created['token']}/accept")
        self.call(VIEWER, "DELETE", f"/repos/{REPO}/membership")

        async def revoke():
            await sharing.revoke_invite(REPO, created["invite"]["id"], user(OWNER))

        self.assertEqual(self.accept_while(created["token"], revoke).status_code, 410)
        self.assertEqual(self.call(VIEWER, "GET", f"/status/{REPO}").status_code, 404)

    def test_a_removal_during_a_rejoin_is_not_undone(self):
        token = self.invite()["token"]
        self.call(VIEWER, "POST", f"/invites/{token}/accept")
        self.call(VIEWER, "DELETE", f"/repos/{REPO}/membership")

        async def rejoin_then_removed():
            await sharing.accept_invite(token, user(VIEWER))
            await sharing.remove_member(REPO, VIEWER, user(OWNER))

        refused = self.accept_while(token, rejoin_then_removed)
        self.assertEqual((refused.status_code, refused.headers.get("x-error-code")), (403, "share_removed"))
        self.assertIn("removed your access", refused.json()["detail"])
        self.assertEqual(self.call(VIEWER, "GET", f"/status/{REPO}").status_code, 404)

    def test_a_role_change_during_a_rejoin_is_not_undone(self):
        token = self.invite("editor")["token"]
        self.call(VIEWER, "POST", f"/invites/{token}/accept")
        self.call(VIEWER, "DELETE", f"/repos/{REPO}/membership")

        async def rejoin_demoted_then_left():
            await sharing.accept_invite(token, user(VIEWER))
            await sharing.change_member_role(REPO, VIEWER, sharing.RoleRequest(role="viewer"), user(OWNER))
            await sharing.leave_repository(REPO, user(VIEWER))

        self.assertEqual(self.accept_while(token, rejoin_demoted_then_left).status_code, 409)
        # Opening the link again works, with the role the owner set.
        self.assertEqual(self.call(VIEWER, "POST", f"/invites/{token}/accept").json()["role"], "viewer")

    def test_two_accepts_by_one_person_both_succeed(self):
        for rejoining in (False, True):
            with self.subTest(rejoining=rejoining):
                token = self.invite()["token"]
                inner = []

                async def same_person_joins():
                    inner.append(await sharing.accept_invite(token, user(VIEWER)))

                outer = self.accept_while(token, same_person_joins)
                self.assertEqual(outer.status_code, 200, outer.text)
                self.assertEqual((outer.json()["repo_name"], inner[0]["repo_name"]), (REPO, REPO))
                self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM repo_members WHERE removed_at IS NULL"), [{"n": 1}])
                self.call(VIEWER, "DELETE", f"/repos/{REPO}/membership")


class IdenticalAnswerTests(SharingCase):
    def setUp(self):
        super().setUp()
        self.message("q-a", "user", "Where are retries configured?", "2026-10-02T10:00:00.000001+00:00", "conv-a")
        self.message("a-a", "assistant", ANSWER, "2026-10-02T10:00:00.000002+00:00", "conv-a")
        self.message("q-b", "user", "Private question?", "2026-10-02T10:00:00.000003+00:00", "conv-b")
        self.message("a-b", "assistant", ANSWER, "2026-10-02T10:00:00.000004+00:00", "conv-b")

    def test_text_that_matches_two_answers_is_refused_not_guessed(self):
        refused = self.share(message_id="client-side-id", answer=ANSWER)
        self.assertEqual(refused.status_code, 409)
        self.assertIn("more than one saved answer", refused.json()["detail"])
        self.assertEqual(self.rows("SELECT * FROM answer_shares"), [])

    def test_the_stored_id_shares_its_own_question(self):
        created = self.share(message_id="a-a", answer=ANSWER)
        self.assertEqual(created.status_code, 200, created.text)
        shown = self.call(STRANGER, "GET", f"/shared-answers/{created.json()['token']}").json()
        self.assertEqual(shown["question"], "Where are retries configured?")


class AnswerLinkLifecycleTests(SharingCase):
    def setUp(self):
        super().setUp()
        self.message("a-1", "assistant", ANSWER, "2026-10-02T10:00:00+00:00", "conv-a")

    def test_every_active_link_is_listed_and_the_oldest_can_be_stopped(self):
        ids = [f"share-{index:03d}" for index in range(sharing.MAX_ACTIVE_ANSWER_SHARES)]
        for index, share_id in enumerate(ids):
            self.share_row(share_id, created_at=(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=index)).isoformat())
        listed = self.call(OWNER, "GET", "/answers/shares").json()["shares"]
        self.assertEqual([item["id"] for item in listed], ids[::-1])
        self.assertEqual(self.share(message_id="a-1").status_code, 409)
        self.assertEqual(self.call(OWNER, "DELETE", f"/answers/shares/{ids[0]}").status_code, 200)
        self.assertEqual(len(self.call(OWNER, "GET", "/answers/shares").json()["shares"]), len(ids) - 1)
        self.assertEqual(self.share(message_id="a-1").status_code, 200)

    def test_stopping_a_share_erases_its_copy(self):
        created = self.share(message_id="a-1").json()
        for _ in range(2):  # stopping twice still succeeds
            self.assertEqual(self.call(OWNER, "DELETE", f"/answers/shares/{created['id']}").status_code, 200)
        row = self.rows("SELECT * FROM answer_shares")[0]
        self.assertTrue(row["revoked_at"])
        self.assertNotIn(ANSWER, str(row))

    def test_rows_revoked_a_while_ago_are_deleted_when_sharing_again(self):
        self.share_row("active-old", created_at=ago(days=400))
        self.share_row("revoked-old", revoked_at=ago(days=2))
        self.share_row("revoked-new", revoked_at=ago(hours=1))
        created = self.share(message_id="a-1").json()
        self.assertEqual({row["id"] for row in self.rows("SELECT id FROM answer_shares")},
                         {"active-old", "revoked-new", created["id"]})

    def test_parallel_requests_cannot_pass_the_cap(self):
        async def burst():
            payload = sharing.AnswerShareRequest(repo_name=REPO, message_id="a-1")
            return await asyncio.gather(*(sharing.share_answer(payload, user(OWNER)) for _ in range(6)), return_exceptions=True)

        with patch.object(sharing, "MAX_ACTIVE_ANSWER_SHARES", 2):
            results = run(burst())
        refused = [item for item in results if isinstance(item, HTTPException)]
        self.assertEqual([item.status_code for item in refused], [409] * 4)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM answer_shares"), [{"n": 2}])


class InviteLifecycleTests(SharingCase):
    def test_parallel_requests_cannot_pass_the_cap(self):
        async def burst():
            return await asyncio.gather(
                *(sharing.create_invite(REPO, sharing.InviteRequest(), user(OWNER)) for _ in range(6)), return_exceptions=True,
            )

        with patch.object(sharing, "MAX_ACTIVE_INVITES", 2):
            results = run(burst())
        self.assertEqual([item.status_code for item in results if isinstance(item, HTTPException)], [409] * 4)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM repo_invites"), [{"n": 2}])

    def test_long_ended_invites_are_deleted_unless_a_member_joined_with_them(self):
        def end(invite, column, when):
            run(self.store.execute(f"UPDATE repo_invites SET {column} = ? WHERE id = ?", [when, invite["invite"]["id"]]))
            return invite["invite"]["id"]

        used = self.invite()
        self.call(VIEWER, "POST", f"/invites/{used['token']}/accept")
        invites = [self.invite() for _ in range(5)]
        kept = {
            end(used, "revoked_at", ago(days=31)),
            end(invites[0], "revoked_at", ago(days=29)),
            end(invites[1], "expires_at", ago(days=29)),
            invites[2]["invite"]["id"],
        }
        end(invites[3], "revoked_at", ago(days=31))
        end(invites[4], "expires_at", ago(days=31))
        kept.add(self.invite()["invite"]["id"])
        self.assertEqual({row["id"] for row in self.rows("SELECT id FROM repo_invites")}, kept)


class LinkRateLimitTests(SharingCase):
    def test_invites_and_answer_links_share_one_allowance_per_person(self):
        self.message("a-1", "assistant", ANSWER, "2026-10-02T10:00:00+00:00", "conv-a")
        self.assertGreater(SHARE_LINKS_PER_MINUTE, sharing.MAX_ACTIVE_INVITES)
        with patch.object(sharing, "share_request_limiter", UserRequestLimiter(2, 2)):
            self.invite()
            created = self.share(message_id="a-1")
            self.assertEqual(created.status_code, 200)
            # Stopping a link does not hand the allowance back.
            self.call(OWNER, "DELETE", f"/answers/shares/{created.json()['id']}")
            for refused in (
                self.share(message_id="a-1"),
                self.call(OWNER, "POST", f"/repos/{REPO}/invites", json={"role": "viewer"}),
            ):
                self.assertEqual((refused.status_code, refused.headers.get("retry-after")), (429, "60"))
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM answer_shares"), [{"n": 1}])


class SharerPrivacyTests(SharingCase):
    def test_the_public_label_is_a_name_or_neutral_never_an_email_or_id(self):
        for metadata, expected in (
            ({"full_name": "  Ann   Example "}, "Ann Example"),
            ({"name": "Ann"}, "Ann"),
            ({"full_name": "ann@example.test", "name": "Ann"}, "Ann"),
            ({"full_name": "ann@example.test"}, "A CodeGlyph user"),
            ({}, "A CodeGlyph user"),
            ({"full_name": "x" * 500}, "x" * 120),
        ):
            with self.subTest(metadata=metadata):
                self.assertEqual(sharing.public_label(user(OWNER, **metadata)), expected)
        self.assertEqual(sharing.account_label(user(OWNER, full_name="Ann")), f"{OWNER}@example.test")

    def test_a_shared_answer_stores_the_name_not_the_email(self):
        self.message("a-1", "assistant", ANSWER, "2026-10-02T10:00:00+00:00", "conv-a")
        payload = sharing.AnswerShareRequest(repo_name=REPO, message_id="a-1")
        created = run(sharing.share_answer(payload, user(OWNER, full_name="Ann Example")))
        shown = self.call(STRANGER, "GET", f"/shared-answers/{created['token']}")
        self.assertEqual(shown.json()["shared_by"], "Ann Example")
        self.assertNotIn("@", str(self.rows("SELECT snapshot_json FROM answer_shares")))

    def test_links_made_before_this_change_hide_the_stored_email_or_id(self):
        for index, stored in enumerate((f"{OWNER}@example.test", OWNER, "", None)):
            with self.subTest(stored=stored):
                token = f"{index}" * 43
                self.share_row(token, snapshot={"question": "Q", "answer": "A", "shared_by": stored})
                shown = self.call(STRANGER, "GET", f"/shared-answers/{token}")
                self.assertEqual(shown.status_code, 200, shown.text)
                self.assertEqual(shown.json()["shared_by"], "A CodeGlyph user")
                self.assertNotIn(OWNER, shown.text)


class OAuthCallbackLogTests(unittest.TestCase):
    def test_the_access_log_drops_the_authorization_code_and_state(self):
        for path in ("/api/github/callback", "/api/github/callback/"):
            with self.subTest(path=path):
                record = logging.LogRecord(
                    "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                    ("127.0.0.1:50000", "GET", f"{path}?code=SECRETCODE&state=SECRETSTATE", "1.1", 303), None,
                )
                self.assertTrue(sharing.RedactLinkTokens().filter(record))
                self.assertEqual(record.getMessage(), f'127.0.0.1:50000 - "GET {path}?[redacted] HTTP/1.1" 303')

    def test_other_paths_and_queries_are_unchanged(self):
        for path in ("/api/github/callback", "/api/github/status?x=1", "/api/repos/ky/search?q=callback"):
            self.assertEqual(sharing.redact_link_tokens(path), path)


if __name__ == "__main__":
    unittest.main()
