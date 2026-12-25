"""A stored proposal's question comes from the conversation that produced it.

The lookup used to take the user's newest earlier question in the repository,
so a question asked at the same moment in another conversation could become the
request a later revision was built on.
"""

import json
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_000_environment  # noqa: E402,F401  (isolate from real services first)

from agent.editor import recent_proposal_for  # noqa: E402
from test_team_access import OWNER, REPO, REPO_ID, TeamAccessCase, run  # noqa: E402

REPLY = "I prepared a change to the retry limit."
QUESTION_A = "Raise the retry limit to five"
QUESTION_B = "Private: rotate the billing webhook secret"


class StoredProposalScopeTests(TeamAccessCase):
    def setUp(self):
        super().setUp()
        self.start = datetime.now(UTC) - timedelta(seconds=30)
        payload = {"id": "p-a", "title": "Raise the retry limit", "files": [{"file_path": "source/retry.ts"}]}
        run(self.store.execute(
            "INSERT INTO edit_proposals (id, user_id, repo_id, repo_name, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ["p-a", OWNER, REPO_ID, REPO, json.dumps(payload), self.start.isoformat()],
        ))

    def message(self, message_id, role, content, offset, conversation_id, tool_calls=None):
        run(self.store.execute(
            "INSERT INTO chat_messages (id, repo_id, user_id, role, content, tool_calls, created_at, conversation_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [message_id, REPO_ID, OWNER, role, content, json.dumps(tool_calls or []),
             (self.start + timedelta(seconds=offset)).isoformat(), conversation_id],
        ))

    def question_found(self, conversation_id):
        self.message("q-b", "user", QUESTION_B, 2, "conv-b")
        self.message("a-a", "assistant", REPLY, 3, conversation_id,
                     [{"tool": "code_edit", "input": {"proposal_id": "p-a"}}])
        proposal = run(recent_proposal_for(self.store, REPO_ID, OWNER, [{"role": "assistant", "content": REPLY}]))
        self.assertEqual(proposal["id"], "p-a")
        return proposal["question"]

    def test_interleaved_question_of_another_conversation_is_not_used(self):
        self.message("q-a", "user", QUESTION_A, 1, "conv-a")
        self.assertEqual(self.question_found("conv-a"), QUESTION_A)

    def test_a_reply_without_its_own_question_has_none(self):
        self.assertEqual(self.question_found("conv-a"), "")

    def test_messages_from_before_conversations_still_pair_up(self):
        self.message("q-a", "user", QUESTION_A, 1, None)
        self.assertEqual(self.question_found(None), QUESTION_A)


if __name__ == "__main__":
    unittest.main()
