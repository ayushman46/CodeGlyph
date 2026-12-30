"""A 422 from "create a pull request" is always a clear GitHubAPIError.

GitHub documents two 422 bodies: ``errors`` as objects and ``errors`` as plain
strings. The second one (and an unreadable body) used to escape as an
AttributeError/ValueError after the branch had already been pushed.
"""

import unittest
from unittest.mock import patch

import httpx

from github import github_client

_REAL_CLIENT = httpx.AsyncClient


class PullRequestRejectionTests(unittest.IsolatedAsyncioTestCase):
    async def _open(self, post_response, pulls=None):
        def handler(request):
            return post_response if request.method == "POST" else httpx.Response(200, json=pulls or [])

        def client(**kwargs):
            return _REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

        with patch.object(github_client.httpx, "AsyncClient", client):
            return await github_client.open_pull_request("token", "o", "r", "me:codeglyph/x", "main", "T", "B")

    async def test_unusual_422_bodies_are_reported_as_rejections(self):
        for response in (
            httpx.Response(422, json={"message": "Validation Failed", "errors": ["Base is invalid"]}),
            httpx.Response(422, json={"message": "Validation Failed", "errors": None}),
            httpx.Response(422, json=["unexpected"]),
            httpx.Response(422, text="<html>"),
        ):
            with self.subTest(body=response.text), self.assertRaises(github_client.GitHubAPIError):
                await self._open(response)

    async def test_existing_pull_request_is_found_from_either_error_form(self):
        message = "A pull request already exists for me:codeglyph/x."
        pull = {"html_url": "https://github.com/o/r/pull/7", "number": 7, "title": "T"}
        for error in (message, {"message": message}):
            with self.subTest(error=error):
                result = await self._open(httpx.Response(422, json={"errors": [error]}), [pull])
                self.assertEqual(result["pr_number"], 7)
                self.assertTrue(result["already_existed"])

    async def test_existing_pull_request_lookup_is_limited_to_the_requested_base(self):
        """GitHub allows one open pull request per head *and base*."""
        seen = []

        def handler(request):
            if request.method == "POST":
                return httpx.Response(422, json={"errors": [{"message": "A pull request already exists for me:codeglyph/x."}]})
            seen.append(dict(request.url.params))
            return httpx.Response(200, json=[{"html_url": "https://github.com/o/r/pull/7", "number": 7, "title": "T"}])

        def client(**kwargs):
            return _REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

        with patch.object(github_client.httpx, "AsyncClient", client):
            await github_client.open_pull_request("token", "o", "r", "me:codeglyph/x", "main", "T", "B")
        self.assertEqual(seen, [{"head": "me:codeglyph/x", "base": "main", "state": "open"}])


if __name__ == "__main__":
    unittest.main()
