"""Stored answers and edit proposals stay bounded (r2-abuse-cost-5)."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_000_environment  # noqa: E402,F401  (isolate from real services first)

import test_answer_trust as trust  # noqa: E402
import test_answers_and_editing as answers  # noqa: E402
from api.query_router import persist_proposal  # noqa: E402
from config import settings  # noqa: E402

run = answers.run


class StoredCitationTests(answers.EndpointTestCase):
    ask = trust.AnswerTrustEndpointTests.ask
    continue_answer = trust.AnswerTrustEndpointTests.continue_answer
    stored = trust.AnswerTrustEndpointTests.stored

    def test_a_complete_answer_is_stored_without_the_cited_code(self):
        done = self.ask(trust.stream_of("Checked in `src/auth.py:L1-L6`."))[-1][1]
        self.assertTrue(all(item["content"] for item in done["citations"]))  # the client still gets it
        stored = self.stored(done["message_id"])["citations"]
        self.assertEqual([item["file_path"] for item in stored], [item["file_path"] for item in done["citations"]])
        self.assertFalse(any("content" in item for item in stored))

    def test_a_cut_off_answer_keeps_the_code_until_it_is_finished(self):
        message_id = self.ask(trust.stream_of(trust.CUT_ANSWER, trust.ANSWER_TRUNCATED))[-1][1]["message_id"]
        self.assertTrue(all(item["content"] for item in self.stored(message_id)["citations"]))
        # Stopped at the limit again: it can be continued again, so the code stays.
        again = self.continue_answer(message_id, trust.stream_of("A little more. ", trust.ANSWER_TRUNCATED))
        self.assertEqual(again[-1][1]["mode"], "truncated")
        self.assertTrue(all(item["content"] for item in self.stored(message_id)["citations"]))
        done = self.continue_answer(message_id, trust.stream_of("The end."))[-1][1]
        self.assertEqual(done["mode"], "rag")
        self.assertTrue(all(item["content"] for item in done["citations"]))
        self.assertFalse(any("content" in item for item in self.stored(message_id)["citations"]))


class ProposalRetentionTests(answers.DatabaseTestCase):
    def setUp(self):
        super().setUp()
        run(answers.seed_repo(self.store))
        item = patch.object(settings, "max_stored_proposals_per_user", 3)
        item.start()
        self.addCleanup(item.stop)

    def save(self, name, user_id=answers.USER):
        run(persist_proposal(self.store, {"id": name, "files": []}, repo={"id": answers.REPO_ID},
                             repo_name=answers.REPO_NAME, user_id=user_id))

    def saved(self, user_id=answers.USER):
        return [row["id"] for row in run(self.store.fetch_all(
            "SELECT id FROM edit_proposals WHERE user_id = ? ORDER BY created_at, id", [user_id]))]

    def test_only_the_newest_proposals_of_that_user_are_kept(self):
        self.save("other-1", "someone-else")
        for index in range(5):
            self.save(f"p{index}")
        self.assertEqual(self.saved(), ["p2", "p3", "p4"])
        self.assertEqual(self.saved("someone-else"), ["other-1"])

    def test_proposals_saved_before_the_migration_are_never_removed(self):
        for index in range(5):
            run(self.store.execute(
                "INSERT INTO edit_proposals (id, user_id, repo_id, repo_name, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                [f"old{index}", answers.USER, answers.REPO_ID, answers.REPO_NAME, json.dumps({}),
                 f"2020-01-0{index + 1}T00:00:00+00:00"],
            ))
        for index in range(4):
            self.save(f"p{index}")
        self.assertEqual(self.saved(), [*(f"old{index}" for index in range(5)), "p1", "p2", "p3"])

    def test_zero_keeps_everything_and_a_failed_cleanup_never_fails_the_edit(self):
        with patch.object(settings, "max_stored_proposals_per_user", 0):
            for index in range(5):
                self.save(f"p{index}")
        self.assertEqual(len(self.saved()), 5)
        run(self.store.execute("DROP TABLE retention_start"))
        with self.assertLogs("api.query_router", "WARNING"):
            self.save("p5")
        self.assertEqual(len(self.saved()), 6)


if __name__ == "__main__":
    unittest.main()
