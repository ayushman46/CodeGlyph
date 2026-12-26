"""Hostile root files must not stall or drop the "Start here" card."""

import time
import unittest

from api.start_here import package_json_facts, pyproject_facts, readme_facts


class StartHereHostileFilesTests(unittest.TestCase):
    def assert_prompt(self, parse, text):
        started = time.perf_counter()
        result = parse(text)
        self.assertLess(time.perf_counter() - started, 0.5)
        return result

    def test_space_padded_heading_returns_promptly(self):
        facts = self.assert_prompt(readme_facts, "# a" + " " * 1500 + "x")
        self.assertEqual(facts["headings"][0]["line"], 1)

    def test_space_padded_toml_section_returns_promptly(self):
        self.assert_prompt(pyproject_facts, "[" + " " * 1500 + "x")

    def test_headings_and_sections_still_parse(self):
        text = "# Title\n## Setup ##\n### C# ##  \n#NoSpace\n####### Seven\n# a ## ##\n# ##"
        self.assertEqual(
            [(item["level"], item["title"], item["line"]) for item in readme_facts(text)["headings"]],
            [(1, "Title", 1), (2, "Setup", 2), (3, "C#", 3), (1, "a ##", 6), (1, "#", 7)],
        )
        sections = pyproject_facts("[ project ]  # c\nname = 'a'\n[[tool.x]]\n")["sections"]
        self.assertEqual(sections, {"project": 1, "tool.x": 3})

    def test_deeply_nested_manifests_do_not_raise(self):
        depth = 200_000
        self.assertEqual(package_json_facts('{"x": ' + "[" * depth + "]" * depth + "}"), {})
        facts = pyproject_facts("[project]\nx = " + "[" * 5000 + "]" * 5000)
        self.assertEqual(facts["sections"]["project"], 1)


if __name__ == "__main__":
    unittest.main()
