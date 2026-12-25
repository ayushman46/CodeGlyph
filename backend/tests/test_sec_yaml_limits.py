"""Security regressions for YAML read from edits and repositories.

- Nested ``<<`` merge keys grow tenfold per level when values are built, so a
  file of about 500 bytes could hang the server or exhaust its memory.
- libyaml's composer recurses in C: deeply nested brackets overflowed the
  native stack and ended the process, which no ``except`` can catch.

Hostile documents run in a child process with a time and CPU limit.
"""

import json
import resource
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.quality import build_repo_style, check_syntax

BACKEND = Path(__file__).resolve().parents[1]


def merge_bomb(levels):
    lines = ["a0: &a0 {" + ", ".join(f"k{index}: 1" for index in range(10)) + "}"]
    for level in range(1, levels + 1):
        lines.append(f"a{level}: &a{level} {{<<: [{', '.join([f'*a{level - 1}'] * 10)}]}}")
    return "\n".join(lines) + "\n"


def _limits():
    resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
    if sys.platform.startswith("linux"):  # macOS does not enforce RLIMIT_AS
        resource.setrlimit(resource.RLIMIT_AS, (2 * 1024 ** 3, 2 * 1024 ** 3))


def run_child(code, text):
    """Run ``code`` (which reads ``text`` and prints JSON) in a limited child."""
    return subprocess.run(
        [sys.executable, "-c", "import json, sys\ntext = sys.stdin.read()\n" + code],
        input=text, capture_output=True, text=True, timeout=30, cwd=BACKEND, preexec_fn=_limits, check=False,
    )


class HostileYamlTests(unittest.TestCase):
    def child_json(self, code, text):
        result = run_child(code, text)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        return json.loads(result.stdout)

    def test_nested_merge_keys_are_checked_without_expanding_them(self):
        bomb = merge_bomb(9)
        self.assertLess(len(bomb), 1_000)
        result = self.child_json(
            "from agent.quality import check_syntax\nprint(json.dumps(check_syntax('a.yml', text)))", bomb)
        self.assertEqual((result["status"], result["checker"]), ("pass", "pyyaml"))

    def test_one_long_list_merged_many_times_is_checked_once(self):
        text = "a: &a [" + "{}," * 100_000 + "]\nb:\n" + "- {<<: *a}\n" * 50_000
        self.assertLess(len(text), 1_000_000)
        result = self.child_json(
            "from agent.quality import check_syntax\nprint(json.dumps(check_syntax('a.yml', text)))", text)
        self.assertEqual(result["status"], "pass")

    def test_nested_merge_keys_in_prettier_config_are_refused(self):
        for name in (".prettierrc", ".prettierrc.yaml", ".prettierrc.yml"):
            with self.subTest(name=name):
                style = self.child_json(
                    "from agent.quality import build_repo_style\n"
                    f"print(json.dumps(build_repo_style(prettier=({name!r}, text))))", merge_bomb(9))
                self.assertIsNone(style["prettier"])

    def test_deeply_nested_prettier_config_never_reaches_the_python_loader(self):
        # Its scanner rescans every open bracket: seconds of event loop time.
        with patch("yaml.load", side_effect=AssertionError("the Python loader ran")) as load:
            self.assertIsNone(build_repo_style(prettier=(".prettierrc", "[" * 8_000 + "]" * 8_000))["prettier"])
        load.assert_not_called()

    def test_deep_nesting_is_an_error_and_does_not_end_the_process(self):
        # In a worker thread, as check_syntax_many runs it.
        code = (
            "import asyncio\nfrom agent.quality import check_syntax_many\n"
            "items = [{'file_path': 'a.yml', 'after': text}]\n"
            "print(json.dumps(asyncio.run(check_syntax_many(items))['a.yml']))"
        )
        for name, text in (("flow", "[" * 100_000 + "]" * 100_000), ("block", "- " * 100_000 + "a\n")):
            with self.subTest(name=name):
                result = self.child_json(code, text)
                self.assertEqual(result["status"], "fail")
                self.assertIn("nested too deeply", result["errors"][0]["message"])


class OrdinaryYamlTests(unittest.TestCase):
    def errors(self, text):
        return check_syntax("a.yml", text)["errors"]

    def test_valid_documents_still_pass(self):
        for text in (
            "", "a: 1\n---\nb: [1, 2]\n", "[" * 200 + "]" * 200,
            "base: &base {a: 1}\none:\n  <<: *base\ntwo:\n  <<: [*base, {b: 2}]\n",
            "x: !!set {a, b}\n", "=: 1\n", "a: &a [*a]\n",
        ):
            with self.subTest(text=text[:40]):
                self.assertEqual(self.errors(text), [])

    def test_errors_and_positions_match_the_loader(self):
        import yaml

        for text in (
            "Name: !Ref Bucket\n", "a: !!python/none x\n", "a: 1\n---\nb: !x 2\n", "a: *missing\n", "a: [1, 2\n",
            "image: {{ value }}\n", "? [a, b]\n: 1\n", "a: =\n", "a: <<\n", "<<: text\n", "<<: [{a: 1}, text]\n",
        ):
            with self.subTest(text=text):
                with self.assertRaises(yaml.YAMLError) as raised:
                    list(yaml.load_all(text, Loader=yaml.SafeLoader))
                mark = raised.exception.problem_mark
                errors = self.errors(text)
                self.assertEqual(len(errors), 1)
                self.assertEqual((errors[0]["line"], errors[0]["column"]), (mark.line + 1, mark.column + 1))

    def test_prettier_yaml_is_still_read(self):
        text = "semi: false\ntabWidth: 4\noverrides:\n  - files: '*.md'\n    options: {tabWidth: 2}\n"
        for name in (".prettierrc", ".prettierrc.yaml", ".prettierrc.yml"):
            with self.subTest(name=name):
                self.assertEqual(build_repo_style(prettier=(name, text))["prettier"]["tabWidth"], 4)

    def test_an_oversized_prettier_config_is_ignored(self):
        self.assertIsNone(build_repo_style(prettier=(".prettierrc", "semi: false\n" + "# x\n" * 20_000))["prettier"])


if __name__ == "__main__":
    unittest.main()
