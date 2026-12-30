"""Degenerate model replies must end in a parse error, quickly."""

import subprocess
import sys
import unittest
from pathlib import Path

from agent.code_edit import ModelOutputParseError, parse_model_object

BACKEND = Path(__file__).resolve().parent.parent


class DegenerateModelReplyTests(unittest.TestCase):
    def test_whitespace_run_in_an_unclosed_block_is_linear(self):
        # A subprocess, because a runaway regex cannot be interrupted here.
        script = (
            "from agent.code_edit import ModelOutputParseError, parse_model_object\n"
            "try:\n"
            "    parse_model_object('<code_edit>' + ' ' * 20000 + 'x', 'code_edit', 'files')\n"
            "except ModelOutputParseError:\n"
            "    print('rejected')\n"
        )
        done = subprocess.run([sys.executable, "-c", script], cwd=BACKEND, capture_output=True, text=True, timeout=10)
        self.assertEqual(done.stdout.strip(), "rejected", done.stderr)

    def test_padded_block_still_parses(self):
        raw = '<code_edit>\n\n  {"files": [1]}  \n</code_edit>'
        self.assertEqual(parse_model_object(raw, "code_edit", "files"), {"files": [1]})

    def test_deep_nesting_is_a_parse_error(self):
        with self.assertRaises(ModelOutputParseError):
            parse_model_object('{"files": ' + "[" * 200_000, "code_edit", "files")

    def test_oversized_integer_is_a_parse_error(self):
        with self.assertRaises(ModelOutputParseError):
            parse_model_object('{"files": ' + "1" * 5_000 + "}", "code_edit", "files")


if __name__ == "__main__":
    unittest.main()
