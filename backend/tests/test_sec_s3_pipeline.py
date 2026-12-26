"""A degraded or partial index is repaired, or cleaned up, by the next refresh."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config import settings
from database import TursoStore, apply_migrations
from ingest import pipeline
from ingest.cloner import RepositorySnapshot
from ingest.embedder import EmbeddingUnavailableError

URL = "https://github.com/octocat/Hello-World.git"


def fake_embed(chunks, **_kwargs):
    for chunk in chunks:
        chunk["embedding"] = [0.01] * settings.embedding_dimension
    return chunks


class RefreshRepairTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = TursoStore(f"file:{Path(self._tmp.name) / 'test.db'}", "local-test-token")
        await apply_migrations(self.store)
        await self.store.execute(
            "INSERT INTO repos (id, user_id, repo_name, github_url, status, chunk_count, created_at, updated_at) "
            "VALUES ('r', 'u', 'hello', ?, 'queued', 0, 'now', 'now')", [URL],
        )
        self.runs = 0

    async def ingest(self, files, embed=fake_embed):
        self.runs += 1
        source = Path(self._tmp.name) / f"source-{self.runs}"
        source.mkdir()
        for path, text in files.items():
            (source / path).write_text(text, encoding="utf-8")
        snapshot = RepositorySnapshot(path=str(source), commit_sha="abc1234", source="archive")
        with patch.object(pipeline, "acquire_repository_source", return_value=snapshot), \
                patch.object(pipeline, "cleanup_repo"), \
                patch.object(pipeline, "embed_chunks", side_effect=embed), \
                patch.object(pipeline, "spawn_background", side_effect=lambda coroutine: coroutine.close()):
            self.assertTrue(await pipeline.run_ingestion_for_repo(self.store, URL, "u", "r"))

    async def count(self, where):
        row = await self.store.fetch_one(f"SELECT COUNT(*) AS count FROM chunks WHERE repo_id = 'r' AND {where}")
        return row["count"]

    async def test_reindex_after_an_outage_adds_the_missing_vectors(self):
        files = {"a.py": "def a():\n    return 1\n"}
        await self.ingest(files, embed=EmbeddingUnavailableError("down", status_code=503))
        self.assertEqual(await self.count("embedding IS NULL"), 1)
        await self.ingest(files)
        self.assertEqual(await self.count("embedding IS NULL"), 0)
        self.assertEqual(await self.count("embedding IS NOT NULL"), 1)

    async def test_a_partially_indexed_file_is_removed_once_deleted_upstream(self):
        async def streamed(paths, _root):
            for path in paths:
                name = Path(path).name
                for line in range(1, 4 if name == "big.py" else 2):
                    yield path, [{"file_path": name, "start_line": line, "end_line": line,
                                  "language": "python", "symbols": [], "content": f"{name} {line}"}]

        with patch.object(pipeline, "iter_chunked_files", streamed), \
                patch.object(settings, "max_repository_chunks", 2):
            await self.ingest({"big.py": "x = 1\ny = 2\nz = 3\n"})
            self.assertEqual(await self.count("file_path = 'big.py'"), 2)
            await self.ingest({"small.py": "s = 1\n"})
        self.assertEqual(await self.count("file_path = 'big.py'"), 0)
        self.assertEqual(await self.count("file_path = 'small.py'"), 1)


if __name__ == "__main__":
    unittest.main()
