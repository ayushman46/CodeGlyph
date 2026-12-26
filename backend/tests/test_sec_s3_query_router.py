"""A stopped answer never stores retracted text; skipped dotfiles are named."""

import json
import unittest

from api.query_router import StreamProgress, find_skipped_files


class InterruptedProgressTest(unittest.TestCase):
    def test_reset_discards_the_retracted_text(self):
        progress = StreamProgress()
        progress.see("citations", {"citations": [{"file_path": "a.py"}]})
        progress.see("token", {"text": "private model reasoning"})
        progress.see("reset", {})
        progress.see("token", {"text": "The answer"})
        self.assertEqual("".join(progress.parts), "The answer")
        self.assertEqual(progress.citations, [{"file_path": "a.py"}])
        self.assertFalse(progress.finished)


class _CoverageStore:
    def __init__(self, paths):
        self.paths = paths

    async def fetch_one(self, sql, args=None):
        if "repo_coverage" in sql:
            return {"excluded_paths": json.dumps([{"path": path, "reason": "excluded"} for path in self.paths])}
        return None


class SkippedDotfileTest(unittest.IsolatedAsyncioTestCase):
    async def test_leading_dot_of_a_name_is_kept(self):
        store = _CoverageStore([".github/workflows/ci.yml", ".eslintrc.js", "src/a.py"])
        for requested, expected in (
            (".github/workflows/ci.yml", ".github/workflows/ci.yml"),
            ("./.eslintrc.js", ".eslintrc.js"),
            ("./src/a.py", "src/a.py"),
            ("/src/a.py", "src/a.py"),
            ("../src/a.py", "src/a.py"),
        ):
            with self.subTest(requested=requested):
                skipped = await find_skipped_files(store, "repo", [requested])
                self.assertEqual([item["path"] for item in skipped], [expected])


if __name__ == "__main__":
    unittest.main()
