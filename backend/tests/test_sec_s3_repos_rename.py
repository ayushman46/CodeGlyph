"""Renaming checks the new name and writes it in one statement.

A name taken (or a repository deleted) between the duplicate check and the
UPDATE used to end as a 502 "storage" error or a false success.
Offline: a migrated temporary libSQL database and the real route function.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_000_environment  # noqa: E402,F401  (isolate from real services first)

from fastapi import HTTPException  # noqa: E402

import api.repos_router as repos  # noqa: E402
from database import TursoStore, apply_migrations  # noqa: E402

OWNER = SimpleNamespace(id="owner-ann")
NOW = "2026-10-01T00:00:00+00:00"


class RenameRaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = TursoStore(f"file:{Path(self._tmp.name) / 'rename.db'}", "local-test-token")
        await apply_migrations(self.store)
        await self.add("one")
        for item in (
            patch.object(repos, "get_turso_store", return_value=self.store),
            patch.object(repos, "assert_turso_schema", new=AsyncMock()),
        ):
            item.start()
            self.addCleanup(item.stop)

    async def asyncTearDown(self):
        await self.store.close()
        self._tmp.cleanup()

    async def add(self, name):
        await self.store.execute(
            "INSERT INTO repos (id, user_id, repo_name, github_url, status, chunk_count, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'ready', 1, ?, ?)",
            [f"id-{name}", OWNER.id, name, f"https://github.com/example/{name}.git", NOW, NOW],
        )

    async def rename(self, competing=None):
        """Rename "one" to "taken"; ``competing`` runs just before the UPDATE."""
        real_execute = self.store.execute

        async def execute(sql, *args, **kwargs):
            if competing and sql.startswith("UPDATE repos SET repo_name"):
                with patch.object(self.store, "execute", real_execute):
                    await competing()
            return await real_execute(sql, *args, **kwargs)

        with patch.object(self.store, "execute", execute):
            return await repos.rename_repo("one", repos.RenameRepositoryRequest(repo_name="taken"), OWNER)

    async def test_name_taken_after_the_check_is_a_conflict(self):
        with self.assertRaises(HTTPException) as caught:
            await self.rename(lambda: self.add("taken"))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("already have a repository named taken", caught.exception.detail)

    async def test_repository_deleted_after_the_check_is_not_reported_as_renamed(self):
        async def delete():
            await self.store.execute("DELETE FROM repos WHERE id = ?", ["id-one"])

        with self.assertRaises(HTTPException) as caught:
            await self.rename(delete)
        self.assertEqual(caught.exception.status_code, 404)

    async def test_plain_rename_still_works(self):
        self.assertEqual(await self.rename(), {"repo_name": "taken"})
        row = await self.store.fetch_one("SELECT repo_name FROM repos WHERE id = ?", ["id-one"])
        self.assertEqual(row["repo_name"], "taken")


if __name__ == "__main__":
    unittest.main()
