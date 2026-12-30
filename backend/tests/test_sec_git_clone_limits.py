"""Security regressions for the git clone fallback's limits.

- GitPython ignores ``kill_after_timeout`` for clones, so a stalled clone
  blocked the only ingestion worker; the clone must end on time or on a stop.
- A stalled download, or one that dropped after a large part had arrived,
  must not be started again through git.
- A clone larger than the archive download limit is removed and rejected.
"""

import io
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from ingest import cloner
from ingest.cloner import (
    RepositoryCloneError,
    RepositoryValidationError,
    SourceFetchCancelled,
    acquire_repository_source,
    clone_repo_shallow,
)

CANONICAL = "https://github.com/octocat/Hello-World.git"
URLOPEN_TARGET = "ingest.cloner.urllib.request.urlopen"


class _ReposDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repos_dir = self.root / "repos_temp"
        patcher = patch.object(cloner, "REPOS_DIR", self.repos_dir)
        patcher.start()
        self.addCleanup(patcher.stop)


@unittest.skipUnless(os.name == "posix", "uses a shell script as a fake git")
class CloneLimitTests(_ReposDirCase):
    def fake_git(self, body):
        """Put a fake ``git`` first on PATH; $TARGET is the clone directory."""
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        script = bin_dir / "git"
        script.write_text(f'#!/bin/sh\nfor TARGET in "$@"; do :; done\n{body}\n')
        script.chmod(0o755)
        patcher = patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def stalled_git(self):
        # The sleep is a child of the script, like git's own remote helpers.
        self.fake_git(f'sleep 30 &\necho $! > "{self.root}/child.pid"\nwait')

    def assert_stopped_and_removed(self, started):
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(os.listdir(self.repos_dir), [])
        child = int((self.root / "child.pid").read_text())
        give_up = time.monotonic() + 5
        while time.monotonic() < give_up:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail("git's helper process survived the kill")

    def test_stalled_clone_is_killed_at_the_time_limit(self):
        self.stalled_git()
        started = time.monotonic()
        with patch.object(cloner.settings, "clone_timeout_seconds", 1):
            with self.assertRaises(RepositoryCloneError) as raised:
                clone_repo_shallow("octocat/Hello-World")
        self.assertIn("took too long", str(raised.exception))
        self.assert_stopped_and_removed(started)

    def test_stop_request_ends_a_running_clone(self):
        self.stalled_git()
        started = time.monotonic()
        # Stop only once git is running, so this is not the pre-clone check.
        with patch(URLOPEN_TARGET, side_effect=ConnectionRefusedError("down")), \
                self.assertLogs("ingest.cloner", level="WARNING"):
            with self.assertRaises(SourceFetchCancelled):
                acquire_repository_source("octocat/Hello-World", lambda: (self.root / "child.pid").exists())
        self.assert_stopped_and_removed(started)

    def test_oversized_clone_is_removed_and_rejected(self):
        self.fake_git('mkdir -p "$TARGET/.git/objects"\nhead -c 5000 /dev/zero > "$TARGET/.git/objects/pack"')
        with patch.object(cloner.settings, "archive_max_download_bytes", 1000):
            with self.assertRaises(RepositoryValidationError) as raised:
                clone_repo_shallow("octocat/Hello-World")
        self.assertIn("download limit", str(raised.exception))
        self.assertEqual(os.listdir(self.repos_dir), [])

    def test_running_clone_is_killed_once_it_exceeds_the_size_limit(self):
        self.fake_git(
            'mkdir -p "$TARGET/.git"\nhead -c 5000 /dev/zero > "$TARGET/.git/pack"\n'
            f'sleep 30 &\necho $! > "{self.root}/child.pid"\nwait'
        )
        started = time.monotonic()
        with patch.object(cloner.settings, "archive_max_download_bytes", 1000), \
                patch.object(cloner, "CLONE_SIZE_CHECK_SECONDS", 0.5):
            with self.assertRaises(RepositoryValidationError):
                clone_repo_shallow("octocat/Hello-World")
        self.assert_stopped_and_removed(started)

    def test_git_exiting_just_before_the_kill_keeps_the_original_error(self):
        # The process ends between the poll and the kill, which macOS reports
        # as PermissionError and Linux as ProcessLookupError.
        for error in (PermissionError(1, "not permitted"), ProcessLookupError(3, "no such process")):
            with self.subTest(error=type(error).__name__), \
                    patch("ingest.cloner.subprocess.Popen") as popen, \
                    patch("ingest.cloner.os.killpg", side_effect=error) as killpg, \
                    patch("ingest.cloner._wait_for_clone", side_effect=SourceFetchCancelled("stop")):
                popen.return_value.poll.return_value = None
                with self.assertRaises(SourceFetchCancelled):
                    clone_repo_shallow("octocat/Hello-World")
                killpg.assert_called_once()
                popen.return_value.wait.assert_called_once_with()
                self.assertEqual(os.listdir(self.repos_dir), [])

    def test_finished_clone_is_kept_and_git_never_prompts(self):
        self.fake_git('echo "$GIT_TERMINAL_PROMPT" > "$TARGET/prompt"\necho "$@" > "$TARGET/args"')
        path = Path(clone_repo_shallow("octocat/Hello-World", branch="feature/x"))
        self.assertEqual((path / "prompt").read_text().strip(), "0")
        self.assertEqual(
            (path / "args").read_text().strip(),
            f"clone --depth=1 --filter=blob:none --branch=feature/x -- {CANONICAL} {path}",
        )


class InterruptedDownloadFallbackTests(_ReposDirCase):
    def fetch(self, error, *, threshold=cloner.GIT_FALLBACK_MAX_ARCHIVE_BYTES):
        """Serve a few archive bytes, then fail with ``error``."""
        clone_path = self.root / "clone"
        clone_path.mkdir(exist_ok=True)

        class Dropping(io.RawIOBase):
            served = False

            def read(self, size=-1):
                if self.served:
                    raise error
                self.served = True
                return b"\x1f"

        with patch(URLOPEN_TARGET, side_effect=lambda *a, **k: Dropping()), \
                patch.object(cloner, "GIT_FALLBACK_MAX_ARCHIVE_BYTES", threshold), \
                patch("ingest.cloner.Repo", return_value=MagicMock()), \
                patch("ingest.cloner.clone_repo_shallow", return_value=str(clone_path)) as clone:
            try:
                return acquire_repository_source("octocat/Hello-World"), clone
            except RepositoryCloneError as raised:
                return raised, clone

    def assert_not_retried(self, result, clone):
        clone.assert_not_called()
        self.assertIsInstance(result, RepositoryCloneError)
        self.assertIn("interrupted", str(result))
        self.assertEqual(os.listdir(self.repos_dir), [])

    def test_stalled_read_is_not_retried_through_git(self):
        self.assert_not_retried(*self.fetch(TimeoutError("timed out")))

    def test_early_reset_still_falls_back_to_git(self):
        with self.assertLogs("ingest.cloner", level="WARNING"):
            snapshot, clone = self.fetch(ConnectionResetError("reset"))
        clone.assert_called_once_with(CANONICAL)
        self.assertEqual(snapshot.source, "git")

    def test_reset_of_a_known_large_download_is_not_retried_through_git(self):
        self.assert_not_retried(*self.fetch(ConnectionResetError("reset"), threshold=0))


if __name__ == "__main__":
    unittest.main()
