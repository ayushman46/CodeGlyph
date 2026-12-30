"""The local dev server refuses requests another web page could send
(sec-config-deps-2).

With --insecure-local-auth the only check was the loopback client address,
which every request made by the developer's own browser has, whichever page
asked for it. The server now answers only to its own Host names and refuses a
browser Origin it does not know.
"""

import importlib.util
import inspect
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.trustedhost import TrustedHostMiddleware

SCRIPT = Path(__file__).resolve().parent.parent.parent / "scripts" / "dev_server.py"
spec = importlib.util.spec_from_file_location("codeglyph_dev_server", SCRIPT)
dev_server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dev_server)

ALLOWED = dev_server.allowed_local_origins("http://localhost:5173, http://127.0.0.1:5173/", 8000)


def who(client="127.0.0.1", origin=None, authorization=""):
    return dev_server.local_user_id(client, origin, authorization, default_user_id="local-dev-user", allowed_origins=ALLOWED)


class LocalAuthOriginTests(unittest.TestCase):
    def test_allowed_origins_are_the_frontend_and_the_server_itself(self):
        self.assertEqual(ALLOWED, {
            "http://localhost:5173", "http://127.0.0.1:5173", "http://127.0.0.1:8000", "http://localhost:8000",
        })

    def test_requests_without_an_origin_keep_working(self):
        # curl, scripts and test agents send no Origin.
        self.assertEqual(who(), "local-dev-user")
        self.assertEqual(who(client="::1"), "local-dev-user")
        self.assertEqual(who(authorization="Bearer anything"), "local-dev-user")
        self.assertEqual(who(authorization="Bearer local:alice"), "alice")

    def test_known_browser_origins_are_accepted(self):
        # The Vite dev server, and the built SPA served by the API itself.
        for origin in ("http://localhost:5173", "http://127.0.0.1:5173", "http://127.0.0.1:8000", "http://localhost:8000"):
            self.assertEqual(who(origin=origin, authorization="Bearer local:bob"), "bob")

    def test_another_pages_origin_is_refused(self):
        for origin in ("https://evil.example", "http://evil.example:8000", "null", "", "http://localhost:9999", "http://localhost:5173.evil.example"):
            with self.assertRaises(PermissionError, msg=origin):
                who(origin=origin)
            with self.assertRaises(PermissionError, msg=origin):
                who(origin=origin, authorization="Bearer local:alice")

    def test_non_loopback_clients_are_still_refused(self):
        for client in ("", "192.168.1.20", "10.0.0.1", "testclient"):
            with self.assertRaises(PermissionError):
                who(client=client)
            with self.assertRaises(PermissionError):
                who(client=client, origin="http://localhost:5173")

    def test_a_rebound_hostname_is_refused_by_the_host_check(self):
        probe = FastAPI()
        probe.add_middleware(TrustedHostMiddleware, allowed_hosts=dev_server.LOCAL_ALLOWED_HOSTS)

        @probe.get("/api/repos")
        def repos():
            return []

        client = TestClient(probe)
        for host in ("127.0.0.1:8000", "localhost:8000", "localhost"):
            self.assertEqual(client.get("/api/repos", headers={"Host": host}).status_code, 200, host)
        for host in ("attacker.example:8000", "attacker.example", "localhost.attacker.example:8000", "127.0.0.1.nip.io:8000"):
            self.assertEqual(client.get("/api/repos", headers={"Host": host}).status_code, 400, host)

    def test_the_server_installs_both_checks(self):
        source = inspect.getsource(dev_server.main)
        self.assertIn("app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_ALLOWED_HOSTS)", source)
        # The host check is not conditional on the insecure-auth flag.
        self.assertLess(source.index("app.add_middleware(TrustedHostMiddleware"), source.index("if args.insecure_local_auth:"))
        self.assertIn("local_user_id(", source)
        self.assertIn('request.headers.get("origin")', source)
        self.assertIn('os.environ.setdefault("EXPOSE_API_DOCS", "true")', source)


if __name__ == "__main__":
    unittest.main()
