"""A refused Continue request is not charged against the daily allowance."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_000_environment  # noqa: E402,F401  (isolate from real services first)

import test_answers_and_editing as answers  # noqa: E402
import test_sec_usage_budget as budget  # noqa: E402

run = answers.run
PATHS = ("/api/query", "/api/query/stream")


class ContinueChargeTests(budget.UsageCase):
    def setUp(self):
        super().setUp()
        self.model_calls = 0

        async def continuation(*_args, **_kwargs):
            self.model_calls += 1
            yield " The rest."

        self.start(patch("api.query_router.stream_answer_continuation", continuation))
        self.assertEqual(self.ask().status_code, 200)
        self.answer = run(self.store.fetch_one("SELECT id FROM chat_messages WHERE role = 'assistant'"))["id"]
        self.charged = self.used()

    def store_answer(self, mode, citations):
        run(self.store.execute("UPDATE chat_messages SET mode = ?, citations = ? WHERE id = ?",
                               [mode, json.dumps(citations), self.answer]))

    def refused(self, status, **body):
        for path in PATHS:
            with self.subTest(path=path):
                response = self.ask(path, **{"continue_from": self.answer, **body})
                if path.endswith("/stream"):  # reported as an error event
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertIn("event: error", response.text)
                    self.assertIn(f'"status":{status}', response.text)
                else:
                    self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(self.used(), self.charged)
        self.assertEqual(self.model_calls, 0)
        self.assertEqual(self.limiter._active, {})

    def test_an_unknown_answer_is_not_charged(self):
        self.refused(404, continue_from="0" * 32)

    def test_a_complete_answer_is_not_charged(self):
        self.refused(409)

    def test_an_answer_without_evidence_is_not_charged(self):
        self.store_answer("truncated", [])
        self.refused(409)

    def test_an_edit_request_is_not_charged(self):
        self.refused(422, workflow="editing")

    def test_a_valid_continue_is_charged_once_and_limited_before_model_work(self):
        for number, path in enumerate(PATHS, 1):
            self.store_answer("truncated", [answers.AUTH_CHUNK])
            response = self.ask(path, continue_from=self.answer)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual((self.used(), self.model_calls), (self.charged + number, number))
        self.store_answer("truncated", [answers.AUTH_CHUNK])
        self.limits(free_daily_questions=self.used())
        for path in PATHS:
            self.assertEqual(self.ask(path, continue_from=self.answer).status_code, 429)
        self.assertEqual(self.model_calls, len(PATHS))


if __name__ == "__main__":
    unittest.main()
