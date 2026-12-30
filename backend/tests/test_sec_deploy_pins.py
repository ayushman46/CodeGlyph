"""What production runs must be what CI tested.

Render must wait for CI before it deploys (startup applies migrations), run a
Python release whose tarfile header parser is not quadratic, and install fixed
versions of indirect dependencies as well as direct ones. The files are read
as text, like the other deployment guards.
"""

import re
import unittest
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO_ROOT = Path(__file__).resolve().parents[2]
RENDER = REPO_ROOT / "render.yaml"
RENDER_ENV = REPO_ROOT / "render.env.example"
REQUIREMENTS = REPO_ROOT / "backend" / "requirements.txt"


def _direct_requirements():
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            yield Requirement(line)


class RenderBlueprintTests(unittest.TestCase):
    def test_deploys_wait_for_ci(self):
        text = RENDER.read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^    autoDeployTrigger: checksPass$")
        # The older boolean must not reappear next to it.
        self.assertNotRegex(text, r"(?m)^\s+autoDeploy:")

    def test_python_has_the_tarfile_header_fix(self):
        match = re.search(
            r"key: PYTHON_VERSION\n\s+value: \"?(\d+)\.(\d+)\.(\d+)\"?\s*$",
            RENDER.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        self.assertIsNotNone(match, "render.yaml must pin a full Python version")
        version = tuple(int(part) for part in match.groups())
        # The slow pax header parsing was fixed in 3.12.6.
        self.assertGreaterEqual(version, (3, 12, 6))
        self.assertRegex(
            RENDER_ENV.read_text(encoding="utf-8"),
            rf"(?m)^PYTHON_VERSION={re.escape('.'.join(match.groups()))}$",
        )


class IndirectDependencyTests(unittest.TestCase):
    def test_every_installed_indirect_dependency_is_pinned(self):
        pending = [(requirement, "") for requirement in _direct_requirements()]
        pinned = {canonicalize_name(requirement.name) for requirement, _ in pending}
        seen, missing = set(), set()
        while pending:
            requirement, parent = pending.pop()
            name = canonicalize_name(requirement.name)
            if name not in pinned:
                missing.add(f"{name} (needed by {parent})")
            for extra in {"", *requirement.extras}:
                if (name, extra) in seen:
                    continue
                seen.add((name, extra))
                try:
                    declared = distribution(requirement.name).requires or []
                except PackageNotFoundError:
                    continue  # optional locally (tree-sitter grammars); CI has them
                for text in declared:
                    child = Requirement(text)
                    if child.marker is None or child.marker.evaluate({"extra": extra}):
                        pending.append((child, name))
        self.assertIn(("starlette", ""), seen)
        self.assertEqual(sorted(missing), [])


if __name__ == "__main__":
    unittest.main()
