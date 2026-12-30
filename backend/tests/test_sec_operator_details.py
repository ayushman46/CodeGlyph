"""Setup problems are explained to the operator in the log, never to users.

Regression tests for routes that returned the raw configuration error: which
credential failed, the database vendor, the schema files and the names of the
server's settings. Every status code stays what it was.
"""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

import api.auth as auth
import api.billing_router as billing
import api.github_router as github
import api.query_router as query
from config import ModelConfigurationError, settings
from database import (
    DatabaseConfigurationError,
    DatabaseStatementError,
    DatabaseUnavailableError,
    TransientDatabaseError,
)

USER = SimpleNamespace(id="user-1")
OPERATOR_WORDS = (
    "turso", "auto_migrate", "embedding_dimension", "sql", "supabase", "nvidia", "razorpay_", "github_",
    "render", ".env", "backend", "credential", "token",
)

REJECTED = "Turso rejected the database credential. Replace TURSO_AUTH_TOKEN and restart the backend."
NOT_CONFIGURED = "Turso is not configured. Set TURSO_DATABASE_URL and TURSO_AUTH_TOKEN in the backend environment."
UNAVAILABLE = "The Turso database connection is temporarily unavailable. Please retry shortly."
LOST = "Turso connection was lost while writing. Please retry shortly."
NO_KEY = "NVIDIA is not configured. Set NVIDIA_API_KEY in the project root .env file and retry."
NO_RAZORPAY = "Razorpay is not configured. Set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET on the backend."


class OperatorDetailTests(unittest.TestCase):
    def assert_plain(self, detail):
        found = [word for word in OPERATOR_WORDS if word in detail.lower()]
        self.assertEqual(found, [], detail)

    def check(self, call, status, logger_name, logged):
        """``call`` returns or raises an HTTPException; its text is safe and the cause is logged."""
        with self.assertLogs(logger_name, "WARNING") as logs:
            try:
                error = call()
            except HTTPException as raised:
                error = raised
        self.assertIsInstance(error, HTTPException)
        self.assertEqual(error.status_code, status)
        self.assert_plain(error.detail)
        self.assertIn(logged, "\n".join(logs.output))
        return error

    # ------------------------------------------------------- questions and chats

    def test_question_errors(self):
        cases = (
            (DatabaseConfigurationError(REJECTED), 503, REJECTED),
            (DatabaseConfigurationError(NOT_CONFIGURED), 503, NOT_CONFIGURED),
            (DatabaseUnavailableError(LOST), 503, LOST),
            (DatabaseUnavailableError(UNAVAILABLE), 500, UNAVAILABLE),
            (TransientDatabaseError("Turso returned HTTP 502."), 500, "Turso returned HTTP 502."),
            (DatabaseStatementError("no such table: chunks"), 500, "AUTO_MIGRATE"),
            (ModelConfigurationError(NO_KEY), 503, NO_KEY),
            (RuntimeError("boom"), 500, "boom"),
        )
        for error, status, logged in cases:
            with self.subTest(error=error):
                self.check(lambda: query._map_errors(error), status, "api.query_router", logged)

    def test_busy_and_http_errors_pass_through_unchanged(self):
        original = HTTPException(status_code=404, detail="Repository not found.")
        self.assertIs(query._map_errors(original), original)
        self.assertIs(query._conversation_http_error(original, "list conversations"), original)
        for reason in ("rate_limit", "concurrency_limit"):
            self.assertEqual(query._map_errors(RuntimeError(reason)).status_code, 429)

    def test_the_answer_stream_error_event(self):
        async def failing(*_args, **_kwargs):
            raise DatabaseConfigurationError(REJECTED)
            yield  # pragma: no cover - makes this an async generator

        async def read():
            response = await query.query_repo_stream(query.QueryRequest(question="How?", repo_name="demo"), USER)
            return "".join([part async for part in response.body_iterator])

        with patch.object(query, "assert_turso_schema", new=AsyncMock()), \
                patch.object(query, "get_turso_store", return_value=MagicMock()), \
                patch.object(query, "get_owned_repo", new=AsyncMock(return_value={"id": "r1"})), \
                patch.object(query, "_check_answerable"), \
                patch.object(query, "resolve_conversation", new=AsyncMock(return_value=None)), \
                patch.object(query, "_reserve_question", new=AsyncMock()), \
                patch.object(query, "answer_events", new=failing), \
                self.assertLogs("api.query_router", "ERROR") as logs:
            body = asyncio.run(read())
        self.assertIn("event: error", body)
        event = json.loads(body.split("event: error\ndata: ", 1)[1].split("\n", 1)[0])
        self.assertEqual(event["status"], 503)
        self.assert_plain(event["detail"])
        self.assertIn(REJECTED, "\n".join(logs.output))

    def test_conversation_errors(self):
        cases = (
            (DatabaseConfigurationError(REJECTED), 503, REJECTED),
            (DatabaseUnavailableError(UNAVAILABLE), 503, UNAVAILABLE),
            (DatabaseStatementError("no such table: messages"), 500, "AUTO_MIGRATE"),
        )
        for error, status, logged in cases:
            with self.subTest(error=error):
                self.check(
                    lambda: query._conversation_http_error(error, "list conversations"),
                    status, "api.query_router", logged,
                )

    def test_saved_proposal_errors(self):
        proposal_id = "0" * 36
        for error, status, logged in (
            (DatabaseConfigurationError(REJECTED), 503, REJECTED),
            (DatabaseUnavailableError(UNAVAILABLE), 503, UNAVAILABLE),
            (DatabaseStatementError("no such table: edit_proposals"), 500, "AUTO_MIGRATE"),
        ):
            with self.subTest(error=error), patch.object(query, "assert_turso_schema", new=AsyncMock(side_effect=error)):
                self.check(
                    lambda: asyncio.run(query.get_edit_proposal(proposal_id, USER)), status, "api.query_router", logged,
                )

    # ------------------------------------------------------------------ billing

    def test_usage_errors(self):
        for error, status, logged in (
            (DatabaseConfigurationError(REJECTED), 503, REJECTED),
            (DatabaseUnavailableError(UNAVAILABLE), 503, UNAVAILABLE),
            (DatabaseStatementError("no such table: account_entitlements"), 502, "AUTO_MIGRATE"),
        ):
            with self.subTest(error=error), patch.object(billing, "assert_turso_schema", new=AsyncMock(side_effect=error)):
                self.check(lambda: asyncio.run(billing.account_usage(USER)), status, "api.billing_router", logged)

    def billing_failure(self, call, error):
        with patch.object(billing, "assert_turso_schema", new=AsyncMock()), \
                patch.object(billing, "get_turso_store", return_value=MagicMock()), \
                patch.object(billing, "_require_credentials", side_effect=error):
            return self.check(lambda: asyncio.run(call()), 503, "api.billing_router", str(error))

    def test_payment_errors(self):
        payload = billing.VerifyPaymentRequest(
            razorpay_payment_id="pay_1", razorpay_order_id="order_1", razorpay_signature="signature",
        )
        for error in (billing.BillingConfigurationError(NO_RAZORPAY), DatabaseConfigurationError(REJECTED)):
            with self.subTest(error=error):
                self.billing_failure(lambda: billing.create_order(billing.CreateOrderRequest(), USER), error)
                # This person may have paid already: never invite a second payment.
                refused = self.billing_failure(lambda: billing.verify_payment(payload, USER), error)
                self.assertIn("Do not pay again", refused.detail)

    def test_rejected_payment_credentials(self):
        store = SimpleNamespace(fetch_one=AsyncMock(return_value=None))
        client = MagicMock()
        client.order.create.side_effect = RuntimeError("Authentication failed")
        with patch.object(billing, "assert_turso_schema", new=AsyncMock()), \
                patch.object(billing, "get_turso_store", return_value=store), \
                patch.object(billing, "_require_credentials", return_value=("key", "private-value")), \
                patch.object(billing, "get_razorpay_client", return_value=client):
            self.check(
                lambda: asyncio.run(billing.create_order(billing.CreateOrderRequest(), USER)),
                401, "api.billing_router", "rejected the configured server credentials",
            )

    # ------------------------------------------------------- GitHub and sign-in

    def test_github_errors(self):
        calls = (
            lambda: github.github_status(USER),
            lambda: github.pull_request_status(repo_name="demo", pr_number=1, current_user=USER),
        )
        for message, kind in ((REJECTED, DatabaseConfigurationError), (UNAVAILABLE, DatabaseUnavailableError)):
            for call in calls:
                with self.subTest(message=message), patch.object(github, "get_turso_store", side_effect=kind(message)):
                    self.check(lambda: asyncio.run(call()), 503, "api.github_router", message)

    def test_github_without_an_oauth_app(self):
        payload = github.CompleteGithubRequest(code="code", state="state")
        with patch.object(settings, "github_client_id", ""), patch.object(settings, "github_client_secret", ""):
            for call in (
                lambda: github.github_complete(payload, current_user=USER),
                lambda: github.github_login(redirect_to="/app", current_user=USER),
            ):
                self.check(lambda: asyncio.run(call()), 503, "api.github_router", "GITHUB_CLIENT_ID")

    def test_sign_in_check(self):
        message = "Supabase is not configured. Set SUPABASE_URL and SUPABASE_KEY in the backend environment."
        client = MagicMock()
        client.auth.get_user.side_effect = DatabaseConfigurationError(message)
        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="any-string")
        with patch.object(auth, "supabase", client):
            self.check(lambda: auth.get_current_user(credentials), 503, "api.auth", message)


if __name__ == "__main__":
    unittest.main()
