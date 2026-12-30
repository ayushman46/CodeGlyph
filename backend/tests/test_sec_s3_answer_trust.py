"""Answer checks stay linear on padded text, and retries respect the deadline."""

import asyncio
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from openai import RateLimitError

from agent import nemotron

BACKEND = Path(__file__).resolve().parents[1]


class PaddedAnswerTests(unittest.TestCase):
    def _run(self, body: str) -> str:
        # In a child process: a backtracking regex cannot be interrupted here.
        code = "from api.answer_trust import names_presented_as_existing as f\n" + body
        return subprocess.run([sys.executable, "-c", code], cwd=BACKEND, timeout=20,
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_padding_after_a_name(self):
        self.assertEqual(self._run("print(f('| `load_user`' + ' ' * 60 + '| loads |'))"), "{'load_user'}")

    def test_padding_before_a_name(self):
        self.assertEqual(self._run("print(f('there is no' + ' ' * 60 + '| `load_user` |'))"), "{'load_user'}")

    def test_padded_absence_is_still_recognised(self):
        self.assertEqual(self._run("print(f('`load_user`' + ' ' * 60 + 'does not exist'))"), "set()")


class RetryDeadlineTests(unittest.TestCase):
    def test_a_retry_wait_past_the_deadline_goes_to_the_fallback(self):
        request = httpx.Request("POST", "https://example.test")
        busy = RateLimitError("busy", response=httpx.Response(429, headers={"retry-after": "60"}, request=request), body=None)
        choice = MagicMock(finish_reason="stop")
        choice.message.content = "It works."
        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=[busy, MagicMock(choices=[choice])])
        sleep = AsyncMock()
        with patch.object(nemotron, "require_nvidia_api_key", return_value="test"), \
                patch.object(nemotron, "get_async_client", return_value=client), \
                patch.object(nemotron, "_acquire_slot", AsyncMock()), \
                patch.object(nemotron.asyncio, "sleep", sleep):
            answer = asyncio.run(nemotron.complete(
                [], model="a", fallback_models=["b"], retry_attempts=3, deadline=time.monotonic() + 30))
        self.assertEqual(answer, "It works.")
        sleep.assert_not_awaited()
        self.assertEqual(client.chat.completions.create.await_args.kwargs["model"], "b")


if __name__ == "__main__":
    unittest.main()
