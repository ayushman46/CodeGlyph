"""Search, symbols, overview, impact and the account meter are rate limited (r2-abuse-cost-4)."""

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_000_environment  # noqa: E402,F401  (isolate from real services first)

import config  # noqa: E402
from quota import get_account_usage  # noqa: E402
from test_team_access import OWNER, REPO, REPO_ID, VIEWER, TeamAccessCase, run  # noqa: E402

NOW = "2026-10-01T00:00:00+00:00"
READS = (
    f"/repos/{REPO}/search?q=retry", f"/repos/{REPO}/symbols?q=retry", f"/repos/{REPO}/overview",
    f"/repos/{REPO}/impact?file_path=source/retry.ts", f"/repos/{REPO}/impact/suggestions",
)


class ReadRateLimitTests(TeamAccessCase):
    def setUp(self):
        super().setUp()
        for limiter in (config.read_request_limiter, config.account_usage_request_limiter):
            for item in (
                patch.object(limiter, "requests_per_minute", len(READS)), patch.object(limiter, "max_concurrent", 2),
                patch.dict(limiter._requests, clear=True), patch.dict(limiter._active, clear=True),
            ):
                item.start()
                self.addCleanup(item.stop)
        item = patch("api.billing_router.assert_turso_schema", new=AsyncMock())
        item.start()
        self.addCleanup(item.stop)

    def test_reads_share_one_allowance_and_say_when_to_retry(self):
        for path in READS:
            self.assertEqual(self.call(OWNER, "GET", path).status_code, 200, path)
        self.assertEqual(config.read_request_limiter._active, {})
        for path in READS:
            refused = self.call(OWNER, "GET", path)
            self.assertEqual(refused.status_code, 429, path)
            seconds = int(refused.headers["retry-after"])
            self.assertTrue(1 <= seconds <= 60)
            self.assertIn(f"Try again in {seconds} second", refused.json()["detail"])
        # Another account, the account meter and the rest of the workspace are unaffected.
        self.assertNotEqual(self.call(VIEWER, "GET", READS[0]).status_code, 429)
        self.assertEqual(self.call(OWNER, "GET", "/account/usage").status_code, 200)
        self.assertEqual(self.call(OWNER, "GET", "/repos").status_code, 200)

    def test_the_account_meter_has_its_own_allowance(self):
        for _ in READS:
            self.assertEqual(self.call(OWNER, "GET", "/account/usage").status_code, 200)
        self.assertEqual(self.call(OWNER, "GET", "/account/usage").status_code, 429)
        self.assertEqual(self.call(OWNER, "GET", READS[0]).status_code, 200)

    def test_too_many_at_once_is_refused_and_a_failed_request_returns_its_slot(self):
        config.read_request_limiter._active[OWNER] = 2
        refused = self.call(OWNER, "GET", READS[0])
        self.assertEqual((refused.status_code, refused.headers["retry-after"]), (429, "2"))
        config.read_request_limiter._active.clear()
        self.assertEqual(self.call(OWNER, "GET", "/repos/nope/search?q=x").status_code, 404)
        self.assertEqual(config.read_request_limiter._active, {})


class AccountUsageQueryTests(TeamAccessCase):
    def legacy_statement(self):
        seen = []

        class Recorder:
            async def fetch_one(_self, sql, args=None):
                seen.append((sql, args))
                return await self.store.fetch_one(sql, args)

        self.usage = run(get_account_usage(Recorder(), OWNER))
        return next(item for item in seen if "legacy_repositories" in item[0])

    def test_repositories_are_chosen_before_any_section_is_read(self):
        sql, args = self.legacy_statement()
        plan = [row["detail"] for row in run(self.store.fetch_all(f"EXPLAIN QUERY PLAN {sql}", args))]
        sections = next(index for index, detail in enumerate(plan) if detail.startswith(("SEARCH c ", "SCAN c")))
        self.assertTrue(plan[sections].startswith("SEARCH c "), plan)
        # The manifest check belongs to the repository list, not to each section.
        self.assertTrue(any("LIST SUBQUERY" in detail for detail in plan), plan)
        self.assertNotIn("rf.repo_id = c.repo_id", sql)

    def test_legacy_repositories_are_still_measured_once(self):
        self.legacy_statement()
        self.assertEqual((self.usage["used_bytes"], self.usage["legacy_repositories"]), (4096, 0))
        run(self.store.execute("DELETE FROM repo_files WHERE repo_id = ?", [REPO_ID]))
        expected = run(self.store.fetch_one(
            "SELECT SUM(length(CAST(content AS BLOB))) AS n FROM chunks WHERE repo_id = ?", [REPO_ID]))["n"]
        self.legacy_statement()
        self.assertGreater(expected, 0)
        self.assertEqual((self.usage["used_bytes"], self.usage["legacy_repositories"]), (expected, 1))


if __name__ == "__main__":
    unittest.main()
