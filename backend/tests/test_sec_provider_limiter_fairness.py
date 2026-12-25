"""The shared NVIDIA limiter fails fast instead of stalling everyone's answers.

Its slots are process-wide, so a few busy accounts can use all of them. A
request then waits a bounded time, the wait counts against the edit deadline,
and the failure is neither retried nor repeated on the other chat model.
"""

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import config
from agent import nemotron
from agent.agent import ModelSwitch, run_agent_loop, stream_agent_answer
from agent.nemotron import LLMProviderError, LocalRateLimitError
from api.answer_trust import describe_answer_failure
from config import RateLimiter, RateLimiterBusy, settings

MESSAGES = [{"role": "user", "content": "x"}]


def saturated(frees_in: float, max_wait_seconds: float = 20.0) -> RateLimiter:
    """A one-slot limiter whose slot frees up in ``frees_in`` seconds."""
    limiter = RateLimiter(1, max_wait_seconds=max_wait_seconds)
    limiter.calls = [time.monotonic() - 60 + frees_in]
    return limiter


def reply(content: str) -> MagicMock:
    return MagicMock(choices=[MagicMock(message=MagicMock(content=content), finish_reason="stop")])


class RateLimiterWaitTests(unittest.TestCase):
    def assert_fails_at_once(self, limiter, **limits):
        started = time.monotonic()
        with self.assertRaises(RateLimiterBusy):
            asyncio.run(limiter.acquire(**limits))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(len(limiter.calls), 1)

    def test_a_slot_that_frees_too_late_fails_at_once(self):
        self.assert_fails_at_once(saturated(30))

    def test_a_caller_can_shorten_the_wait_but_not_extend_it(self):
        self.assert_fails_at_once(saturated(10), max_wait_seconds=2)
        self.assert_fails_at_once(saturated(10), max_wait_seconds=-1)
        self.assert_fails_at_once(saturated(30), max_wait_seconds=300)

    def test_a_slot_that_frees_in_time_is_used(self):
        limiter = saturated(0.2)
        asyncio.run(limiter.acquire())
        self.assertEqual(len(limiter.calls), 1)
        self.assertLess(time.monotonic() - limiter.calls[0], 1)

    def test_waiters_that_lose_the_next_slot_give_up(self):
        async def scenario():
            limiter = saturated(0.2)
            return await asyncio.wait_for(
                asyncio.gather(*(limiter.acquire() for _ in range(3)), return_exceptions=True), timeout=5)

        results = asyncio.run(scenario())
        self.assertEqual(results.count(None), 1)
        self.assertEqual(sum(isinstance(result, RateLimiterBusy) for result in results), 2)

    def test_the_shared_limiter_has_a_bound_below_its_window(self):
        self.assertEqual(config.nvidia_rate_limiter.max_wait_seconds, config.NVIDIA_SLOT_MAX_WAIT_SECONDS)
        self.assertLess(config.NVIDIA_SLOT_MAX_WAIT_SECONDS, 60)


class SaturatedProviderTests(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.create = self.client.chat.completions.create = AsyncMock(return_value=reply("The answer."))
        for patcher in (patch("agent.nemotron.get_async_client", return_value=self.client),
                        patch("agent.nemotron.require_nvidia_api_key", return_value="test-key"),
                        patch.object(settings, "nemotron_model", "nvidia/fast"),
                        patch.object(settings, "detailed_nemotron_model", "nvidia/detailed")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def use(self, limiter):
        """Install ``limiter`` and count how often a slot is requested."""
        spy = patch.object(limiter, "acquire", wraps=limiter.acquire)
        self.acquire = spy.start()
        self.addCleanup(spy.stop)
        patcher = patch.object(nemotron, "nvidia_rate_limiter", limiter)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_busy(self, awaitable):
        with self.assertRaises(LocalRateLimitError) as raised:
            asyncio.run(awaitable)
        self.assertEqual(raised.exception.reason, "rate_limited")
        self.create.assert_not_called()
        self.assertEqual(self.acquire.call_count, 1)
        return raised.exception

    def test_complete_fails_without_retries_or_fallback_models(self):
        self.use(saturated(30))
        self.assert_busy(nemotron.complete(MESSAGES, model="m", fallback_models=["f"], retry_attempts=3))

    def test_stream_complete_fails_without_retries(self):
        self.use(saturated(30))

        async def consume():
            return [text async for text in nemotron.stream_complete(MESSAGES, model="m", retry_attempts=3)]

        self.assert_busy(consume())

    def test_the_wait_is_limited_by_the_deadline(self):
        # The slot frees within the default wait, but too late for this edit.
        self.use(saturated(10))
        self.assert_busy(nemotron.complete(MESSAGES, model="m", timeout=300, deadline=time.monotonic() + 8))

    def test_the_wait_counts_against_the_call_timeout(self):
        self.use(saturated(0.5))
        answer = asyncio.run(nemotron.complete(MESSAGES, model="m", timeout=300, deadline=time.monotonic() + 30))
        self.assertEqual(answer, "The answer.")
        self.assertLessEqual(self.create.call_args.kwargs["timeout"], 29.6)

    def test_no_call_starts_when_the_wait_used_up_the_deadline(self):
        clock = [1000.0]

        async def slow_acquire(max_wait_seconds=None):
            clock[0] += 28

        with patch.object(nemotron, "nvidia_rate_limiter", MagicMock(acquire=slow_acquire)), \
             patch.object(nemotron, "time", MagicMock(monotonic=lambda: clock[0])), \
             self.assertRaises(LLMProviderError) as raised:
            asyncio.run(nemotron.complete(MESSAGES, model="m", timeout=300, deadline=1030.0))
        self.assertEqual(raised.exception.reason, "timeout")
        self.create.assert_not_called()

    def test_the_other_chat_model_is_not_tried(self):
        self.use(saturated(30))
        self.assert_busy(run_agent_loop(None, "r", "Where?", "ctx"))

    def test_a_streamed_answer_does_not_switch_models(self):
        self.use(saturated(30))
        received = []

        async def consume():
            async for item in stream_agent_answer("Where?", "ctx"):
                received.append(item)

        self.assert_busy(consume())
        self.assertFalse([item for item in received if isinstance(item, ModelSwitch)])

    def test_the_chat_names_the_server_limit_not_an_nvidia_status(self):
        message = describe_answer_failure(LocalRateLimitError("busy"), "fast")["message"]
        self.assertIn("This server has reached its limit", message)
        self.assertNotIn("429", message)
        refused = describe_answer_failure(LLMProviderError("x", reason="rate_limited", status=429), "fast")["message"]
        self.assertIn("HTTP 429", refused)


if __name__ == "__main__":
    unittest.main()
