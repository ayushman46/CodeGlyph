"""Large push bodies are only read from verified callers (sec-http-1).

/api/github/push-pr accepts about 21 MB. FastAPI buffers a body before it
resolves the authentication dependency, so anonymous callers could each make
the 512 MB instance hold several copies of 21 MB. The body-size middleware
now verifies the bearer token before reading a body above the default cap and
limits how many such bodies are in flight. Supabase is always mocked.
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import api.auth as auth
import main
from api.auth import get_current_user
from config import settings
from database import DatabaseConfigurationError

PATH = "/api/github/push-pr"
LARGE = main.DEFAULT_MAX_BODY_BYTES + 1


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
        self.addCleanup(setattr, main, "_large_bodies_in_flight", 0)

    @staticmethod
    def get_user(token):
        if token != "good-token":
            raise RuntimeError("bad jwt")
        return SimpleNamespace(user=SimpleNamespace(id="user-1"))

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
            tasks = [
                asyncio.create_task(middleware(scope_for(length=LARGE, token="good-token"), ex.receive, ex.send))
                for ex in held
            ]
            for _ in range(200):
                if len(entered) == len(held):
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(entered), len(held))
            self.assertEqual(main._large_bodies_in_flight, main.MAX_CONCURRENT_LARGE_BODIES)

            extra = Exchange()
            await middleware(scope_for(length=LARGE, token="good-token"), extra.receive, extra.send)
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
