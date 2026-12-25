"""Link tokens and OAuth codes stay out of logs whatever the path's case."""

import logging
import unittest

from api.sharing_router import RedactLinkTokens, hash_token, redact_link_tokens

TOKEN = "AbC-dEf_123456789"


class LinkRedactionCaseTests(unittest.TestCase):
    def test_token_is_redacted_in_any_case(self):
        fingerprint = f"[token:{hash_token(TOKEN)[:8]}]"
        for prefix in (
            "/invite/", "/Invite/", "/INVITE/",
            "/shared/answer/", "/Shared/Answer/", "/shared/Answer/",
            "/API/Invites/", "/Api/Shared-Answers/",
        ):
            with self.subTest(prefix=prefix):
                self.assertEqual(redact_link_tokens(prefix + TOKEN), prefix + fingerprint)
                self.assertEqual(
                    redact_link_tokens(f"{prefix}{TOKEN}/accept?x=1"),
                    f"{prefix}{fingerprint}/accept?x=1",
                )

    def test_oauth_query_is_removed_in_any_case(self):
        self.assertEqual(
            redact_link_tokens("/API/GitHub/Callback?code=secret&state=other"),
            "/API/GitHub/Callback?[redacted]",
        )

    def test_access_log_filter_redacts_mixed_case(self):
        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:1", "GET", f"/Invite/{TOKEN}", "1.1", 200), None,
        )
        self.assertTrue(RedactLinkTokens().filter(record))
        self.assertNotIn(TOKEN, record.getMessage())

    def test_other_paths_are_unchanged(self):
        for path in ("/Invited/people", "/Shared/Answers", "/Projects/Invite/abc", "/Invite/"):
            with self.subTest(path=path):
                self.assertEqual(redact_link_tokens(path), path)


if __name__ == "__main__":
    unittest.main()
