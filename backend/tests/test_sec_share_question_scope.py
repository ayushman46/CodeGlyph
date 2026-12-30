"""A shared answer's question comes from the answer's own conversation.

A user can have several conversations in one repository. The snapshot used to
take the newest question by time across all of them, so two turns finishing
close together (question A, question B, answer A) froze question B, from a
different private conversation, into the link shown to every holder.
"""

import sys
import unittest
from pathlib import Path

# Neighbouring test modules import each other by bare name, so make that work
# both under discovery and under `python -m unittest tests.<module>`.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_000_environment  # noqa: E402,F401  (isolate from real services first)

from test_team_access import OWNER, REPO, REPO_ID, STRANGER, TeamAccessCase, run  # noqa: E402

ANSWER_A = "Retries are configured in `source/retry.ts:L1-L3`."
QUESTION_A = "Where are retries configured?"
QUESTION_B = "Private: how do we rotate the billing webhook secret?"


class ShareQuestionScopeTests(TeamAccessCase):
    def message(self, message_id, role, content, created_at, conversation_id, user_id=OWNER):
        run(self.store.execute(
            "INSERT INTO chat_messages (id, repo_id, user_id, role, content, created_at, conversation_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [message_id, REPO_ID, user_id, role, content, created_at, conversation_id],
        ))

    def shared_question(self, message_id):
        created = self.call(OWNER, "POST", "/answers/share", json={"repo_name": REPO, "message_id": message_id})
        self.assertEqual(created.status_code, 200, created.text)
        shown = self.call(STRANGER, "GET", f"/shared-answers/{created.json()['token']}")
        self.assertEqual(shown.status_code, 200, shown.text)
        self.assertEqual(shown.json()["answer"], ANSWER_A)
        return shown.json()["question"]

    def test_interleaved_turns_keep_the_question_of_the_answers_conversation(self):
        self.message("q-a", "user", QUESTION_A, "2026-10-02T10:00:00.000001+00:00", "conv-a")
        self.message("q-b", "user", QUESTION_B, "2026-10-02T10:00:00.000002+00:00", "conv-b")
        self.message("a-a", "assistant", ANSWER_A, "2026-10-02T10:00:00.000003+00:00", "conv-a")
        self.assertEqual(self.shared_question("a-a"), QUESTION_A)
        listed = self.call(OWNER, "GET", "/answers/shares").json()["shares"]
        self.assertEqual([item["question"] for item in listed], [QUESTION_A])

    def test_an_answer_without_its_own_question_shares_no_question(self):
        self.message("q-b", "user", QUESTION_B, "2026-10-02T10:00:00.000002+00:00", "conv-b")
        self.message("a-a", "assistant", ANSWER_A, "2026-10-02T10:00:00.000003+00:00", "conv-a")
        self.assertEqual(self.shared_question("a-a"), "")

    def test_messages_from_before_conversations_still_pair_up(self):
        self.message("q-old", "user", QUESTION_A, "2026-10-02T09:00:00.000001+00:00", None)
        self.message("q-b", "user", QUESTION_B, "2026-10-02T09:00:00.000002+00:00", "conv-b")
        self.message("a-old", "assistant", ANSWER_A, "2026-10-02T09:00:00.000003+00:00", None)
        self.assertEqual(self.shared_question("a-old"), QUESTION_A)


if __name__ == "__main__":
    unittest.main()
