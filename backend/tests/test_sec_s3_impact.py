"""Indexed text is untrusted: scanning it for tests must stay fast."""

import subprocess
import sys
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest.mock import patch

from api import explore_router as explore
from api.impact import find_symbol_tests

BACKEND = Path(__file__).resolve().parent.parent


class TestCallPatternTests(unittest.TestCase):
    def test_chained_each_calls_do_not_backtrack_exponentially(self):
        # A child process, so a regression fails instead of hanging the suite.
        code = (
            "import re, sys\n"
            "pattern = re.compile(sys.argv[1])\n"
            "assert pattern.match('it' + '.each()' * 2000) is None\n"
        )
        from api.impact import _JS_TEST_CALL
        try:
            done = subprocess.run(
                [sys.executable, "-c", code, _JS_TEST_CALL.pattern], cwd=BACKEND, timeout=10, capture_output=True,
            )
        except subprocess.TimeoutExpired:
            self.fail("matching a line of chained .each() calls did not finish")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_each_and_modifier_forms_are_still_recognised(self):
        for call in (
            "it", "it.only", "test.each([1, 2])", "test.concurrent.each([f(1)]).only", "it.each([1]).each([2])",
            "test.skip.failing", "it.each([1]).skip.each ([2])",
        ):
            with self.subTest(call=call):
                found = find_symbol_tests(f"{call}('adds numbers', () => {{\n  add(1)\n}})\n", "a.test.js", "add")
                self.assertEqual([(item["name"], item["kind"]) for item in found], [("adds numbers", "reference")])


class RawFileCacheTests(unittest.TestCase):
    def test_cache_limit_counts_memory_not_characters(self):
        with (
            patch.object(explore, "_RAW_FILE_CACHE", OrderedDict()),
            patch.object(explore, "_raw_file_cache_bytes", 0),
            patch.object(explore, "_RAW_FILE_CACHE_MAX_BYTES", 400_000),
        ):
            for index in range(20):
                # An emoji makes Python store every character in four bytes.
                explore._cache_raw_file(("o", "n", "a" * 40, f"f{index}"), "\U0001f600" + "y" * 19_999 + str(index))
            held = sum(sys.getsizeof(text) for text in explore._RAW_FILE_CACHE.values())
            self.assertTrue(explore._RAW_FILE_CACHE)
            self.assertLessEqual(held, 401_000)
            explore._cache_raw_file(("o", "n", "a" * 40, "ascii"), "y" * 100_000)
            self.assertEqual(
                explore._raw_file_cache_bytes, sum(map(explore._raw_file_bytes, explore._RAW_FILE_CACHE.values())),
            )


if __name__ == "__main__":
    unittest.main()
