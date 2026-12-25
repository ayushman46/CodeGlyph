"""CI supply-chain guards.

The workflows reference third-party actions. These tests keep two things in
place: Dependabot watches the action references and both dependency
manifests, and the CI workflow keeps its read-only default token. They read
the files as text so they need no YAML dependency.
"""

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPENDABOT = REPO_ROOT / ".github" / "dependabot.yml"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

_USES = re.compile(r"^\s*(?:-\s*)?uses:\s*(\S+)", re.MULTILINE)
_PINNED = re.compile(r"@[0-9a-f]{40}$")


def _dependabot_entries():
    """Return {ecosystem: {key: value}} for each entry under `updates:`."""
    entries = {}
    current = None
    for raw in DEPENDABOT.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        match = re.match(r"^\s*-\s*package-ecosystem:\s*(\S+)$", line)
        if match:
            current = entries.setdefault(match.group(1).strip("\"'"), {})
            continue
        if current is not None and ":" in line:
            key, value = line.strip().split(":", 1)
            current[key.strip()] = value.strip().strip("\"'")
    return entries


class DependabotConfigTests(unittest.TestCase):
    def test_config_exists_and_is_version_2(self):
        self.assertTrue(DEPENDABOT.is_file(), "missing .github/dependabot.yml")
        text = DEPENDABOT.read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^version:\s*2\s*$")
        self.assertRegex(text, r"(?m)^updates:\s*$")

    def test_github_actions_are_watched_weekly_from_the_root(self):
        entry = _dependabot_entries().get("github-actions")
        self.assertIsNotNone(entry, "no github-actions update entry")
        self.assertEqual(entry.get("directory"), "/")
        self.assertEqual(entry.get("interval"), "weekly")

    def test_backend_and_frontend_manifests_are_watched(self):
        entries = _dependabot_entries()
        self.assertEqual(entries.get("pip", {}).get("directory"), "/backend")
        self.assertEqual(entries.get("npm", {}).get("directory"), "/frontend")
        self.assertTrue((REPO_ROOT / "backend" / "requirements.txt").is_file())
        self.assertTrue((REPO_ROOT / "frontend" / "package-lock.json").is_file())


class WorkflowHardeningTests(unittest.TestCase):
    def _workflows(self):
        files = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
        self.assertTrue(files, "no workflow files found")
        return files

    def test_ci_default_token_is_read_only(self):
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^permissions:\s*\n\s+contents:\s*read\s*$")
        self.assertNotRegex(text, r"(?m)^\s*permissions:\s*write-all\s*$")
        self.assertNotRegex(text, r"(?m)^\s+[a-z-]+:\s*write\s*$")

    def test_every_action_reference_is_a_full_commit_sha(self):
        # A branch (@main) or a version tag (@v4) can be moved upstream to
        # different code. Only a full 40-character commit SHA is fixed;
        # Dependabot proposes each change to it as a pull request.
        for path in self._workflows():
            for ref in _USES.findall(path.read_text(encoding="utf-8")):
                if ref.startswith("./"):
                    continue
                with self.subTest(workflow=path.name, uses=ref):
                    self.assertRegex(ref, _PINNED)


if __name__ == "__main__":
    unittest.main()
