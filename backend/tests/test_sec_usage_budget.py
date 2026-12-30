"""Daily per-account allowance for questions, edits and indexing runs (r2-abuse-cost-1).

The per-minute limiter lives in memory and resets on restart, so one free
account could use the shared model key at the burst rate all day. The daily
count is kept in Turso. Offline: a migrated temporary libSQL database.
"""

import asyncio
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_000_environment  # noqa: E402,F401  (isolate from real services first)

import test_answers_and_editing as answers  # noqa: E402
from fastapi import HTTPException  # noqa: E402

import api.ingest_router as ingest_router  # noqa: E402
import api.repos_router as repos_router  # noqa: E402
import database  # noqa: E402
import quota  # noqa: E402
from config import UserRequestLimiter, settings  # noqa: E402

run = answers.run
USER = answers.USER
NOON = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)


class UsageCase(answers.EndpointTestCase):
    def setUp(self):
        super().setUp()
        self.set_now(NOON)
        quota._counters_pruned_on = ""
        self.agent = AsyncMock(return_value=("Answer.", []))
        self.start(patch("api.query_router.retrieve_context", AsyncMock(return_value=[answers.AUTH_CHUNK])))
        self.start(patch("api.query_router.run_agent_loop", self.agent))
        self.start(patch("api.query_router.run_code_edit", AsyncMock(return_value=("No change", [], None))))

    def start(self, item):
        item.start()
        self.addCleanup(item.stop)

    def set_now(self, value):
        self.start(patch("quota._utc_now", return_value=value))

    def limits(self, **values):
        for name, value in values.items():
            self.start(patch.object(settings, name, value))

    def ask(self, path="/api/query", **body):
        return self.client.post(path, json={"repo_name": answers.REPO_NAME, "question": answers.QUESTION, **body})

    def used(self, kind="question", user_id=USER):
        row = run(self.store.fetch_one(
            "SELECT SUM(count) AS n FROM usage_counters WHERE user_id = ? AND kind = ?", [user_id, kind]))
        return int(row["n"] or 0)


class QuestionAllowanceTests(UsageCase):
    def test_over_the_daily_limit_is_refused_with_the_reset_time_before_any_model_work(self):
        self.limits(free_daily_questions=2)
        self.assertEqual([self.ask().status_code for _ in range(2)], [200, 200])
        calls = self.agent.await_count
        for path in ("/api/query", "/api/query/stream"):
            refused = self.ask(path)
            self.assertEqual(refused.status_code, 429, path)
            self.assertEqual(refused.headers["retry-after"], str(12 * 3600))
            self.assertIn("limit of 2 questions", refused.json()["detail"])
            self.assertIn("resets at 00:00 UTC, in about 12 hours", refused.json()["detail"])
        self.assertEqual(self.agent.await_count, calls)
        self.assertEqual(self.used(), 2)
        self.assertEqual(self.limiter._active, {})  # the burst slot is handed back
        # The next UTC day starts a new allowance.
        self.set_now(NOON + timedelta(hours=12))
        self.assertEqual(self.ask().status_code, 200)

    def test_the_streaming_endpoint_counts_too(self):
        response = self.stream()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.used(), 1)

    def test_an_edit_counts_as_several_questions_and_never_passes_the_limit(self):
        self.limits(free_daily_questions=10, edit_question_cost=5)
        edit = {"workflow": "editing", "question": "Change check to return False"}
        self.assertEqual(self.ask(**edit).status_code, 200)
        self.assertEqual(self.used(), 5)
        self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(self.ask(**edit).status_code, 429)  # 6 + 5 > 10
        self.assertEqual(self.used(), 6)
        self.assertEqual(self.ask().status_code, 200)

    def test_the_first_request_of_a_day_is_checked_as_well(self):
        self.limits(free_daily_questions=3)
        with self.assertRaises(HTTPException) as caught:
            run(quota.reserve_daily_usage(self.store, USER, "question", 5))
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(self.used(), 0)

    def test_requests_refused_for_another_reason_are_not_charged(self):
        self.assertEqual(self.ask(repo_name="nope").status_code, 404)
        self.assertEqual(self.ask(question="   ").status_code, 422)
        self.assertEqual(self.ask(conversation_id="0" * 32).status_code, 404)
        self.assertEqual(self.used(), 0)

    def test_concurrent_requests_cannot_pass_together(self):
        self.limits(free_daily_questions=4)

        async def many():
            return await asyncio.gather(
                *(quota.reserve_daily_usage(self.store, USER, "question") for _ in range(10)), return_exceptions=True)

        self.assertEqual(sum(result is None for result in run(many())), 4)
        self.assertEqual(self.used(), 4)

    def test_team_accounts_get_the_team_limit_until_it_expires(self):
        self.limits(free_daily_questions=1, team_daily_questions=3)
        for user_id, paid_at in (("team", datetime.now(UTC)), ("expired", datetime.now(UTC) - timedelta(days=31))):
            run(self.store.execute(
                "INSERT INTO account_entitlements (user_id, plan, quota_bytes, status, updated_at) "
                "VALUES (?, 'team', 1, 'active', ?)", [user_id, paid_at.isoformat()]))

        def allowed(user_id):
            count = 0
            try:
                while count < 5:
                    run(quota.reserve_daily_usage(self.store, user_id, "question"))
                    count += 1
            except HTTPException:
                pass
            return count

        self.assertEqual((allowed("team"), allowed("expired"), allowed("someone-else")), (3, 1, 1))

    def test_zero_means_no_limit(self):
        self.limits(free_daily_questions=0)
        self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(self.used(), 0)

    def test_without_the_table_requests_are_allowed(self):
        run(self.store.execute("DROP TABLE usage_counters"))
        with self.assertLogs("quota", "WARNING"):
            self.assertEqual(self.ask().status_code, 200)
        self.assertNotIn("usage_counters", database.REQUIRED_TABLES)

    def test_counters_of_long_past_days_are_removed(self):
        for day in ("2026-01-01", "2026-10-01"):
            run(self.store.execute("INSERT INTO usage_counters VALUES (?, ?, 'question', 9)", [USER, day]))
        run(quota.reserve_daily_usage(self.store, USER, "question"))
        days = [row["day"] for row in run(self.store.fetch_all("SELECT day FROM usage_counters ORDER BY day"))]
        self.assertEqual(days, ["2026-10-01", "2026-10-02"])


class IndexAllowanceTests(UsageCase):
    def setUp(self):
        super().setUp()
        self.limits(free_daily_index_runs=2)
        for module in (ingest_router, repos_router):
            self.start(patch.object(module, "get_turso_store", return_value=self.store))
            self.start(patch.object(module, "assert_turso_schema", new=AsyncMock()))
            self.start(patch.object(module, "ingest_request_limiter", UserRequestLimiter(100)))
        self.start(patch.object(ingest_router, "public_repository_exists", AsyncMock(return_value=True)))

    def finish_jobs(self):
        run(self.store.execute("UPDATE ingestion_jobs SET status = 'completed'"))
        run(self.store.execute("UPDATE repos SET status = 'ready'"))

    def test_adding_and_reindexing_share_one_daily_allowance(self):
        first = self.client.post("/api/ingest", json={"github_url": "https://github.com/acme/one"})
        self.assertEqual(first.status_code, 200, first.text)
        # Refused for a running job: not charged.
        self.assertEqual(
            self.client.post("/api/ingest", json={"github_url": "https://github.com/acme/two"}).status_code, 409)
        self.assertEqual(self.used("index"), 1)
        self.finish_jobs()
        self.assertEqual(self.client.post(f"/api/repos/{answers.REPO_NAME}/reindex").status_code, 200)
        self.finish_jobs()
        for refused in (
            self.client.post("/api/ingest", json={"github_url": "https://github.com/acme/two"}),
            self.client.post(f"/api/repos/{answers.REPO_NAME}/reindex"),
        ):
            self.assertEqual(refused.status_code, 429, refused.text)
            self.assertIn("limit of 2 indexing runs", refused.json()["detail"])
            self.assertEqual(refused.headers["retry-after"], str(12 * 3600))
        # Nothing was stored for the refused repository, and questions still work.
        self.assertIsNone(run(self.store.fetch_one("SELECT id FROM repos WHERE github_url LIKE '%acme/two%'")))
        self.assertEqual(self.used("index"), 2)
        self.assertEqual(self.ask().status_code, 200)

    def test_deleting_repositories_does_not_give_the_allowance_back(self):
        run(quota.reserve_daily_usage(self.store, USER, "index", 2))
        run(self.store.execute("DELETE FROM repos WHERE user_id = ?", [USER]))
        with self.assertRaises(HTTPException):
            run(quota.reserve_daily_usage(self.store, USER, "index"))


class MessageTests(unittest.TestCase):
    def test_the_wait_is_worded_for_its_length(self):
        for hours, minutes, expected in ((0, 0, "about 24 hours"), (23, 14, "about 46 minutes"), (23, 59, "about a minute")):
            now = NOON.replace(hour=hours, minute=minutes, second=0)
            detail = quota._daily_limit_error("question", 1_000, now).detail
            self.assertIn(expected, detail)
            self.assertIn("1,000 questions", detail)

    def test_the_http_store_reports_a_refused_upsert_as_no_affected_rows(self):
        result = database._result_to_query("INSERT INTO x VALUES (1)", {"cols": [], "rows": [], "affected_row_count": 0})
        self.assertEqual(result.rows_affected, 0)


if __name__ == "__main__":
    unittest.main()
