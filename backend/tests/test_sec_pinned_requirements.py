"""Every direct backend dependency must be pinned to one exact version.

Render and CI both run ``pip install -r backend/requirements.txt`` on every
build. An unpinned line there means production installs whatever is newest on
PyPI that day, untested, into the process that holds the service secrets.
"""

import os
import re
import unittest

_REQUIREMENTS = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "requirements.txt"
)
_EXACT_PIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*==[0-9][A-Za-z0-9._!+-]*$")


def _requirement_lines():
    with open(_REQUIREMENTS, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.split("#", 1)[0].strip()
            if line:
                yield line


class PinnedRequirementsTests(unittest.TestCase):
    def test_every_requirement_is_an_exact_pin(self):
        loose = [line for line in _requirement_lines() if not _EXACT_PIN.match(line)]
        self.assertEqual(loose, [], f"unpinned or loosely pinned requirements: {loose}")

    def test_security_sensitive_packages_are_listed(self):
        names = {line.split("==", 1)[0].lower() for line in _requirement_lines()}
        for package in (
            "fastapi", "uvicorn", "openai", "supabase", "libsql", "gitpython",
            "pydantic-settings", "razorpay", "httpx", "cryptography",
        ):
            self.assertIn(package, names)

    def test_no_package_is_listed_twice(self):
        names = [line.split("==", 1)[0].lower() for line in _requirement_lines()]
        self.assertEqual(len(names), len(set(names)))

    def test_installed_versions_match_the_pins(self):
        from importlib.metadata import PackageNotFoundError, version

        mismatched = []
        for line in _requirement_lines():
            name, pinned = line.split("==", 1)
            try:
                installed = version(name)
            except PackageNotFoundError:
                continue  # optional locally (tree-sitter grammars); pinned for deploys
            if installed != pinned:
                mismatched.append(f"{name}: pinned {pinned}, installed {installed}")
        self.assertEqual(mismatched, [])


if __name__ == "__main__":
    unittest.main()
