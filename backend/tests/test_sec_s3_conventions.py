"""A repository's own tox.ini or PR template must not stall the event loop.

``detect_conventions`` reads up to 64 KB of each file and matches it on the
event loop, after the fetch budget, so the patterns must not scan a long run
again from every position in it.
"""

import time
import unittest

from agent import conventions

SIZE = conventions.FILE_LIMIT_BYTES
TIME_LIMIT_SECONDS = 2.0


class HostileConventionFileTests(unittest.TestCase):
    def timed(self, function, *args):
        started = time.perf_counter()
        result = function(*args)
        self.assertLess(time.perf_counter() - started, TIME_LIMIT_SECONDS)
        return result

    def test_blank_lines_in_an_ini_file_return_promptly(self):
        self.assertEqual(self.timed(conventions._ini_value, "\n" * SIZE, "testenv", "commands"), "")

    def test_unclosed_ini_sections_return_promptly(self):
        self.assertEqual(self.timed(conventions._ini_value, "[\n" * (SIZE // 2), "testenv", "commands"), "")

    def test_long_dotted_or_nested_path_returns_promptly(self):
        for piece in ("a.", "a/"):
            with self.subTest(piece=piece):
                line = "add " + piece * ((SIZE - 4) // 2)
                self.assertIsNone(self.timed(conventions.changelog_requirement, line))

    def test_ini_sections_are_still_read(self):
        for newline in ("\n", "\r\n"):
            text = newline.join(["[tox]", "envlist = py", "", "  [testenv]  ", "", "commands =", "    pytest -q", "[other]", "x = 1"])
            self.assertEqual(conventions._ini_value(text, "testenv", "commands"), "pytest -q")

    def test_changelog_files_are_still_found(self):
        for path in ("CHANGES.rst", "docs/source/changelog.md", "docs/NEWS", "packages/a.b/release-notes.txt"):
            self.assertEqual(conventions.changelog_requirement(f"Add an entry to {path} please"), path)


if __name__ == "__main__":
    unittest.main()
