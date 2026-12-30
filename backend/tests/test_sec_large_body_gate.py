"""Large push bodies are only read from verified callers (sec-http-1).

/api/github/push-pr accepts about 21 MB. FastAPI buffers a body before it
resolves the authentication dependency, so anonymous callers could each make
the 512 MB instance hold several copies of 21 MB. The body-size middleware
now verifies the bearer token before reading a body above the default cap and
limits how many such bodies are in flight, one per account, each with a
deadline to arrive (r2-diff-backend-http-1). Supabase is always mocked.
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI, Request

import api.auth as auth
import main
from api.auth import get_current_user
from config import settings
from database import DatabaseConfigurationError

PATH = "/api/github/push-pr"
LARGE = main.DEFAULT_MAX_BODY_BYTES + 1
USERS = {"good-token": "user-1", "second-token": "user-2", "third-token": "user-3"}


def scope_for(*, length=None, token=None, path=PATH):
    headers = []
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    if token is not None:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    return {"type": "http", "method": "POST", "path": path, "headers": headers}


class Exchange:
    """One request through the middleware: records what was read and sent."""

    def __init__(self, messages=None):
        self.messages = list(messages or [{"type": "http.request", "body": b"{}", "more_body": False}])
        self.reads = 0
        self.sent = []

    async def receive(self):
        self.reads += 1
        if not self.messages:
            await asyncio.Event().wait()  # an open socket that sends nothing more
        return self.messages.pop(0)

    async def send(self, message):
        self.sent.append(message)

    @property
    def status(self):
        return self.sent[0]["status"] if self.sent else None

    def header(self, name: bytes):
        return dict(self.sent[0]["headers"]).get(name)


class LargeBodyGateTests(unittest.TestCase):
    def setUp(self):
        auth.clear_auth_cache()
        self.addCleanup(auth.clear_auth_cache)
        self.supabase = MagicMock()
        self.supabase.auth.get_user.side_effect = self.get_user
        for target in (patch.object(auth, "supabase", self.supabase), patch.object(settings, "auth_cache_seconds", 120)):
            target.start()
            self.addCleanup(target.stop)
        self.assertNotIn(get_current_user, main.app.dependency_overrides)
        self.assertEqual(main._large_bodies_in_flight, 0)
        self.assertEqual(main._large_body_user_ids, set())
        self.addCleanup(setattr, main, "_large_bodies_in_flight", 0)
        self.addCleanup(main._large_body_user_ids.clear)

    @staticmethod
    def get_user(token):
        if token not in USERS:
            raise RuntimeError("bad jwt")
        return SimpleNamespace(user=SimpleNamespace(id=USERS[token]))

    def run_one(self, scope, exchange=None, downstream=None):
        exchange = exchange or Exchange()
        downstream = downstream or AsyncMock()
        asyncio.run(main.BodySizeLimitMiddleware(downstream)(scope, exchange.receive, exchange.send))
        return exchange, downstream

    def test_anonymous_large_body_is_refused_before_it_is_read(self):
        exchange, downstream = self.run_one(scope_for(length=LARGE))
        self.assertEqual(exchange.status, 401)
        self.assertEqual(exchange.header(b"connection"), b"close")
        downstream.assert_not_awaited()
        self.assertEqual(exchange.reads, 0, "no byte of the body may be read")
        self.supabase.auth.get_user.assert_not_called()
        self.assertEqual(main._large_bodies_in_flight, 0)

    def test_non_bearer_and_invalid_tokens_are_refused_before_the_body_is_read(self):
        basic = scope_for(length=LARGE)
        basic["headers"].append((b"authorization", b"Basic Zm9vOmJhcg=="))
        for scope in (basic, scope_for(length=LARGE, token="stolen-or-made-up"), scope_for(length=LARGE, token="")):
            exchange, downstream = self.run_one(scope)
            self.assertEqual(exchange.status, 401)
            downstream.assert_not_awaited()
            self.assertEqual(exchange.reads, 0)
        self.assertEqual(main._large_bodies_in_flight, 0)

    def test_an_authentication_outage_is_reported_as_such(self):
        self.supabase.auth.get_user.side_effect = DatabaseConfigurationError("Supabase is not configured.")
        exchange, downstream = self.run_one(scope_for(length=LARGE, token="good-token"))
        self.assertEqual(exchange.status, 503)
        downstream.assert_not_awaited()

    def test_verified_large_body_reaches_the_application_and_frees_its_slot(self):
        seen = []

        async def downstream(scope, receive, send):
            seen.append(main._large_bodies_in_flight)
            await receive()

        exchange, _ = self.run_one(scope_for(length=LARGE, token="good-token"), downstream=downstream)
        self.assertEqual(seen, [1])
        self.assertEqual(exchange.reads, 1)
        self.assertEqual(main._large_bodies_in_flight, 0)
        self.supabase.auth.get_user.assert_called_once_with("good-token")

    def test_small_push_bodies_take_the_old_path_without_a_token_check(self):
        for scope in (scope_for(length=main.DEFAULT_MAX_BODY_BYTES), scope_for(length=2), scope_for()):
            exchange, downstream = self.run_one(scope)
            downstream.assert_awaited_once()
            self.assertEqual(exchange.sent, [])
        self.supabase.auth.get_user.assert_not_called()
        self.assertEqual(main._large_bodies_in_flight, 0)

    def test_other_paths_are_never_gated(self):
        # Just under the default cap on an ordinary path: straight through.
        exchange, downstream = self.run_one(scope_for(length=main.DEFAULT_MAX_BODY_BYTES, path="/api/query"))
        downstream.assert_awaited_once()
        self.supabase.auth.get_user.assert_not_called()

    def test_over_limit_bodies_are_still_refused_with_413_before_authentication(self):
        limit = main.max_body_bytes_for(PATH)
        for token in (None, "good-token"):
            exchange, downstream = self.run_one(scope_for(length=limit + 1, token=token))
            self.assertEqual(exchange.status, 413)
            downstream.assert_not_awaited()
        self.supabase.auth.get_user.assert_not_called()

    def test_a_third_concurrent_large_body_gets_503_with_retry_after(self):
        async def scenario():
            release = asyncio.Event()
            entered = []

            async def downstream(scope, receive, send):
                entered.append(1)
                await release.wait()

            middleware = main.BodySizeLimitMiddleware(downstream)
            held = [Exchange() for _ in range(main.MAX_CONCURRENT_LARGE_BODIES)]
            # One slot per account, so different users hold them.
            tasks = [
                asyncio.create_task(middleware(scope_for(length=LARGE, token=token), ex.receive, ex.send))
                for ex, token in zip(held, ["good-token", "second-token"], strict=True)
            ]
            for _ in range(200):
                if len(entered) == len(held):
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(entered), len(held))
            self.assertEqual(main._large_bodies_in_flight, main.MAX_CONCURRENT_LARGE_BODIES)

            extra = Exchange()
            await middleware(scope_for(length=LARGE, token="third-token"), extra.receive, extra.send)
            self.assertEqual(extra.status, 503)
            self.assertEqual(extra.header(b"retry-after"), b"5")
            self.assertEqual(extra.reads, 0)
            self.assertEqual(len(entered), len(held), "the refused request must not reach the application")

            # An ordinary small push is not held up by the large ones.
            small = Exchange()
            small_app = AsyncMock()
            await main.BodySizeLimitMiddleware(small_app)(scope_for(length=100), small.receive, small.send)
            small_app.assert_awaited_once()

            release.set()
            await asyncio.gather(*tasks)
            self.assertEqual(main._large_bodies_in_flight, 0)

            again = Exchange()
            await middleware(scope_for(length=LARGE, token="good-token"), again.receive, again.send)
            self.assertEqual(again.sent, [])
            self.assertEqual(main._large_bodies_in_flight, 0)

        asyncio.run(scenario())

    def test_the_slot_is_freed_when_the_application_fails(self):
        downstream = AsyncMock(side_effect=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            self.run_one(scope_for(length=LARGE, token="good-token"), downstream=downstream)
        self.assertEqual(main._large_bodies_in_flight, 0)

    def chunks(self, count):
        return [{"type": "http.request", "body": b"x" * 200_000, "more_body": index < count - 1} for index in range(count)]

    def test_anonymous_chunked_body_is_refused_when_it_crosses_the_default_cap(self):
        exchange = Exchange(self.chunks(5))
        _, downstream = self.run_one(scope_for(), exchange=exchange)
        self.assertEqual(exchange.status, 401)
        downstream.assert_not_awaited()
        # 200 kB is under the cap; the second chunk crosses it and reading stops.
        self.assertEqual(exchange.reads, 2)
        self.assertEqual(len(exchange.messages), 3)
        self.assertEqual(main._large_bodies_in_flight, 0)

    def test_verified_chunked_body_is_replayed_intact_and_frees_its_slot(self):
        seen = []

        async def downstream(scope, receive, send):
            seen.append(main._large_bodies_in_flight)
            while True:
                message = await receive()
                seen.append(len(message["body"]))
                if not message.get("more_body"):
                    break

        exchange = Exchange(self.chunks(3))
        self.run_one(scope_for(token="good-token"), exchange=exchange, downstream=downstream)
        self.assertEqual(seen, [1, 200_000, 200_000, 200_000])
        self.assertEqual(main._large_bodies_in_flight, 0)

    def test_chunked_large_bodies_count_against_the_same_limit(self):
        main._large_bodies_in_flight = main.MAX_CONCURRENT_LARGE_BODIES
        exchange = Exchange(self.chunks(3))
        _, downstream = self.run_one(scope_for(token="good-token"), exchange=exchange)
        self.assertEqual(exchange.status, 503)
        self.assertEqual(exchange.reads, 2)
        downstream.assert_not_awaited()
        # A refused request must not release a slot it never held.
        self.assertEqual(main._large_bodies_in_flight, main.MAX_CONCURRENT_LARGE_BODIES)

    def assert_no_slot_held(self):
        self.assertEqual(main._large_bodies_in_flight, 0)
        self.assertEqual(main._large_body_user_ids, set())

    def test_one_account_cannot_hold_both_slots(self):
        async def scenario():
            async def downstream(scope, receive, send):
                await receive()

            middleware = main.BodySizeLimitMiddleware(downstream)
            stalled = Exchange()
            stalled.messages = []
            task = asyncio.create_task(
                middleware(scope_for(length=LARGE, token="good-token"), stalled.receive, stalled.send)
            )
            for _ in range(200):
                if stalled.reads:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(stalled.reads, 1)

            # Refused for the same account, declared or chunked.
            second = Exchange()
            await middleware(scope_for(length=LARGE, token="good-token"), second.receive, second.send)
            self.assertEqual(second.status, 503)
            self.assertEqual(second.header(b"retry-after"), b"5")
            self.assertEqual(second.header(b"connection"), b"close")
            self.assertIn(b"your account", second.sent[1]["body"])
            self.assertEqual(second.reads, 0)
            chunked = Exchange(self.chunks(3))
            await middleware(scope_for(token="good-token"), chunked.receive, chunked.send)
            self.assertEqual(chunked.status, 503)
            self.assertEqual(chunked.reads, 2)
            # The refusals released nothing they did not hold.
            self.assertEqual(main._large_bodies_in_flight, 1)
            self.assertEqual(main._large_body_user_ids, {"user-1"})

            other = Exchange()
            await middleware(scope_for(length=LARGE, token="second-token"), other.receive, other.send)
            self.assertEqual(other.sent, [])
            self.assertEqual(other.reads, 1)

            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.assert_no_slot_held()

        asyncio.run(scenario())

    def test_a_stalled_declared_body_gets_408_and_frees_its_slot(self):
        # Through a real FastAPI route: its body parsing must not turn the
        # timeout into a 400.
        probe = FastAPI()
        handled = []

        @probe.post(PATH)
        async def push(payload: dict):
            handled.append(payload)

        for sent in ([], [{"type": "http.request", "body": b"{", "more_body": True}]):
            exchange = Exchange()
            exchange.messages = list(sent)
            scope = scope_for(length=LARGE, token="good-token")
            scope["headers"].append((b"content-type", b"application/json"))
            scope.update(query_string=b"", root_path="", scheme="http", http_version="1.1")
            with patch.object(main, "LARGE_BODY_READ_SECONDS", 0.05):
                self.run_one(scope, exchange=exchange, downstream=probe)
            self.assertEqual(exchange.status, 408)
            self.assertEqual(exchange.header(b"connection"), b"close")
            self.assert_no_slot_held()
        self.assertEqual(handled, [])

    def test_a_stalled_chunked_body_gets_408_and_frees_its_slot(self):
        exchange = Exchange(self.chunks(5)[:2])
        with patch.object(main, "LARGE_BODY_READ_SECONDS", 0.05):
            _, downstream = self.run_one(scope_for(token="good-token"), exchange=exchange)
        self.assertEqual(exchange.status, 408)
        self.assertEqual(exchange.header(b"connection"), b"close")
        downstream.assert_not_awaited()
        self.assert_no_slot_held()

    def test_a_trickled_body_does_not_extend_its_deadline(self):
        exchange = Exchange()

        async def trickle():
            exchange.reads += 1
            await asyncio.sleep(0.02)
            return {"type": "http.request", "body": b"x", "more_body": True}

        async def downstream(scope, receive, send):
            while (await receive()).get("more_body"):
                pass

        async def scenario():
            with self.assertRaises(main.HTTPException) as caught:
                await asyncio.wait_for(
                    main.BodySizeLimitMiddleware(downstream)(
                        scope_for(length=LARGE, token="good-token"), trickle, exchange.send
                    ),
                    5,
                )
            self.assertEqual(caught.exception.status_code, 408)

        with patch.object(main, "LARGE_BODY_READ_SECONDS", 0.1):
            asyncio.run(scenario())
        self.assertGreater(exchange.reads, 1)
        self.assert_no_slot_held()

    def test_slow_work_after_a_complete_body_is_not_timed_out(self):
        for scope, messages in (
            (scope_for(length=LARGE, token="good-token"), None),
            (scope_for(token="good-token"), self.chunks(3)),
        ):
            seen = []

            async def downstream(scope, receive, send):
                request = Request(scope, receive)
                await request.body()
                await asyncio.sleep(0.2)
                # The slot bounds memory, so it is held through the handler.
                seen.append(main._large_bodies_in_flight)
                # Listening for a disconnect past the deadline just waits.
                waiting = asyncio.ensure_future(receive())
                done, _ = await asyncio.wait({waiting}, timeout=0.05)
                seen.append(bool(done))
                waiting.cancel()

            with patch.object(main, "LARGE_BODY_READ_SECONDS", 0.1):
                exchange, _ = self.run_one(scope, exchange=Exchange(messages), downstream=downstream)
            self.assertEqual(seen, [1, False])
            self.assertEqual(exchange.sent, [])
            self.assert_no_slot_held()

    def test_an_installed_auth_override_stays_the_authority(self):
        # Tests and the local dev server replace authentication; the route
        # dependency then decides, and the in-flight limit still applies.
        main.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="user-1")
        self.addCleanup(main.app.dependency_overrides.pop, get_current_user, None)
        exchange, downstream = self.run_one(scope_for(length=LARGE))
        downstream.assert_awaited_once()
        self.supabase.auth.get_user.assert_not_called()
        main._large_bodies_in_flight = main.MAX_CONCURRENT_LARGE_BODIES
        exchange, downstream = self.run_one(scope_for(length=LARGE))
        self.assertEqual(exchange.status, 503)


if __name__ == "__main__":
    unittest.main()
