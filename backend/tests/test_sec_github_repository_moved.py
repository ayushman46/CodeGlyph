"""Redirects for renamed GitHub repositories are errors, and never followed."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

from api import github_router
from api.github_router import _github_http_error, pull_request_status
from github import github_client as gc
from github.github_client import GitHubNotFoundError, GitHubRepositoryMovedError

run = asyncio.run
LOCATION = "https://api.github.com/repositories/42/moved"
SHA = "a" * 40
_REAL_ASYNC_CLIENT = httpx.AsyncClient


class RepositoryMovedTests(unittest.TestCase):
    def github(self, answer=None):
        self.requests = []

        def handle(request):
            self.requests.append(request)
            response = answer(request) if answer else None
            status = 301 if request.method == "GET" else 307
            return response or httpx.Response(status, json={"message": "Moved Permanently", "url": LOCATION}, headers={"location": LOCATION})

        def client(*args, **kwargs):
            return _REAL_ASYNC_CLIENT(*args, transport=httpx.MockTransport(handle), **kwargs)

        patcher = patch("httpx.AsyncClient", client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.assertFalse([request for request in self.requests if "/repositories/42" in str(request.url)])

    def assert_moved(self, call):
        with self.assertRaisesRegex(GitHubRepositoryMovedError, "renamed or moved on GitHub") as context:
            run(call)
        self.assertNotIsInstance(context.exception, GitHubNotFoundError)

    def test_reads_and_writes_report_the_move(self):
        self.github()
        self.assert_moved(gc.get_repo_details("token", "acme", "widgets"))
        self.assert_moved(gc.fork_repo("token", "acme", "widgets", username="bob"))
        self.assert_moved(gc.get_file_at_ref("token", "acme", "widgets", "a.py", "main"))
        self.assert_moved(gc.get_blob_text("token", "acme", "widgets", SHA, 100))
        self.assert_moved(gc.open_pull_request("token", "acme", "widgets", "codeglyph/x", "main", "t", "b"))
        self.assertEqual(len(self.requests), 5)

    def test_file_existence_is_unknown_not_false(self):
        self.github()
        self.assert_moved(gc.file_exists_at_ref("token", "acme", "widgets", "a.py", "main"))

    def test_anonymous_fallback_reports_the_move(self):
        self.github(lambda request: httpx.Response(403, json={"message": "blocked"}) if "authorization" in request.headers else None)
        self.assert_moved(gc.get_repo_details("token", "acme", "widgets", allow_public_fallback=True))
        self.assert_moved(gc.get_file_at_ref("token", "acme", "widgets", "a.py", "main", allow_public_fallback=True))

    def test_redirected_ci_reads_are_not_empty_results(self):
        self.github(lambda request: httpx.Response(200, json={"number": 1, "head": {"sha": SHA}}) if request.url.path.endswith("/pulls/1") else None)
        self.assert_moved(gc.get_pull_request_status("token", "acme", "widgets", 1))

    def test_http_mapping(self):
        self.github()
        error = _github_http_error(GitHubRepositoryMovedError("moved"))
        self.assertEqual((error.status_code, error.headers["X-Error-Code"]), (404, "github_repository_moved"))
        with patch.object(github_router, "get_turso_store"), \
             patch.object(github_router, "_ensure_github_table", AsyncMock()), \
             patch.object(github_router, "_load_token", AsyncMock(return_value=("token", "bob"))), \
             patch.object(github_router, "resolve_repository_access", AsyncMock(return_value={"github_url": "https://github.com/acme/widgets"})), \
             self.assertRaises(HTTPException) as context:
            run(pull_request_status("widgets", 1, SimpleNamespace(id="user")))
        self.assertEqual(context.exception.status_code, 404)
        self.assertEqual(context.exception.headers["X-Error-Code"], "github_repository_moved")
        self.assertNotIn("Try again", context.exception.detail)


if __name__ == "__main__":
    unittest.main()
