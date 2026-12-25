"""A malformed editing-ticket signature is an authorization failure, not a crash.

hmac.compare_digest raises TypeError when given a non-ASCII str. The signature
segment comes straight from the request (JSON body or X-Editing-Ticket header),
so an uncaught TypeError turned a refused ticket into a 502 with a traceback.
"""

import unittest

from agent.code_edit import (
    EditingAuthorizationError,
    create_edit_ticket,
    verify_edit_ticket,
)


class EditTicketSignatureTests(unittest.TestCase):
    secret = "s" * 40
    scope = {"user_id": "u1", "repo_name": "demo", "file_path": "src/auth.py"}

    def _ticket(self, **overrides):
        return create_edit_ticket(self.secret, ttl_seconds=60, **{**self.scope, **overrides})

    def _assert_refused(self, ticket):
        with self.assertRaises(EditingAuthorizationError):
            verify_edit_ticket(self.secret, ticket, **self.scope)

    def test_valid_ticket_still_verifies(self):
        payload = verify_edit_ticket(self.secret, self._ticket(), **self.scope)
        self.assertIsInstance(payload, dict)

    def test_non_ascii_signature_is_refused_not_a_type_error(self):
        version, body, _ = self._ticket().split(".")
        self._assert_refused(f"{version}.{body}." + "\u00e9" * 64)

    def test_non_ascii_signature_on_compressed_ticket_is_refused(self):
        paths = [f"src/some/long/package/path/with/many/nested/directories/module_{index:03d}.py" for index in range(24)]
        ticket = self._ticket(file_path=paths)
        version, body, _ = ticket.split(".")
        self.assertEqual(version, "v2")
        with self.assertRaises(EditingAuthorizationError):
            verify_edit_ticket(self.secret, f"{version}.{body}." + "\u00e9" * 64, user_id="u1", repo_name="demo", file_path=paths[0])

    def test_unencodable_signature_is_refused(self):
        version, body, _ = self._ticket().split(".")
        self._assert_refused(f"{version}.{body}.\ud800")

    def test_non_ascii_or_unencodable_body_is_refused(self):
        version, _, signature = self._ticket().split(".")
        self._assert_refused(f"{version}.\u00e9\u00e9.{signature}")
        self._assert_refused(f"{version}.\ud800.{signature}")

    def test_wrong_ascii_signature_is_still_refused(self):
        version, body, signature = self._ticket().split(".")
        flipped = ("0" if signature[0] != "0" else "1") + signature[1:]
        self._assert_refused(f"{version}.{body}.{flipped}")


if __name__ == "__main__":
    unittest.main()
