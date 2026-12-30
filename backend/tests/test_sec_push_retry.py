"""One change operation produces one set of commits and one pull request.

Interrupted pushes (cancelled, killed, or with failing database writes) must be
resumable with the same idempotency key, and a retry must never commit or open
a pull request a second time. GitHub is an in-memory double.
"""

import asyncio
import json
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_pr_quality as pq  # noqa: E402
from api import github_router  # noqa: E402
from api.github_router import PushFileRequest, push_pr  # noqa: E402

run = asyncio.run
BRANCH = "codeglyph/fix"


class PullListGitHub(pq.FakeGitHub):
    """The shared double plus pull request listing and GitHub's duplicate check."""

    def _get(self, rest, request, body):
        if rest == "/pulls":
            head = request.url.params["head"].split(":")[-1]
            state = request.url.params.get("state", "open")
            return httpx.Response(200, json=[
                pull for pull in self.pulls.values() if pull["head"]["ref"] == head and state in ("all", pull["state"])
            ])
        return super()._get(rest, request, body)

    def _post(self, rest, request, body):
        if rest == "/pulls":
            head = body["head"].split(":")[-1]
            if any(pull["head"]["ref"] == head and pull["state"] == "open" for pull in self.pulls.values()):
                return httpx.Response(422, json={"errors": [{"message": "A pull request already exists for acme:x."}]})
            response = super()._post(rest, request, body)
            self.pulls[response.json()["number"]]["created_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            return response
        return super()._post(rest, request, body)

    def count(self, suffix):
        return sum(1 for method, path in self.requests if method == "POST" and path.endswith(suffix))


class PushRetryTests(pq.RouterTestCase):
    def setUp(self):
        super().setUp()
        self.hub = PullListGitHub(self.files)
        patcher = self.hub.patched()
        patcher.start()
        self.addCleanup(patcher.stop)

    def change(self, **fields):
        fields = {"key": "one-operation", "branch_name": BRANCH, **fields}
        return self.request([PushFileRequest(
            file_path="src/retry.py", new_content=pq.RETRY_PY_EDITED, file_sha=self.hub.sha_of("src/retry.py"),
        )], **fields)

    def row(self):
        return run(self.store.fetch_one("SELECT * FROM github_change_operations"))

    def age(self, minutes):
        old = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
        run(self.store.execute("UPDATE github_change_operations SET status = 'processing', updated_at = ?", [old]))

    def interrupt_at(self, name, *, after=False, error=asyncio.CancelledError):
        """Stop the push at ``name``, before or after GitHub performed it."""
        real = getattr(github_router, name)

        async def stop(*args, **kwargs):
            if after:
                await real(*args, **kwargs)
            raise error()

        with patch.object(github_router, name, stop), self.assertRaises((error, HTTPException)):
            request = self.change()
            self.push(request)
        return request

    def assert_single_push(self, pulls=1):
        self.assertEqual(self.hub.count("/git/commits"), 1)
        self.assertEqual(len(self.hub.pulls), pulls)
        self.assertEqual(sorted(self.hub.refs), sorted(["main", *{pull["head"]["ref"] for pull in self.hub.pulls.values()}]))

    def test_cancelled_push_is_released_and_resumed(self):
        request = self.interrupt_at("open_pull_request")
        self.assertEqual(self.row()["status"], "failed")
        self.assertEqual(json.loads(self.row()["result_json"])["progress"]["commit_sha"], self.hub.refs[BRANCH])
        self.assertTrue(self.push(request)["success"])
        self.assertEqual(self.row()["status"], "completed")
        self.assert_single_push()

    def test_fresh_claim_is_refused_and_an_expired_one_is_taken_over(self):
        request = self.interrupt_at("open_pull_request")
        self.age(1)
        with self.assertRaises(HTTPException) as context:
            self.push(request)
        self.assertEqual(context.exception.status_code, 409)
        self.assertEqual(context.exception.headers["X-Error-Code"], "push_in_progress")
        self.age(16)
        self.assertTrue(self.push(request)["success"])
        self.assert_single_push()

    def test_deadline_ends_before_the_claim_can_be_taken_over(self):
        self.assertLess(github_router.PUSH_DEADLINE_SECONDS, github_router.PUSH_LEASE.total_seconds())

        async def hang(*args, **kwargs):
            await asyncio.sleep(30)

        with patch.object(github_router, "PUSH_DEADLINE_SECONDS", 0.2), patch.object(github_router, "open_pull_request", hang):
            with self.assertRaises(HTTPException) as context:
                self.push(self.change())
        self.assertEqual(context.exception.status_code, 502)
        self.assertEqual(self.row()["status"], "failed")

    def test_pull_request_opened_before_the_interruption_is_returned(self):
        for state in ("open", "closed"):
            with self.subTest(state=state):
                self.setUp()
                request = self.interrupt_at("open_pull_request", after=True)
                self.hub.pulls[1]["state"] = state
                if state == "closed":
                    # Merged or closed meanwhile, and its branch was deleted.
                    del self.hub.refs[BRANCH]
                result = self.push(request)
                self.assertEqual((result["pr_number"], result["already_existed"]), (1, True))
                self.assertEqual(len(self.hub.pulls), 1)
                self.assertEqual(self.hub.count("/git/commits"), 1)
                self.assertEqual(self.hub.count("/git/refs"), 1)

    def test_older_pull_request_of_a_reused_branch_is_not_returned(self):
        self.hub.pulls[1] = {"number": 1, "html_url": "old", "title": "old", "state": "closed",
                             "head": {"ref": BRANCH, "sha": "f" * 40}, "created_at": "2020-01-01T00:00:00Z"}
        request = self.interrupt_at("open_pull_request")
        self.assertEqual(self.push(request)["pr_number"], 2)

    def test_failed_lookup_never_opens_a_pull_request(self):
        request = self.interrupt_at("open_pull_request", after=True)
        self.hub.fail("GET", r"/pulls$", 502)
        with self.assertRaises(HTTPException):
            self.push(request)
        self.assertEqual(self.hub.count("/pulls"), 1)

    def test_interruption_before_the_branch_exists_reuses_the_commit(self):
        self.hub.fail("POST", r"/git/refs$", 502)
        with self.assertRaises(HTTPException):
            self.push(self.change())
        self.hub.overrides.clear()
        # The base moving on must not turn the retry into a second commit.
        request = self.change()
        self.hub.commit_upstream({"README.md": "# Moved on\n"})
        self.assertTrue(self.push(request)["success"])
        self.assert_single_push()

    def test_commit_is_recorded_before_the_branch_is_created(self):
        with patch.object(github_router, "_write_operation", AsyncMock(side_effect=RuntimeError("database down"))):
            with self.assertRaises(HTTPException):
                self.push(self.change())
        self.assertEqual(self.hub.count("/git/refs"), 0)

    def test_retry_with_another_or_no_branch_name_stays_on_the_recorded_branch(self):
        self.interrupt_at("open_pull_request")
        result = self.push(self.change(branch_name="codeglyph/renamed"))
        self.assertEqual(result["branch_name"], BRANCH)
        self.assert_single_push()

    def test_generated_branch_name_is_stable_across_retries(self):
        self.hub.fail("POST", r"/git/blobs$", 502)
        names = []
        real = github_router.create_branch_and_commit

        async def spy(*args, **kwargs):
            names.append(args[4])
            return await real(*args, **kwargs)

        with patch.object(github_router, "create_branch_and_commit", spy):
            for _ in range(2):
                with self.assertRaises(HTTPException):
                    self.push(self.change(branch_name=""))
        self.assertEqual(names[0], names[1])
        self.assertTrue(names[0].startswith("codeglyph/patch-"))

    def test_refused_branch_name_can_be_changed_under_the_same_key(self):
        self.hub.refs[BRANCH] = self.hub.refs["main"]
        with self.assertRaises(HTTPException) as context:
            self.push(self.change())
        self.assertIn("already exists", context.exception.detail)
        self.assertIsNone(self.row()["result_json"])
        self.assertEqual(self.push(self.change(branch_name="codeglyph/other"))["branch_name"], "codeglyph/other")

    def test_unsaved_result_releases_the_operation_and_the_retry_finds_the_pr(self):
        real = github_router._write_operation

        async def fail_completed(store, sql, args):
            if "'completed'" in sql:
                raise RuntimeError("database down")
            return await real(store, sql, args)

        with patch.object(github_router, "_write_operation", fail_completed):
            first = self.push(request := self.change())
        self.assertIs(first["operation_persisted"], False)
        self.assertEqual(self.row()["status"], "failed")
        self.assertEqual(self.push(request)["pr_number"], first["pr_number"])
        self.assertEqual(self.row()["status"], "completed")
        self.assert_single_push()

    def test_checks_refuse_a_new_push_but_not_the_resume_of_a_recorded_commit(self):
        failing = AsyncMock(return_value={"status": "fail", "files": []})
        with patch.object(github_router, "_push_quality", failing), self.assertRaises(HTTPException) as context:
            self.push(self.change())
        self.assertEqual(context.exception.status_code, 422)
        self.assertEqual(self.hub.writes, [])
        request = self.interrupt_at("open_pull_request")
        with patch.object(github_router, "_push_quality", failing):
            self.assertTrue(self.push(request)["success"])
        self.assert_single_push()

    def test_failing_release_keeps_the_github_error(self):
        self.hub.fail("POST", r"/pulls$", 403, {"message": "no access"})
        real = github_router._write_operation

        async def fail_failed(store, sql, args):
            if "status = 'failed'" in sql:
                raise RuntimeError("database down")
            return await real(store, sql, args)

        with patch.object(github_router, "_write_operation", fail_failed), self.assertRaises(HTTPException) as context:
            self.push(self.change())
        self.assertEqual(context.exception.status_code, 403)

    def test_retry_with_out_of_date_progress_cannot_claim(self):
        self.hub.fail("GET", r"/git/ref/heads/main$", 502)
        with self.assertRaises(HTTPException):
            self.push(self.change())
        self.hub.overrides.clear()
        real = github_router._push_quality
        request = self.change()

        async def overtaken(*args, **kwargs):
            # Between this retry's read and its claim, another one runs and
            # fails after recording its commit.
            with patch.object(github_router, "_push_quality", real), \
                 patch.object(github_router, "open_pull_request", AsyncMock(side_effect=RuntimeError("stop"))):
                with self.assertRaises(HTTPException):
                    await push_pr(request, SimpleNamespace(id=pq.USER))
            return await real(*args, **kwargs)

        with patch.object(github_router, "_push_quality", overtaken), self.assertRaises(HTTPException) as context:
            self.push(request)
        self.assertEqual(context.exception.status_code, 409)
        self.assertTrue(self.push(request)["success"])
        self.assert_single_push()

    def test_concurrent_requests_push_once(self):
        request = self.change()

        async def both():
            user = SimpleNamespace(id=pq.USER)
            return await asyncio.gather(push_pr(request, user), push_pr(request, user), return_exceptions=True)

        outcomes = run(both())
        self.assertEqual(sum(isinstance(item, dict) for item in outcomes), 1)
        self.assertEqual([item.status_code for item in outcomes if isinstance(item, HTTPException)], [409])
        self.assert_single_push()


if __name__ == "__main__":
    unittest.main()
