"""A cancelled request must not free the embedded connection mid-statement."""

import asyncio
import tempfile
import threading
import unittest
from pathlib import Path

from database import Statement, TursoStore


class EmbeddedStoreCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def _cancel_while_running(self, method: str, start) -> None:
        with tempfile.TemporaryDirectory() as folder:
            store = TursoStore(f"file:{Path(folder) / 'test.db'}", "")
            await store.execute("CREATE TABLE items (id INTEGER)")
            started, release = threading.Event(), threading.Event()
            original = getattr(store, method)

            def slow(*args):
                started.set()
                release.wait(5)
                return original(*args)

            setattr(store, method, slow)
            task = asyncio.create_task(start(store))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0.02)
                    self.assertTrue(store._lock.locked(), "the connection was freed while still in use")
            finally:
                release.set()
                result = (await asyncio.gather(task, return_exceptions=True))[0]
            self.assertIsInstance(result, asyncio.CancelledError)
            setattr(store, method, original)
            row = await store.fetch_one("SELECT COUNT(*) AS total FROM items")
            self.assertEqual(row["total"], 1)
            await store.close()

    async def test_cancelled_statement_keeps_the_connection_until_it_ends(self):
        await self._cancel_while_running(
            "_execute_sync", lambda store: store.execute("INSERT INTO items VALUES (?)", [1])
        )

    async def test_cancelled_batch_keeps_the_connection_until_it_ends(self):
        await self._cancel_while_running(
            "_batch_sync", lambda store: store.batch([Statement("INSERT INTO items VALUES (?)", [1])])
        )


if __name__ == "__main__":
    unittest.main()
