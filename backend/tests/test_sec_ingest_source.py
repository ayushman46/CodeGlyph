"""Security regressions for repository source acquisition.

- The git-clone fallback applies none of the archive size limits, so only a
  genuine network failure may reach it, and a stop must be honoured first.
- A percent-encoded slash must not smuggle ``../`` into the archive URL.
- Working copies leaked by a dead worker are swept at worker start-up.
"""

import asyncio
import io
import os
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from ingest import cloner, local_worker
from ingest.cloner import (
    RepositoryCloneError,
    RepositoryValidationError,
    SourceFetchCancelled,
    acquire_repository_source,
    parse_github_ref,
    repository_source_url,
    sweep_stale_repositories,
)

CANONICAL = "https://github.com/octocat/Hello-World.git"
URLOPEN_TARGET = "ingest.cloner.urllib.request.urlopen"


class _ReposDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repos_dir = Path(self._tmp.name) / "repos_temp"
        patcher = patch.object(cloner, "REPOS_DIR", self.repos_dir)
        patcher.start()
        self.addCleanup(patcher.stop)


class GitFallbackGateTests(_ReposDirCase):
    def assert_no_fallback(self, message_part, **urlopen_behaviour):
        with patch(URLOPEN_TARGET, **urlopen_behaviour), \
                patch("ingest.cloner.clone_repo_shallow") as clone:
            with self.assertRaises(RepositoryCloneError) as raised:
                acquire_repository_source("octocat/Hello-World")
        clone.assert_not_called()
        self.assertFalse(raised.exception.retry_with_git)
        self.assertIn(message_part, str(raised.exception))
        self.assertEqual(os.listdir(self.repos_dir), [])

    def test_flag_defaults_to_false(self):
        self.assertFalse(RepositoryCloneError("boom").retry_with_git)
        self.assertFalse(RepositoryCloneError("missing", not_found=True).retry_with_git)

    def test_unreadable_archive_does_not_fall_back_to_git(self):
        self.assert_no_fallback(
            "could not be read", side_effect=lambda *a, **k: io.BytesIO(b"not a gzip stream"),
        )

    def test_download_deadline_does_not_fall_back_to_git(self):
        with patch.object(cloner.settings, "source_fetch_timeout_seconds", 0):
            self.assert_no_fallback(
                "took too long", side_effect=lambda *a, **k: io.BytesIO(b"\x1f\x8b" + b"\0" * 64),
            )

    def test_client_error_status_does_not_fall_back_to_git(self):
        for code in (403, 429):
            with self.subTest(code=code):
                self.assert_no_fallback(
                    f"HTTP {code}", side_effect=urllib.error.HTTPError("u", code, "Nope", {}, None),
                )

    def test_network_failures_still_fall_back_to_git(self):
        clone_path = os.path.join(self._tmp.name, "clone")
        os.makedirs(clone_path)

        class Dropped(io.RawIOBase):
            def read(self, size=-1):
                raise ConnectionResetError("reset")

        failures = {
            "unreachable": dict(side_effect=urllib.error.URLError("down")),
            "http_503": dict(side_effect=urllib.error.HTTPError("u", 503, "Unavailable", {}, None)),
            "interrupted": dict(side_effect=lambda *a, **k: Dropped()),
        }
        for name, behaviour in failures.items():
            with self.subTest(name=name):
                with patch(URLOPEN_TARGET, **behaviour), \
                        patch("ingest.cloner.clone_repo_shallow", return_value=clone_path) as clone, \
                        patch("ingest.cloner.Repo", return_value=MagicMock()), \
                        self.assertLogs("ingest.cloner", level="WARNING"):
                    snapshot = acquire_repository_source("octocat/Hello-World")
                clone.assert_called_once_with(CANONICAL)
                self.assertEqual(snapshot.source, "git")

    def test_stop_request_is_honoured_before_the_clone_starts(self):
        calls = []

        def should_stop():
            # False while the archive is attempted, True once the fallback starts.
            calls.append(1)
            return len(calls) > 1

        with patch(URLOPEN_TARGET, side_effect=urllib.error.URLError("down")), \
                patch("ingest.cloner.clone_repo_shallow") as clone, \
                self.assertLogs("ingest.cloner", level="WARNING"):
            with self.assertRaises(SourceFetchCancelled):
                acquire_repository_source("octocat/Hello-World", should_stop)
        clone.assert_not_called()

    def test_ref_fallback_tries_the_longest_branch_split_first(self):
        clone_path = os.path.join(self._tmp.name, "clone")
        os.makedirs(clone_path)
        with patch(URLOPEN_TARGET, side_effect=urllib.error.URLError("down")), \
                patch("ingest.cloner.clone_repo_shallow", return_value=clone_path) as clone, \
                patch("ingest.cloner.Repo", return_value=MagicMock()), \
                self.assertLogs("ingest.cloner", level="WARNING"):
            snapshot = acquire_repository_source("https://github.com/octocat/Hello-World/tree/feature/x")
        clone.assert_called_once_with(CANONICAL, branch="feature/x")
        self.assertEqual(snapshot.ref, "feature/x")

    def test_ref_fallback_moves_to_shorter_splits_and_reports_the_last_failure(self):
        clone_path = os.path.join(self._tmp.name, "clone")
        os.makedirs(clone_path)
        attempts = []

        def fake_clone(url, branch=None):
            attempts.append(branch)
            if branch != "feature":
                raise RepositoryCloneError(f"no branch {branch}")
            return clone_path

        with patch(URLOPEN_TARGET, side_effect=urllib.error.URLError("down")), \
                patch("ingest.cloner.clone_repo_shallow", side_effect=fake_clone), \
                patch("ingest.cloner.Repo", return_value=MagicMock()), \
                self.assertLogs("ingest.cloner", level="WARNING"):
            snapshot = acquire_repository_source("https://github.com/octocat/Hello-World/tree/feature/x")
        self.assertEqual(attempts, ["feature/x", "feature"])
        self.assertEqual(snapshot.ref, "feature")

        with patch(URLOPEN_TARGET, side_effect=urllib.error.URLError("down")), \
                patch("ingest.cloner.clone_repo_shallow", side_effect=lambda url, branch=None: (_ for _ in ()).throw(
                    RepositoryCloneError(f"no branch {branch}"))), \
                patch("ingest.cloner.Repo", return_value=MagicMock()), \
                self.assertLogs("ingest.cloner", level="WARNING"):
            with self.assertRaises(RepositoryCloneError) as raised:
                acquire_repository_source("https://github.com/octocat/Hello-World/tree/feature/x")
        self.assertEqual(str(raised.exception), "no branch feature")

    def test_ref_fallback_does_not_repeat_a_clone_that_used_up_the_time_allowance(self):
        attempts = []

        def slow_clone(url, branch=None):
            attempts.append(branch)
            raise RepositoryCloneError(f"timed out {branch}")

        with patch(URLOPEN_TARGET, side_effect=urllib.error.URLError("down")), \
                patch.object(cloner.settings, "clone_timeout_seconds", 0), \
                patch("ingest.cloner.clone_repo_shallow", side_effect=slow_clone), \
                patch("ingest.cloner.Repo", return_value=MagicMock()), \
                self.assertLogs("ingest.cloner", level="WARNING"):
            with self.assertRaises(RepositoryCloneError) as raised:
                acquire_repository_source("https://github.com/octocat/Hello-World/tree/a/b/c/d")
        self.assertEqual(attempts, ["a/b/c/d"])
        self.assertEqual(str(raised.exception), "timed out a/b/c/d")



class EncodedSlashRefTests(unittest.TestCase):
    def test_encoded_slash_in_a_ref_is_rejected(self):
        rejected = [
            "o/r/tree/x%2F..%2F..%2Fa%2Fb",
            "o/r/blob/a%2F..%2Fb/file",
            "https://github.com/o/r/tree/x%2F..%2F..%2F..%2F..%2Fother-owner%2Fother-repo%2Ftar.gz%2FHEAD",
            "https://github.com/o/r/tree/feature%2Fx",
            "https://github.com/o/r/tree/main/x%2f..%2fy",
            "https://github.com/o/r/tree/x%252F..%252Fy",
        ]
        for value in rejected:
            with self.subTest(value=value):
                with self.assertRaises(RepositoryValidationError):
                    parse_github_ref(value)
                with self.assertRaises(RepositoryValidationError):
                    repository_source_url(value)

    def test_rejected_ref_never_reaches_the_network(self):
        with patch(URLOPEN_TARGET) as opener, patch("ingest.cloner.clone_repo_shallow") as clone:
            with self.assertRaises(RepositoryValidationError):
                acquire_repository_source("https://github.com/o/r/tree/x%2F..%2F..%2Fa%2Fb")
        opener.assert_not_called()
        clone.assert_not_called()

    def test_real_slashes_in_branch_names_still_parse(self):
        ref = parse_github_ref("o/r/tree/feature/x")
        self.assertEqual(ref.segments, ("feature", "x"))
        self.assertEqual(ref.candidates(), ["feature/x", "feature"])
        self.assertEqual(repository_source_url("o/r/tree/feature/x"), "https://github.com/o/r/tree/feature/x")
        self.assertEqual(parse_github_ref("o/r/tree/release%2Dv2").segments, ("release-v2",))


class StaleRepositorySweepTests(_ReposDirCase):
    def make_dir(self, name, age_seconds=0):
        path = self.repos_dir / name
        path.mkdir(parents=True)
        (path / "file.py").write_text("x\n")
        if age_seconds:
            stamp = time.time() - age_seconds
            os.utime(path, (stamp, stamp))
        return path

    def test_missing_directory_is_not_an_error(self):
        self.assertEqual(sweep_stale_repositories(60), 0)

    def test_only_old_repo_directories_are_removed(self):
        old = self.make_dir("repo-old", age_seconds=7200)
        fresh = self.make_dir("repo-fresh")
        recent = self.make_dir("repo-recent", age_seconds=600)
        other = self.make_dir("keep-me", age_seconds=7200)
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        (outside / "precious.txt").write_text("keep\n")
        link = self.repos_dir / "repo-link"
        os.symlink(outside, link, target_is_directory=True)
        stamp = time.time() - 7200
        os.utime(link, (stamp, stamp), follow_symlinks=False)
        os.utime(outside, (stamp, stamp))
        stray_file = self.repos_dir / "repo-file"
        stray_file.write_text("x\n")
        os.utime(stray_file, (stamp, stamp))

        self.assertEqual(sweep_stale_repositories(3600), 1)

        self.assertFalse(old.exists())
        for kept in (fresh, recent, other, stray_file):
            self.assertTrue(kept.exists(), kept.name)
        self.assertTrue(link.is_symlink())
        self.assertTrue((outside / "precious.txt").exists())

    def test_one_unremovable_entry_does_not_stop_the_sweep(self):
        first = self.make_dir("repo-a", age_seconds=7200)
        second = self.make_dir("repo-b", age_seconds=7200)
        real_lstat = os.lstat

        def flaky_lstat(path, *args, **kwargs):
            if os.path.basename(str(path)) == "repo-a":
                raise PermissionError("denied")
            return real_lstat(path, *args, **kwargs)

        with patch.object(cloner.os, "lstat", side_effect=flaky_lstat):
            self.assertEqual(sweep_stale_repositories(3600), 1)
        self.assertTrue(first.exists())
        self.assertFalse(second.exists())


class WorkerStartupSweepTests(unittest.IsolatedAsyncioTestCase):
    def test_stale_age_outlasts_a_whole_job(self):
        age = local_worker.stale_working_copy_age_seconds()
        self.assertGreaterEqual(age, 3600)
        self.assertGreaterEqual(
            age,
            local_worker.settings.source_fetch_timeout_seconds + local_worker.settings.ingestion_job_timeout_seconds,
        )

    async def test_worker_sweeps_once_at_start_and_survives_a_failing_sweep(self):
        order = []

        async def fake_queue():
            order.append("queue")

        async def idle():
            await asyncio.Event().wait()

        def fake_sweep(age):
            order.append(("sweep", age))
            return 2

        with patch.object(local_worker, "sweep_stale_repositories", side_effect=fake_sweep), \
                patch.object(local_worker, "_process_queue_forever", fake_queue), \
                patch.object(local_worker, "_recovery_loop", idle):
            await local_worker.process_queue_forever()
        self.assertEqual(order, [("sweep", local_worker.stale_working_copy_age_seconds()), "queue"])

        order.clear()
        with patch.object(local_worker, "sweep_stale_repositories", side_effect=OSError("disk")), \
                patch.object(local_worker, "_process_queue_forever", fake_queue), \
                patch.object(local_worker, "_recovery_loop", idle), \
                self.assertLogs("ingest.local_worker", level="WARNING"):
            await local_worker.process_queue_forever()
        self.assertEqual(order, ["queue"])

    def test_periodic_recovery_never_sweeps_working_copies(self):
        import inspect

        for function in (local_worker._recovery_loop, local_worker._process_queue_forever,
                         local_worker.run_recovery_sweep):
            self.assertNotIn("sweep_stale_repositories", inspect.getsource(function))
            self.assertNotIn("sweep_leaked_working_copies", inspect.getsource(function))


if __name__ == "__main__":
    unittest.main()
