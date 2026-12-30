"""Links to ordinary files whose names cannot be part of a git ref."""

import unittest

import test_000_environment  # noqa: F401  (isolated settings)

from ingest.cloner import RepositoryValidationError, parse_github_ref, repository_source_url

BASE = "https://github.com/octocat/hello"


class GitHubFileLinkTests(unittest.TestCase):
    def test_path_segments_that_are_not_ref_names_end_the_ref(self):
        for path, expected in {
            "blob/main/yarn.lock": ["main"],
            "tree/main/app/[slug]": ["main/app", "main"],
            "blob/main/app/%5Bslug%5D/page.tsx": ["main/app", "main"],
            "blob/main/My%20Docs/readme.md": ["main"],
        }.items():
            with self.subTest(path=path):
                self.assertEqual(parse_github_ref(f"{BASE}/{path}").candidates(), expected)
                stored = repository_source_url(f"{BASE}/{path}")
                self.assertEqual(parse_github_ref(stored).candidates(), expected)

    def test_invalid_refs_and_traversal_are_still_rejected(self):
        for path in (
            "tree/a.lock", "tree/bad%5Bname", "tree/main/%2E%2E/x", "tree/main/..%2Fx",
            "tree/main/[slug]/%2E%2E/x", "tree/main/a%255Bb", "tree/main/a%00b",
        ):
            with self.subTest(path=path), self.assertRaises(RepositoryValidationError):
                parse_github_ref(f"{BASE}/{path}")


if __name__ == "__main__":
    unittest.main()
