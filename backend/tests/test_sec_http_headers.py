"""Response-header hardening (sec-http-2/3/4/5, sec-config-deps-3/4).

* Strict-Transport-Security is sent on HTTPS requests only.
* /api/ responses default to Cache-Control: no-store; the commit-pinned file
  view keeps its private caching and adds Vary: Authorization.
* connect-src names the configured Supabase project instead of every
  Supabase project, and the Vercel policy no longer allows every https host.
* /api/docs and /api/openapi.json are off unless EXPOSE_API_DOCS is set.
"""

import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import main
from config import Settings, settings

BACKEND = Path(__file__).resolve().parent.parent
REPO = BACKEND.parent


def directives(policy: str) -> dict[str, list[str]]:
    parsed = {}
    for part in policy.split(";"):
        words = part.split()
        if words:
            parsed[words[0]] = words[1:]
    return parsed


class TransportSecurityTests(unittest.TestCase):
    def test_hsts_is_sent_only_when_the_request_arrived_over_https(self):
        plain = TestClient(main.app)
        self.assertNotIn("strict-transport-security", plain.get("/").headers)
        self.assertNotIn("strict-transport-security", plain.get("/api/nope").headers)
        self.assertNotIn("strict-transport-security", plain.get("/", headers={"X-Forwarded-Proto": "http"}).headers)

        # Behind the platform proxy the app itself sees plain HTTP.
        for forwarded in ("https", "HTTPS", "https, http"):
            proxied = plain.get("/", headers={"X-Forwarded-Proto": forwarded})
            self.assertEqual(proxied.headers["strict-transport-security"], "max-age=31536000")
        direct = TestClient(main.app, base_url="https://testserver").get("/")
        self.assertEqual(direct.headers["strict-transport-security"], "max-age=31536000")
        # A sibling subdomain is never pinned, and the site is not preloaded.
        self.assertNotIn("includesubdomains", direct.headers["strict-transport-security"].lower())
        self.assertNotIn("preload", direct.headers["strict-transport-security"].lower())


class ApiCachingTests(unittest.TestCase):
    def test_api_responses_default_to_no_store_and_pages_do_not(self):
        client = TestClient(main.app)
        self.assertEqual(client.get("/api/nope").headers["cache-control"], "no-store")
        refused = client.post("/api/auth/signout")
        self.assertIn(refused.status_code, {401, 403})
        self.assertEqual(refused.headers["cache-control"], "no-store")
        self.assertNotEqual(client.get("/").headers.get("cache-control"), "no-store")

    def test_a_route_that_sets_its_own_policy_keeps_it(self):
        from fastapi import FastAPI, Response

        probe = FastAPI()
        probe.middleware("http")(main.add_security_headers)

        @probe.get("/api/file")
        def pinned(response: Response):
            response.headers["Cache-Control"] = "private, max-age=3600"
            return {}

        self.assertEqual(TestClient(probe).get("/api/file").headers["cache-control"], "private, max-age=3600")

    def test_the_cacheable_file_view_varies_on_authorization(self):
        source = (BACKEND / "api" / "explore_router.py").read_text(encoding="utf-8")
        cache_at = source.index('response.headers["Cache-Control"] = "private, max-age=3600"')
        following = source[cache_at:cache_at + 500]
        self.assertIn('response.headers["Vary"] = "Authorization"', following)


class ContentSecurityPolicyTests(unittest.TestCase):
    def policy(self, supabase_url: str, vite_url: str = "") -> dict[str, list[str]]:
        with patch.object(settings, "supabase_url", supabase_url), \
             patch.dict(os.environ, {"VITE_SUPABASE_URL": vite_url}):
            return directives(TestClient(main.app).get("/").headers["content-security-policy"])

    def test_connect_src_names_the_configured_supabase_project(self):
        policy = self.policy("https://abcdefgh.supabase.co/")
        self.assertIn("https://abcdefgh.supabase.co", policy["connect-src"])
        self.assertNotIn("https://*.supabase.co", policy["connect-src"])
        # Everything else the SPA calls is still allowed.
        for source in ("'self'", "https://checkout.razorpay.com", "https://api.razorpay.com", "https://api.github.com", "https://github.com"):
            self.assertIn(source, policy["connect-src"])
        self.assertEqual(policy["object-src"], ["'none'"])
        self.assertEqual(policy["frame-ancestors"], ["'none'"])
        self.assertEqual(policy["script-src"], ["'self'", "https://checkout.razorpay.com"])

    def test_the_origin_the_spa_was_built_with_is_allowed_too(self):
        policy = self.policy("https://abcdefgh.supabase.co", "https://auth.example.com/auth/v1")
        self.assertIn("https://abcdefgh.supabase.co", policy["connect-src"])
        self.assertIn("https://auth.example.com", policy["connect-src"])
        same = self.policy("https://abcdefgh.supabase.co", "https://abcdefgh.supabase.co")
        self.assertEqual(same["connect-src"].count("https://abcdefgh.supabase.co"), 1)

    def test_missing_or_unusable_supabase_url_falls_back_to_the_wildcard(self):
        for value in ("", "   ", "not a url", "ftp://abc.supabase.co", "https://", "https://[::1", "https://a b.co; script-src *"):
            policy = self.policy(value)
            self.assertIn("https://*.supabase.co", policy["connect-src"], value)
            # A hostile value can never add a directive or a source.
            self.assertEqual(policy["script-src"], ["'self'", "https://checkout.razorpay.com"], value)
            self.assertNotIn("*", policy["connect-src"], value)

    def test_vercel_policy_allows_named_hosts_only(self):
        config = json.loads((REPO / "frontend" / "vercel.json").read_text(encoding="utf-8"))
        values = [
            header["value"]
            for block in config["headers"] for header in block["headers"]
            if header["key"] == "Content-Security-Policy"
        ]
        self.assertEqual(len(values), 1)
        vercel = directives(values[0])
        for name in ("connect-src", "frame-src", "script-src"):
            self.assertNotIn("https:", vercel[name], name)
            self.assertNotIn("*", vercel[name], name)
        self.assertEqual(vercel["object-src"], ["'none'"])
        backend = self.policy("")
        # The static site cannot know its API host, so it allows Render
        # services; apart from that it matches the policy the API serves.
        self.assertEqual(set(vercel["connect-src"]) - set(backend["connect-src"]), {"https://*.onrender.com"})
        self.assertEqual(set(backend["connect-src"]) - set(vercel["connect-src"]), set())
        for name in ("script-src", "frame-src", "img-src", "font-src", "style-src", "frame-ancestors", "base-uri", "form-action"):
            self.assertEqual(set(vercel[name]), set(backend[name]), name)
        # Google avatars are the only remote images; a bare https: would let
        # injected script send data anywhere in an image URL.
        # *.googleusercontent.com is too wide: it includes customers' VMs.
        avatars = [f"https://lh{n}.googleusercontent.com" for n in (3, 4, 5, 6)]
        for policy in (vercel, backend):
            self.assertEqual(policy["img-src"], ["'self'", "data:", *avatars])
            self.assertEqual(policy["font-src"], ["'self'", "data:"])


class VercelRoutingTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((REPO / "frontend" / "vercel.json").read_text(encoding="utf-8"))

    def test_only_page_urls_fall_back_to_the_spa(self):
        self.assertEqual(len(self.config["rewrites"]), 1)
        rewrite = self.config["rewrites"][0]
        self.assertEqual(rewrite["destination"], "/index.html")
        for path in ("/assets/x.js", "/assets/", "/api/x"):
            self.assertIsNone(re.fullmatch(rewrite["source"], path), path)
        for path in ("/", "/app/r/foo", "/invite/t", "/shared/answer/t", "/github/callback", "/docs"):
            self.assertIsNotNone(re.fullmatch(rewrite["source"], path), path)

    def test_token_pages_are_not_indexed(self):
        def robots(path):
            return [
                header["value"]
                for block in self.config["headers"] if re.fullmatch(block["source"], path)
                for header in block["headers"] if header["key"] == "X-Robots-Tag"
            ]

        for path in ("/invite/abc", "/shared/answer/abc"):
            self.assertEqual(robots(path), ["noindex, nofollow"], path)
        for path in ("/", "/pricing", "/docs"):
            self.assertEqual(robots(path), [], path)


class TokenPageIndexingTests(unittest.TestCase):
    def test_only_pages_with_a_token_in_the_url_are_noindex(self):
        client = TestClient(main.app)
        for path in ("/invite/abc", "/shared/answer/abc", "/Invite/abc"):
            self.assertEqual(client.get(path).headers.get("x-robots-tag"), "noindex, nofollow", path)
        for path in ("/", "/pricing", "/docs"):
            self.assertNotIn("x-robots-tag", client.get(path).headers, path)


class ApiDocsPolicyTests(unittest.TestCase):
    def policy(self, path: str, exposed: bool) -> dict[str, list[str]]:
        with patch.object(settings, "expose_api_docs", exposed):
            return directives(TestClient(main.app).get(path).headers["content-security-policy"])

    def test_only_the_docs_page_gets_the_docs_policy_and_only_when_enabled(self):
        docs = self.policy("/api/docs", True)
        self.assertEqual(docs["default-src"], ["'none'"])
        self.assertEqual(docs["script-src"], ["https://cdn.jsdelivr.net", "'unsafe-inline'"])
        self.assertEqual(docs["connect-src"], ["'self'"])
        self.assertEqual(docs["frame-ancestors"], ["'none'"])

        strict = ["'self'", "https://checkout.razorpay.com"]
        self.assertEqual(self.policy("/api/docs", False)["script-src"], strict)
        for path in ("/", "/docs", "/api/openapi.json", "/api/docs/x", "/api/nope"):
            self.assertEqual(self.policy(path, True)["script-src"], strict, path)

    def test_the_docs_policy_covers_everything_the_page_loads(self):
        from fastapi.openapi.docs import get_swagger_ui_html

        html = get_swagger_ui_html(openapi_url="/api/openapi.json", title="x").body.decode()
        docs = self.policy("/api/docs", True)
        sources = re.findall(r'<(script|link|img)\b[^>]*?(?:src|href)="(https://[^/"]+)', html)
        self.assertTrue(sources)
        allowed = {*docs["script-src"], *docs["style-src"], *docs["img-src"]}
        for _tag, origin in sources:
            self.assertIn(origin, allowed)


class ApiDocsExposureTests(unittest.TestCase):
    def docs_urls(self, value: str | None):
        env = {**os.environ}
        env.pop("EXPOSE_API_DOCS", None)
        if value is not None:
            env["EXPOSE_API_DOCS"] = value
        script = (
            "import main\n"
            "from fastapi.testclient import TestClient\n"
            "c = TestClient(main.app)\n"
            "print(main.app.docs_url, main.app.openapi_url, main.app.redoc_url,"
            " c.get('/api/openapi.json').status_code, c.get('/api/docs').status_code)\n"
        )
        result = subprocess.run([sys.executable, "-c", script], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        return result.stdout.strip().splitlines()[-1].split()

    def test_docs_are_off_by_default(self):
        self.assertIs(Settings.model_fields["expose_api_docs"].default, False)

    def test_docs_follow_the_setting(self):
        self.assertEqual(self.docs_urls("false"), ["None", "None", "None", "404", "404"])
        self.assertEqual(self.docs_urls("true"), ["/api/docs", "/api/openapi.json", "None", "200", "200"])

    def test_the_schema_is_still_built_in_process_when_the_routes_are_off(self):
        # Tests elsewhere call app.openapi() directly; that must keep working.
        self.assertIn("/api/github/push-pr", main.app.openapi()["paths"])


if __name__ == "__main__":
    unittest.main()
