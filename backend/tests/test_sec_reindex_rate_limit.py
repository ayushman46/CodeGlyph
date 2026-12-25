"""Re-index shares the ingest limiter (sec-ingest-4).

POST /repos/{name}/reindex queues the same download-and-index job as
POST /ingest, so it must be bound by the same per-user limiter:

* over the per-minute allowance a re-index is refused with 429 and queues
  nothing;
* concurrent re-index requests from one account cannot all pass the
  active-job count before any job row exists (check-then-insert race);
* refused requests (already indexing, no access) do not use up allowance,
  and the concurrency slot is always handed back.

Offline: a migrated temporary libSQL database and the real route function.
"""

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

# Works both as tests.<module> from backend/ and under discovery in tests/.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_000_environment  # noqa: E402,F401  (isolate from real services first)

from fastapi import HTTPException  # noqa: E402

import api.repos_router as repos  # noqa: E402
from config import UserRequestLimiter, ingest_request_limiter  # noqa: E402
from database import TursoStore, apply_migrations  # noqa: E402
from ingest.pipeline import queue_existing_repo  # noqa: E402

OWNER = "owner-ann"
STRANGER = "stranger-di"
NOW = "2026-10-01T00:00:00+00:00"


def user(user_id=OWNER):
    return SimpleNamespace(id=user_id)


class ReindexRateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = TursoStore(f"file:{Path(self._tmp.name) / 'reindex.db'}", "local-test-token")
        await apply_migrations(self.store)
        for index in range(5):
            await self.store.execute(
                "INSERT INTO repos (id, user_id, repo_name, github_url, status, chunk_count, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'ready', 1, ?, ?)",
                [f"repo-{index}", OWNER, f"repo-{index}", f"https://github.com/example/repo-{index}.git", NOW, NOW],
            )
        for item in (
            patch.object(repos, "get_turso_store", return_value=self.store),
            patch.object(repos, "assert_turso_schema", new=AsyncMock()),
        ):
            item.start()
            self.addCleanup(item.stop)

    async def asyncTearDown(self):
        await self.store.close()
        self._tmp.cleanup()

    def limit(self, requests_per_minute, max_concurrent=1):
        limiter = UserRequestLimiter(requests_per_minute, max_concurrent)
        item = patch.object(repos, "ingest_request_limiter", limiter)
        item.start()
        self.addCleanup(item.stop)
        return limiter

    async def jobs(self):
        rows = await self.store.fetch_all(
            "SELECT repo_id FROM ingestion_jobs WHERE status IN ('queued', 'processing') ORDER BY repo_id", []
        )
        return [row["repo_id"] for row in rows]

    async def status_of(self, call):
        try:
            await call
        except HTTPException as error:
            return error.status_code
        return 200

    def test_reindex_uses_the_same_limiter_object_as_ingest(self):
        import api.ingest_router as ingest_router

        self.assertIs(repos.ingest_request_limiter, ingest_request_limiter)
        self.assertIs(ingest_router.ingest_request_limiter, ingest_request_limiter)

    async def test_normal_reindex_is_queued_and_releases_its_slot(self):
        limiter = self.limit(6)
        result = await repos.reindex_repository("repo-0", user())
        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["repo_name"], "repo-0")
        self.assertEqual(await self.jobs(), ["repo-0"])
        self.assertEqual(limiter._active, {})
        self.assertEqual(len(limiter._requests[OWNER]), 1)

    async def test_reindex_over_the_per_minute_allowance_is_refused_with_429(self):
        self.limit(1)
        await repos.reindex_repository("repo-0", user())
        await repos.cancel_indexing("repo-0", user())
        self.assertEqual(await self.jobs(), [])
        with self.assertRaises(HTTPException) as caught:
            await repos.reindex_repository("repo-1", user())
        self.assertEqual(caught.exception.status_code, 429)
        self.assertIn("Wait a minute", caught.exception.detail)
        self.assertEqual(await self.jobs(), [])
        row = await self.store.fetch_one("SELECT status FROM repos WHERE id = 'repo-1'", [])
        self.assertEqual(row["status"], "ready")

    async def test_concurrent_reindexes_cannot_all_pass_the_active_job_check(self):
        self.limit(100)
        real_check = repos.enforce_ingestion_capacity

        async def slow_check(*args, **kwargs):
            # Widen the gap between the count and the insert so that, without
            # the limiter, every request would pass the count first.
            await real_check(*args, **kwargs)
            await asyncio.sleep(0.05)

        with patch.object(repos, "enforce_ingestion_capacity", new=slow_check):
            statuses = await asyncio.gather(*(
                self.status_of(repos.reindex_repository(f"repo-{index}", user())) for index in range(5)
            ))
        self.assertEqual(statuses.count(200), 1, statuses)
        self.assertEqual(statuses.count(429), 4, statuses)
        self.assertEqual(len(await self.jobs()), 1)

    async def test_refused_requests_do_not_use_up_allowance(self):
        limiter = self.limit(1)
        self.assertEqual(await self.status_of(repos.reindex_repository("repo-0", user(STRANGER))), 404)
        # repo-1 already has a queued job (put there without the route).
        await queue_existing_repo(
            self.store, {"id": "repo-1", "repo_name": "repo-1", "github_url": "https://github.com/example/repo-1.git"}, OWNER,
        )
        self.assertEqual(await self.status_of(repos.reindex_repository("repo-1", user())), 409)
        self.assertEqual(limiter._requests, {})
        await repos.cancel_indexing("repo-1", user())
        self.assertEqual(await self.jobs(), [])
        self.assertEqual(await self.status_of(repos.reindex_repository("repo-0", user())), 200)

    async def test_slot_is_released_when_the_capacity_check_refuses(self):
        limiter = self.limit(6)
        await repos.reindex_repository("repo-0", user())
        self.assertEqual(await self.status_of(repos.reindex_repository("repo-1", user())), 409)
        self.assertEqual(limiter._active, {})
        self.assertEqual(await self.jobs(), ["repo-0"])


if __name__ == "__main__":
    unittest.main()
