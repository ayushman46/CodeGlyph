"""Secure GitHub OAuth, file review, and branch/PR endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlencode, urlparse
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, field_validator

from agent.code_edit import (
    EditingAuthorizationError,
    git_blob_sha,
    hidden_character_findings,
    hidden_path_character,
    verify_edit_ticket,
)
from agent.quality import is_workflow_path
from api.auth import get_current_user
from api.repository_state import resolve_repository_access, storage_error_detail
from config import get_editing_ticket_secret, get_previous_token_encryption_keys, settings
from database import DatabaseConfigurationError, get_turso_store
from github.github_client import (
    GitHubAPIError,
    GitHubAuthRequiredError,
    GitHubConflictError,
    GitHubForkNotReadyError,
    GitHubNotFoundError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubRepositoryMovedError,
    GitHubStaleConflictError,
    check_syntax_items,
    create_branch_and_commit,
    create_branch_and_commit_files,
    exchange_code_for_token,
    fetch_raw_file,
    fork_repo,
    get_authenticated_user,
    get_authorization_url,
    get_blob_text,
    get_file_at_ref,
    get_pull_request_status,
    get_repo_details,
    is_object_sha,
    max_pr_files,
    open_pull_request,
    revoke_token,
    validate_branch_name,
    validate_file_path,
)
from github.token_crypto import (
    ENCRYPTED_PREFIXES,
    TokenCryptoError,
    assert_token_key_usable,
    decrypt_token,
    encrypt_token,
    open_stored_token,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["github"])

PR_BODY_MAX_CHARS = 20_000
# A push stops itself after the deadline, well before its claim on the
# operation can be taken over, so two requests never push one change at once.
PUSH_DEADLINE_SECONDS = 10 * 60
PUSH_LEASE = timedelta(minutes=15)
# Conventional Commits subject (same pattern the editor and commitlint use).
_CONVENTIONAL_SUBJECT = re.compile(r"^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(\([^)]+\))?!?: \S")
# GitHub's closing keywords: "Fixes #12", "Closes: #3", "resolves owner/repo#7", or with the issue's URL.
_CLOSING_KEYWORD = re.compile(
    r"(?<![\w-])(close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+"
    r"((?:[\w.-]+/[\w.-]+)?#\d+|https?://(?:www\.)?github\.com/[\w.-]+/[\w.-]+/issues/\d+)\b", re.IGNORECASE,
)
# The closing "##" is stripped in code: matching it here took cubic time on
# a line of spaces, and the pushed body is client text on the event loop.
_MARKDOWN_HEADING = re.compile(r"^\s{0,3}#{1,6}[ \t]+(\S.*)$")


class PushFileRequest(BaseModel):
    file_path: str = Field(min_length=1, max_length=500)
    # Size is enforced on the whole change in _payload_files (413), and the
    # request body itself is capped before parsing by main.py's middleware.
    new_content: str = Field(min_length=1)
    file_sha: str = Field(default="", max_length=64)
    action: Literal["modify", "create"] = "modify"


class PushPRRequest(BaseModel):
    repo_name: str = Field(min_length=1, max_length=200)
    # Legacy one-file fields remain accepted while ``files`` is the preferred
    # shape for issue fixes that require an atomic multi-file commit.
    file_path: str = Field(default="", max_length=500)
    new_content: str = Field(default="")
    files: list[PushFileRequest] = Field(default_factory=list, max_length=max_pr_files())
    branch_name: str = Field(default="", max_length=100)
    commit_message: str = Field(default="", max_length=500)
    pr_title: str = Field(default="", max_length=300)
    pr_body: str = Field(default="", max_length=PR_BODY_MAX_CHARS)
    base_sha: str = Field(default="", max_length=64)
    file_sha: str = Field(default="", max_length=64)
    idempotency_key: str = Field(default="", max_length=100)
    edit_ticket: str = Field(default="", min_length=1, max_length=2000)
    # The stored proposal this push comes from: its repository conventions
    # (PR template, commit style, DCO) are checked against the final PR.
    proposal_id: str = Field(default="", max_length=36, pattern=r"^(?:[0-9a-fA-F-]{36})?$")
    # Push even though the push-time syntax check failed (the user saw it).
    acknowledge_quality: bool = False

    @field_validator("proposal_id", mode="before")
    @classmethod
    def _optional_proposal_id(cls, value: Any) -> Any:
        return "" if value is None else value


class CompleteGithubRequest(BaseModel):
    code: str = Field(min_length=1, max_length=2048)
    state: str = Field(min_length=1, max_length=512)


def _timestamp() -> str:
    return datetime.now(UTC).isoformat()


def _github_http_error(error: GitHubAPIError) -> HTTPException:
    """Map a GitHub client error to the HTTP status the review UI acts on.

    Only an expired/revoked token is a 401 (the UI then asks to reconnect).
    Rate limits are 429, organization/permission refusals 403 with an
    ``X-Error-Code`` header so they are not mistaken for an editing-ticket
    refusal, and a fork that GitHub is still creating is a retryable 503.
    """
    if isinstance(error, GitHubAuthRequiredError):
        return HTTPException(status_code=401, detail=str(error))
    if isinstance(error, GitHubRateLimitError):
        retry_after = str(max(1, int(error.retry_after or 60)))
        return HTTPException(status_code=429, detail=str(error), headers={"Retry-After": retry_after, "X-Error-Code": "github_rate_limit"})
    if isinstance(error, GitHubPermissionError):
        return HTTPException(status_code=403, detail=str(error), headers={"X-Error-Code": "github_permission"})
    if isinstance(error, GitHubForkNotReadyError):
        return HTTPException(status_code=503, detail=str(error), headers={"Retry-After": "30", "X-Error-Code": "github_fork_not_ready"})
    if isinstance(error, GitHubStaleConflictError):
        return HTTPException(status_code=409, detail=str(error), headers={"X-Error-Code": "stale_conflict"})
    if isinstance(error, GitHubConflictError):
        return HTTPException(status_code=409, detail=str(error))
    if isinstance(error, GitHubRepositoryMovedError):
        return HTTPException(status_code=404, detail=str(error), headers={"X-Error-Code": "github_repository_moved"})
    if isinstance(error, GitHubNotFoundError):
        return HTTPException(status_code=404, detail=str(error), headers={"X-Error-Code": "github_not_found"})
    return HTTPException(status_code=400, detail=str(error))


def _payload_files(payload: PushPRRequest) -> list[dict[str, str]]:
    """Normalize legacy and multi-file payloads before authorization/work."""
    raw_files = payload.files or []
    if raw_files:
        files = [
            {
                "file_path": validate_file_path(item.file_path),
                "new_content": item.new_content,
                "expected_file_sha": item.file_sha.strip(),
                "action": item.action,
            }
            for item in raw_files
        ]
    else:
        if not payload.file_path.strip() or not payload.new_content:
            raise HTTPException(status_code=422, detail="A file path and complete replacement content are required.")
        files = [{
            "file_path": validate_file_path(payload.file_path),
            "new_content": payload.new_content,
            "expected_file_sha": payload.file_sha.strip(),
            "action": "modify",
        }]
    if len({item["file_path"] for item in files}) != len(files):
        raise HTTPException(status_code=422, detail="The same file cannot be submitted twice.")
    for item in files:
        hidden = hidden_path_character(item["file_path"], created=item["action"] == "create")
        if hidden:
            raise HTTPException(status_code=422, detail=f"A file path contains the hidden character {hidden}, so it can display as a different path.")
    # A modified file must carry the reviewed blob SHA so a concurrent upstream
    # change is detected; a new file has no prior revision.
    if any(item["action"] == "modify" and not item["expected_file_sha"] for item in files):
        raise HTTPException(status_code=409, detail="Refresh every current file before pushing so concurrent edits cannot be overwritten.")
    total_bytes = sum(len(item["new_content"].encode("utf-8")) for item in files)
    if total_bytes > max(1, settings.max_github_change_bytes):
        raise HTTPException(status_code=413, detail="The proposed changes are too large to review in the browser.")
    return files


# ------------------------------------------------------- push-time quality


async def _push_quality(token: str, owner: str, repo: str, files: list[dict[str, str]]) -> dict[str, Any]:
    """Check every pushed file before anything is written to GitHub.

    A modified file that fails is re-checked against its reviewed revision
    (read by blob SHA) so a file that already failed to parse before the
    change, with no new errors, only warns. A file that adds hidden
    characters (compared with the same revision) fails too. Returns the
    response's ``quality`` block without ``acknowledged``.
    """
    results = await check_syntax_items([{"file_path": item["file_path"], "after": item["new_content"]} for item in files])
    baseline = []
    # Without a readable reviewed revision, every hidden character counts as added.
    hidden = {item["file_path"]: hidden_character_findings("", item["new_content"]) for item in files}
    for item in files:
        syntax_failed = results[item["file_path"]]["status"] == "fail"
        if not (syntax_failed or hidden[item["file_path"]]) or item["action"] != "modify" or not is_object_sha(item["expected_file_sha"]):
            continue
        try:
            before = await get_blob_text(token, owner, repo, item["expected_file_sha"], settings.github_editor_max_bytes)
        except (GitHubAuthRequiredError, GitHubRateLimitError, GitHubRepositoryMovedError):
            raise
        except GitHubAPIError as error:
            logger.info("Reviewed revision of %s unavailable for the check baseline: %s", item["file_path"], type(error).__name__)
            continue
        if hidden[item["file_path"]]:
            hidden[item["file_path"]] = hidden_character_findings(before, item["new_content"])
        if syntax_failed:
            baseline.append({"file_path": item["file_path"], "after": item["new_content"], "before": before})
    if baseline:
        results.update(await check_syntax_items(baseline))
    checked = []
    for item in files:
        entry = {"file_path": item["file_path"], **results[item["file_path"]]}
        found = hidden[item["file_path"]]
        if found:
            syntax_errors = (entry.get("errors") or [{"line": None, "column": None, "message": entry.get("detail") or "Syntax error"}]) if entry["status"] == "fail" else []
            entry.update({
                "causes": (["syntax"] if entry["status"] == "fail" else []) + ["hidden_characters"],
                "status": "fail", "errors": [*found, *syntax_errors], "detail": found[0]["message"],
            })
        checked.append(entry)
    statuses = {entry["status"] for entry in checked}
    return {"status": "fail" if "fail" in statuses else "warn" if "warn" in statuses else "pass", "files": checked}


def _quality_failed_error(quality: dict[str, Any]) -> HTTPException:
    failing = [entry for entry in quality["files"] if entry["status"] == "fail"]
    locations = []
    for entry in failing:
        errors = entry.get("errors") or [{"line": None, "column": None, "message": entry.get("detail") or "Syntax error"}]
        for error in errors:
            locations.append({"file_path": entry["file_path"], "line": error.get("line"), "column": error.get("column"), "message": error.get("message")})
    count = len(failing)
    causes = {cause for entry in failing for cause in entry.get("causes") or ["syntax"]}
    plural = count != 1
    if causes == {"syntax"}:
        problem = f"{'have' if plural else 'has'} syntax errors"
    elif causes == {"hidden_characters"}:
        problem = f"{'add' if plural else 'adds'} hidden characters"
    else:
        problem = "failed the checks (syntax errors and hidden characters)"
    message = (
        f"{count} file{'s' if plural else ''} {problem}, so nothing was pushed. "
        "Fix the change, or confirm that you want to push it anyway."
    )
    return HTTPException(
        status_code=422,
        detail={"message": message, "files": locations[:50]},
        headers={"X-Error-Code": "quality_failed"},
    )


# ------------------------------------------------- repository conventions


async def _stored_proposal(store, proposal_id: str, user_id: str, repo_id: str) -> dict[str, Any]:
    """The user's stored proposal for this repository, or {} (best effort)."""
    if not proposal_id:
        return {}
    try:
        row = await store.fetch_one(
            "SELECT payload_json FROM edit_proposals WHERE id = ? AND user_id = ? AND repo_id = ?",
            [proposal_id, user_id, repo_id],
        )
        proposal = json.loads(row["payload_json"]) if row else {}
    except Exception:
        logger.warning("Could not load the stored proposal for its conventions", exc_info=True)
        return {}
    return proposal if isinstance(proposal, dict) else {}


def _headings(markdown: str) -> dict[str, str]:
    """Markdown headings outside code fences: {normalised key: heading text}."""
    found: dict[str, str] = {}
    in_fence = False
    for line in (markdown or "").splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        match = None if in_fence else _MARKDOWN_HEADING.match(line)
        if match:
            text = re.sub(r"\s+", " ", match.group(1).rstrip().rstrip("#").rstrip())
            if text:
                found.setdefault(text.lower(), text)
    return found


def _commit_style_reason(conventions: dict[str, Any]) -> str:
    source = str(conventions.get("commit_style_source") or "").strip()
    recent = re.search(r"(\d+)\s+of\s+(?:the\s+last\s+)?(\d+)", source)
    if recent and "commit" in source.lower():
        return f"which {recent.group(1)} of the last {recent.group(2)} commits use"
    return f"which this repository uses ({source})" if source else "which this repository uses"


def _pr_conventions(
    conventions: dict[str, Any], *, title: str, body: str, commit_message: str, generated_body: str,
) -> tuple[str, list[dict[str, str]], list[str]]:
    """Check the final PR against the repository's conventions.

    Returns ``(commit_message, conventions_applied, convention_warnings)``.
    The title and body the user approved are never rewritten. Only the
    commit subject may change: when the repository uses Conventional Commits,
    the commit message does not and the title does, the title becomes the
    commit subject (commitlint checks commits, not just the PR title).
    """
    applied: list[dict[str, str]] = []
    warnings: list[str] = []
    template = str(conventions.get("pr_template_path") or "").strip()
    if template:
        expected = _headings(generated_body)
        present = _headings(body)
        missing = [text for key, text in expected.items() if key not in present]
        if expected and not missing:
            applied.append({"id": "pull_request_template", "detail": f"The description keeps the sections of {template}."})
        elif expected:
            shown = ", ".join(f'"{heading}"' for heading in missing[:3]) + (" and more" if len(missing) > 3 else "")
            warnings.append(f"The description no longer has the {shown} section{'s' if len(missing) != 1 else ''} of the repository's pull request template ({template}).")
    if conventions.get("commit_style") == "conventional":
        if _CONVENTIONAL_SUBJECT.match(title):
            source = str(conventions.get("commit_style_source") or "").strip()
            applied.append({"id": "conventional_commits", "detail": "The title follows Conventional Commits" + (f" ({source})." if source else ".")})
            subject, _, rest = commit_message.partition("\n")
            if not _CONVENTIONAL_SUBJECT.match(subject.strip()):
                commit_message = title.strip() + (("\n" + rest) if rest.strip() else "")
                applied.append({"id": "commit_subject_from_title", "detail": "The commit subject uses the PR title so commit checks see a Conventional Commits message."})
        else:
            warnings.append(f"Title does not follow Conventional Commits, {_commit_style_reason(conventions)}; a title check may fail.")
    closing: dict[str, str] = {}
    for match in _CLOSING_KEYWORD.finditer(body or ""):
        closing.setdefault(match.group(2).lower(), f"\"{match.group(1)} {match.group(2)}\"")
    if closing:
        listed = list(closing.values())
        shown = ", ".join(listed[:20]) + (f" and {len(listed) - 20} more" if len(listed) > 20 else "")
        applied.append({"id": "closing_keyword", "detail": f"The description says {shown}, so merging closes {'that issue' if len(listed) == 1 else 'those issues'}."})
    if conventions.get("dco_required") and "signed-off-by:" not in commit_message.lower():
        warnings.append("DCO sign-off required; GitHub's DCO check may fail because the commit has no Signed-off-by line.")
    return commit_message, applied, warnings


def _safe_redirect(value: str) -> str:
    candidate = value.strip()
    parsed = urlparse(candidate)
    # OAuth callback only needs to return to a known SPA route. Never persist
    # an arbitrary absolute URL or protocol-relative redirect.
    if parsed.scheme or parsed.netloc or "\\" in candidate or "\x00" in candidate or not candidate.startswith("/") or candidate.startswith("//"):
        return "/app"
    path = candidate.split("?", 1)[0]
    if path not in {"/", "/app", "/account", "/pricing"}:
        return "/app"
    return candidate


def _github_callback_uri(request: Request = None) -> str:
    """Return one stable callback URI for authorization and token exchange.

    A configured URI always wins. Render's ``RENDER_EXTERNAL_URL`` is the
    trusted deployment URL and avoids accidentally sending ``localhost`` from
    a production service when the optional variable was omitted. The request
    URL is used only for local development; production redirects are never
    built from an arbitrary Host header.
    """
    configured = settings.github_redirect_uri.strip().rstrip("/")
    if configured:
        configured_parts = urlparse(configured)
        request_host = (request.url.hostname or "").lower() if request is not None else ""
        configured_host = (configured_parts.hostname or "").lower()
        # A localhost value copied from a developer .env must never be sent
        # by the public Render service. Prefer Render's canonical URL in that
        # one misconfiguration case; all other explicit values remain exact.
        configured_is_local = configured_host in {"localhost", "127.0.0.1", "::1"}
        request_is_public = bool(request_host and request_host not in {"localhost", "127.0.0.1", "::1"})
        if not (configured_is_local and request_is_public):
            return configured
    external = settings.render_external_url.strip().rstrip("/")
    if external:
        parsed = urlparse(external)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return f"{external}/api/github/callback"
    if request is not None:
        host = (request.url.hostname or "").lower()
        if host in {"localhost", "127.0.0.1", "::1"}:
            return f"{request.url.scheme}://{request.url.netloc}/api/github/callback"
    return "http://localhost:8000/api/github/callback"


def _parse_github_url(url: str) -> tuple[str, str]:
    parsed = urlparse(url.strip().rstrip("/"))
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com" or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("The indexed repository is not a valid GitHub URL.")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 2:
        raise ValueError("The indexed repository is not a valid GitHub URL.")
    return parts[0], parts[1][:-4] if parts[1].endswith(".git") else parts[1]


async def _ensure_github_table(store) -> None:
    """Compatibility bootstrap for local tests/old databases; production uses migrations."""
    await store.execute("""
        CREATE TABLE IF NOT EXISTS user_github_tokens (
          user_id TEXT PRIMARY KEY, github_user_id TEXT, github_username TEXT NOT NULL,
          access_token TEXT NOT NULL, scope TEXT NOT NULL, updated_at TEXT NOT NULL
        )
    """)
    await store.execute("""
        CREATE TABLE IF NOT EXISTS github_oauth_states (
          state_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, redirect_to TEXT NOT NULL,
          expires_at TEXT NOT NULL, used_at TEXT
        )
    """)
    await store.execute("""
        CREATE TABLE IF NOT EXISTS github_change_operations (
          operation_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, repo_name TEXT NOT NULL,
          file_path TEXT NOT NULL, content_hash TEXT NOT NULL,
          status TEXT NOT NULL CHECK (status IN ('processing', 'completed', 'failed')),
          result_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )
    """)


def _token_key() -> str:
    key = settings.github_token_encryption_key.strip()
    if not key:
        raise TokenCryptoError("GitHub token encryption is not configured on the server.")
    return key


async def _load_token(store, user_id: str) -> tuple[str, str]:
    row = await store.fetch_one("SELECT access_token, github_username FROM user_github_tokens WHERE user_id = ?", [user_id])
    if not row:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="GitHub account not connected. Please connect GitHub before pushing changes.")
    value = str(row.get("access_token") or "")
    try:
        token, needs_rewrite = open_stored_token(
            value, _token_key(), user_id=user_id, previous_keys=get_previous_token_encryption_keys()
        )
    except TokenCryptoError as error:
        # A one-time compatibility path upgrades rows created by the previous
        # release. The plaintext value is never returned or logged.
        if value.startswith(ENCRYPTED_PREFIXES):
            raise HTTPException(status_code=401, detail="GitHub connection needs to be refreshed. Please reconnect GitHub.") from error
        try:
            token = value
            encrypted = encrypt_token(token, _token_key(), user_id=user_id)
            # Only replace the value that was read: a reconnect may have stored
            # a newer token in the meantime.
            await store.execute(
                "UPDATE user_github_tokens SET access_token = ?, updated_at = ? WHERE user_id = ? AND access_token = ?",
                [encrypted, _timestamp(), user_id, value],
            )
        except TokenCryptoError:
            raise _token_storage_unavailable(GITHUB_UNAVAILABLE) from error
    else:
        if needs_rewrite:
            await _rewrite_stored_token(store, user_id, value, token)
    return token, str(row.get("github_username") or "github_user")


async def _rewrite_stored_token(store, user_id: str, value: str, token: str) -> None:
    """Move a row to the current key and format. Best-effort: the token already works."""
    try:
        # Only replace the value that was read: a reconnect may have stored a
        # newer token in the meantime.
        await store.execute(
            "UPDATE user_github_tokens SET access_token = ?, updated_at = ? WHERE user_id = ? AND access_token = ?",
            [encrypt_token(token, _token_key(), user_id=user_id), _timestamp(), user_id, value],
        )
    except Exception as error:
        logger.warning("Could not re-encrypt a stored GitHub token: %s", type(error).__name__)


async def _stored_token_for_revocation(store, user_id: str) -> str:
    """The user's stored GitHub token in plaintext, or '' when unavailable.

    Read-only and never raising: unlike ``_load_token`` it neither rewrites the
    row nor answers with an HTTP error, so it is safe on the disconnect path.
    """
    try:
        row = await store.fetch_one("SELECT access_token FROM user_github_tokens WHERE user_id = ?", [user_id])
        value = str((row or {}).get("access_token") or "")
        if not value:
            return ""
        try:
            return decrypt_token(value, _token_key(), user_id=user_id, previous_keys=get_previous_token_encryption_keys())
        except Exception:
            # Rows from before encryption hold the token itself; an encrypted
            # row that does not decrypt is unusable ciphertext.
            return "" if value.startswith(ENCRYPTED_PREFIXES) else value
    except Exception as error:
        logger.warning("Could not read the stored GitHub token for revocation: %s", type(error).__name__)
        return ""


async def _revoke_at_github(access_token: str) -> bool:
    """Ask GitHub to revoke a token. Best-effort: never raises, never blocks a caller's own work."""
    if not access_token or not settings.github_client_id.strip() or not settings.github_client_secret.strip():
        return False
    try:
        return bool(await revoke_token(settings.github_client_id, settings.github_client_secret, access_token))
    except Exception as error:
        logger.warning("GitHub token revocation failed: %s", type(error).__name__)
        return False


async def _consume_state(store, state: str) -> dict[str, Any] | None:
    """Consume an unexpired state regardless of user (legacy helper)."""
    state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
    now = _timestamp()
    row = await store.fetch_one("SELECT user_id, redirect_to FROM github_oauth_states WHERE state_hash = ? AND used_at IS NULL AND expires_at > ?", [state_hash, now])
    if not row:
        return None
    claimed = await store.execute("UPDATE github_oauth_states SET used_at = ? WHERE state_hash = ? AND used_at IS NULL AND expires_at > ?", [now, state_hash, now])
    if not claimed.rows_affected:
        return None
    return row


@router.get("/github/status")
async def github_status(current_user=Depends(get_current_user)):
    try:
        store = get_turso_store()
        await _ensure_github_table(store)
        row = await store.fetch_one("SELECT github_username, updated_at FROM user_github_tokens WHERE user_id = ?", [current_user.id])
        if not row:
            return {"connected": False, "github_username": None}
        return {"connected": True, "github_username": row.get("github_username"), "updated_at": row.get("updated_at")}
    except HTTPException:
        raise
    except DatabaseConfigurationError as error:
        detail = storage_error_detail(error, "check your GitHub connection", logger)
        raise HTTPException(status_code=503, detail=detail) from error
    except Exception as error:
        logger.exception("Error checking GitHub status")
        raise HTTPException(status_code=500, detail="Could not check GitHub status.") from error


@router.get("/github/login")
async def github_login(request: Request = None, redirect_to: str = Query(default="/app"), current_user=Depends(get_current_user)):
    if not settings.github_client_id.strip() or not settings.github_client_secret.strip():
        logger.error("GitHub sign-in is unavailable: set GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET")
        raise HTTPException(status_code=503, detail="GitHub integration is not configured on the server.")
    redirect_uri = _github_callback_uri(request)
    clean_redirect = _safe_redirect(redirect_to)
    state = secrets.token_urlsafe(32)
    store = get_turso_store()
    await _ensure_github_table(store)
    expires = (datetime.now(UTC) + timedelta(seconds=max(60, settings.github_oauth_state_ttl_seconds))).isoformat()
    await store.execute("DELETE FROM github_oauth_states WHERE expires_at <= ?", [_timestamp()])
    await store.execute("INSERT INTO github_oauth_states (state_hash, user_id, redirect_to, expires_at) VALUES (?, ?, ?, ?)", [hashlib.sha256(state.encode()).hexdigest(), current_user.id, clean_redirect, expires])
    return {"authorization_url": get_authorization_url(settings.github_client_id, redirect_uri, state)}


def _frontend_origin() -> str:
    """The SPA origin that receives OAuth results (never a request header).

    Render must set GITHUB_FRONTEND_ORIGIN for a split Vercel/Render
    deployment. The trusted Render service URL is a safe fallback when the
    frontend and backend are served together.
    """
    target_origin = settings.github_frontend_origin.strip()
    if not target_origin:
        external = settings.render_external_url.strip().rstrip("/")
        parsed_external = urlparse(external)
        if external and parsed_external.scheme in {"http", "https"} and parsed_external.netloc:
            target_origin = external
        else:
            target_origin = settings.cors_origins.split(",")[0].strip() or "http://localhost:5173"
    return target_origin.rstrip("/")


@router.get("/github/callback", include_in_schema=False)
async def github_callback(request: Request = None, code: str = "", state: str = "", error: str = ""):
    """Hand GitHub's authorization response to the SPA; never link a token here.

    This endpoint is unauthenticated (GitHub redirects the browser to it),
    so it cannot know which application user is present. Linking the token
    here let anyone who started a flow attach a victim's GitHub token to the
    attacker's account (OAuth login CSRF). The code and state are passed in
    the URL fragment (never sent to a server or in a Referer) to the SPA's
    /github/callback page, which completes the connection with its own
    bearer token through POST /api/github/complete; that endpoint requires the
    signed-in user to be the user who started the flow. Works across split
    origins without third-party cookies.
    """
    target = f"{_frontend_origin()}/github/callback"
    if error:
        fragment = urlencode({"error": "GitHub authorization was cancelled."})
    elif not code or not state or len(code) > 2048 or len(state) > 512:
        fragment = urlencode({"error": "The authorization response was incomplete."})
    else:
        fragment = urlencode({"code": code, "state": state})
    response = RedirectResponse(f"{target}#{fragment}", status_code=303)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


async def _claim_state_for_user(store, state: str, user_id: str) -> dict[str, Any] | None:
    """Consume an unexpired state only when it belongs to ``user_id``."""
    state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
    now = _timestamp()
    row = await store.fetch_one(
        "SELECT user_id, redirect_to FROM github_oauth_states WHERE state_hash = ? AND used_at IS NULL AND expires_at > ?",
        [state_hash, now],
    )
    if not row:
        return None
    if str(row.get("user_id")) != str(user_id):
        raise HTTPException(
            status_code=403,
            detail="This GitHub authorization was started from a different account. Start the GitHub connection again from your own review window.",
        )
    claimed = await store.execute(
        "UPDATE github_oauth_states SET used_at = ? WHERE state_hash = ? AND user_id = ? AND used_at IS NULL AND expires_at > ?",
        [now, state_hash, str(user_id), now],
    )
    if not claimed.rows_affected:
        return None
    return row


GITHUB_UNAVAILABLE = "The GitHub connection is unavailable right now. Please try again later."


def _token_storage_unavailable(
    detail: str = "Connecting GitHub is not available right now. Please try again later.",
) -> HTTPException:
    """Log which variable to fix; users only learn that GitHub is unavailable."""
    logger.error("GitHub tokens cannot be encrypted: GITHUB_TOKEN_ENCRYPTION_KEY is missing or too short")
    return HTTPException(status_code=503, detail=detail)


@router.post("/github/complete")
async def github_complete(payload: CompleteGithubRequest, request: Request = None, current_user=Depends(get_current_user)):
    """Finish the OAuth flow for the signed-in user who started it."""
    if not settings.github_client_id.strip() or not settings.github_client_secret.strip():
        logger.error("GitHub sign-in is unavailable: set GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET")
        raise HTTPException(status_code=503, detail="GitHub integration is not configured on the server.")
    # Check the key before using the one-time state or asking GitHub for a
    # token that could not be stored.
    try:
        assert_token_key_usable(_token_key())
    except TokenCryptoError as error:
        raise _token_storage_unavailable() from error
    store = get_turso_store()
    await _ensure_github_table(store)
    state_row = await _claim_state_for_user(store, payload.state, current_user.id)
    if not state_row:
        raise HTTPException(status_code=400, detail="The GitHub authorization expired or was already used. Start the GitHub connection again.")
    access_token = ""
    previous_token = ""
    try:
        token_data = await exchange_code_for_token(settings.github_client_id, settings.github_client_secret, payload.code, _github_callback_uri(request))
        access_token = str(token_data["access_token"])
        previous_token = await _stored_token_for_revocation(store, current_user.id)
        profile = await get_authenticated_user(access_token)
        username = str(profile.get("login") or "github_user")[:100]
        encrypted = encrypt_token(access_token, _token_key(), user_id=current_user.id)
        await store.execute(
            "INSERT INTO user_github_tokens (user_id, github_user_id, github_username, access_token, scope, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET github_user_id = excluded.github_user_id, github_username = excluded.github_username, "
            "access_token = excluded.access_token, scope = excluded.scope, updated_at = excluded.updated_at",
            [current_user.id, str(profile.get("id") or ""), username, encrypted, str(token_data.get("scope") or "public_repo"), _timestamp()],
        )
    except Exception as error:
        # The new token was not stored, so nothing here could revoke it later.
        # GitHub may hand back the token already stored: keep that one working.
        if access_token and access_token != previous_token:
            await _revoke_at_github(access_token)
        if isinstance(error, TokenCryptoError):
            raise _token_storage_unavailable() from error
        if isinstance(error, GitHubAPIError):
            logger.warning(
                "GitHub connection failed: %s. If this repeats, check GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET and GITHUB_REDIRECT_URI.",
                type(error).__name__,
            )
            raise HTTPException(
                status_code=400,
                detail="GitHub did not complete the authorization. Start the GitHub connection again.",
            ) from error
        logger.error("Could not store the GitHub connection: %s", type(error).__name__)
        raise HTTPException(status_code=500, detail="Could not connect GitHub. Please try again.") from error
    # The replaced token must stop working at GitHub too. GitHub may hand
    # back the same token on a re-authorization: never revoke that one.
    if previous_token and previous_token != access_token:
        await _revoke_at_github(previous_token)
    return {"connected": True, "github_username": username, "redirect_to": state_row.get("redirect_to") or "/app"}


@router.post("/github/disconnect")
async def github_disconnect(current_user=Depends(get_current_user)):
    try:
        store = get_turso_store()
        await _ensure_github_table(store)
        # Revoke at GitHub first (the token is gone after the delete), but
        # best-effort: no GitHub or decryption failure may keep the row.
        await _revoke_at_github(await _stored_token_for_revocation(store, current_user.id))
        await store.execute("DELETE FROM user_github_tokens WHERE user_id = ?", [current_user.id])
        return {"disconnected": True}
    except Exception as error:
        logger.exception("Error disconnecting GitHub")
        raise HTTPException(status_code=500, detail="Could not disconnect GitHub.") from error


@router.get("/github/file")
async def github_file(
    repo_name: str = Query(min_length=1, max_length=200),
    file_path: str = Query(min_length=1, max_length=500),
    edit_ticket: str = Header(default="", alias="X-Editing-Ticket", max_length=2000),
    current_user=Depends(get_current_user),
):
    try:
        path = validate_file_path(file_path)
        verify_edit_ticket(
            get_editing_ticket_secret(),
            edit_ticket,
            user_id=current_user.id,
            repo_name=repo_name,
            file_path=path,
        )
        store = get_turso_store()
        await _ensure_github_table(store)
        token: str | None = None
        try:
            token, _ = await _load_token(store, current_user.id)
        except HTTPException as error:
            # Reviewing a public file does not require a GitHub connection;
            # only creating the branch and pull request does.
            if error.status_code != 401:
                raise
        repo = await resolve_repository_access(store, current_user.id, repo_name, permission="edit")
        owner, name = _parse_github_url(str(repo["github_url"]))
        if not token:
            data = await fetch_raw_file(owner, name, path, ref="HEAD", max_bytes=settings.github_editor_max_bytes)
            if data is None:
                raise HTTPException(status_code=404, detail="That file does not exist on the default branch.")
            try:
                content = data.decode("utf-8")
            except UnicodeDecodeError as error:
                raise HTTPException(status_code=400, detail="That file is not UTF-8 text and cannot be edited here.") from error
            return {"path": path, "content": content, "sha": git_blob_sha(data), "size": len(data), "base_sha": "", "source": "raw"}
        # Reading an already-public repository may still be blocked by an
        # organization's OAuth-app policy. The GitHub client may retry these
        # read-only calls anonymously; commits and PRs remain token-gated.
        metadata = await get_repo_details(token, owner, name, allow_public_fallback=True)
        result = await get_file_at_ref(
            token,
            owner,
            name,
            path,
            str(metadata.get("default_branch") or "main"),
            max_content_bytes=settings.github_editor_max_bytes,
            allow_public_fallback=True,
        )
        return {"path": result["path"], "content": result["content"], "sha": result["sha"], "size": result["size"], "base_sha": ""}
    except HTTPException:
        raise
    except GitHubAPIError as error:
        raise _github_http_error(error) from error
    except EditingAuthorizationError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except Exception as error:
        logger.exception("Could not read GitHub file")
        raise HTTPException(status_code=502, detail="Could not load the current GitHub file.") from error


def _push_in_progress() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail="This change is already being pushed. Wait for the existing pull request.",
        headers={"X-Error-Code": "push_in_progress"},
    )


async def _write_operation(store, sql: str, args: list[Any]):
    """A repeatable github_change_operations write, with bounded retries."""
    return await getattr(store, "execute_idempotent", store.execute)(sql, args)


async def _mark_push_failed(store, operation_id: str | None, claimed_at: str) -> None:
    """Release this request's claim so a retry can resume. Never raises."""
    if store is None or not operation_id:
        return
    try:
        await _write_operation(
            store,
            "UPDATE github_change_operations SET status = 'failed', updated_at = ? "
            "WHERE operation_id = ? AND status = 'processing' AND updated_at = ?",
            [_timestamp(), operation_id, claimed_at],
        )
    except Exception:
        logger.warning("Could not mark GitHub change operation failed", exc_info=True)


@router.post("/github/push-pr")
async def push_pr(payload: PushPRRequest, current_user=Depends(get_current_user)):
    store = None
    operation_id = None
    # ``updated_at`` of the row while this request holds the operation. Every
    # later write requires it, so a request that lost its claim changes nothing.
    claimed_at = ""
    try:
        store = get_turso_store()
        await _ensure_github_table(store)
        token, username = await _load_token(store, current_user.id)
        # Authenticate the account before validating the complete replacement
        # payload, preserving the endpoint's auth boundary for malformed or
        # incomplete requests.
        files = _payload_files(payload)
        # GitHub refuses workflow files from a connection without its
        # "workflow" scope, which CodeGlyph never asks for: say so before
        # anything is claimed, forked or written.
        workflows = [item["file_path"] for item in files if is_workflow_path(item["file_path"])]
        if workflows:
            raise HTTPException(status_code=422, detail=(
                f"CodeGlyph's GitHub connection cannot change GitHub Actions workflow files ({', '.join(workflows[:3])}), so nothing "
                "was pushed. Download the patch and commit it yourself."
            ))
        file_paths = [item["file_path"] for item in files]
        file_key = ",".join(file_paths)
        # Validate before any GitHub call: an invalid name used to be rejected
        # only after the user's account had already been given a new fork.
        target_branch = validate_branch_name(
            payload.branch_name.strip(), require_prefix=True,
        ) if payload.branch_name.strip() else ""
        repo_row = await resolve_repository_access(store, current_user.id, payload.repo_name, permission="edit")
        try:
            for file_path in file_paths:
                verify_edit_ticket(
                    get_editing_ticket_secret(),
                    payload.edit_ticket,
                    user_id=current_user.id,
                    repo_name=payload.repo_name,
                    file_path=file_path,
                )
        except EditingAuthorizationError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        request_key = payload.idempotency_key.strip() or uuid4().hex
        if len(request_key) > 100 or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for char in request_key):
            raise HTTPException(status_code=422, detail="The change request key is invalid.")
        canonical_contents = json.dumps(
            [{"file_path": item["file_path"], "content": item["new_content"]} for item in files],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        content_hash = hashlib.sha256(canonical_contents.encode("utf-8")).hexdigest()
        operation_key = hashlib.sha256(f"{current_user.id}:{request_key}".encode("utf-8")).hexdigest()
        # Derived from the operation, so a retry without a name reuses the branch.
        target_branch = target_branch or f"codeglyph/patch-{operation_key[:10]}"
        operation = await store.fetch_one("SELECT repo_name, file_path, content_hash, status, result_json, created_at, updated_at FROM github_change_operations WHERE operation_id = ?", [operation_key])
        progress: dict[str, Any] = {}
        if operation:
            if operation.get("repo_name") != payload.repo_name or operation.get("file_path") != file_key or operation.get("content_hash") != content_hash:
                raise HTTPException(status_code=409, detail="That change request key was already used for a different change.")
            if operation.get("status") == "completed" and operation.get("result_json"):
                try:
                    return json.loads(operation["result_json"])
                except (TypeError, ValueError):
                    raise HTTPException(status_code=409, detail="That change request needs to be submitted again.")
            if operation.get("status") == "processing" and str(operation.get("updated_at") or "") >= (datetime.now(UTC) - PUSH_LEASE).isoformat():
                raise _push_in_progress()
            # A failed attempt, or one whose server stopped, keeps the commit
            # it already created in result_json, so this retry can resume
            # instead of failing on "branch already exists" and leaving an
            # orphan branch.
            try:
                previous = json.loads(operation.get("result_json") or "null")
                if isinstance(previous, dict) and isinstance(previous.get("progress"), dict):
                    progress = previous["progress"]
            except (TypeError, ValueError):
                progress = {}
        base_owner, base_repo = _parse_github_url(str(repo_row["github_url"]))
        # Push-time checks, before anything is claimed or written: a
        # failing file needs the user's explicit acknowledgement.
        quality = await _push_quality(token, base_owner, base_repo, files)
        # A retry whose commit already exists writes no new content, so it is
        # not refused here: that would only push the user to a second push.
        if quality["status"] == "fail" and not payload.acknowledge_quality and not progress.get("commit_sha"):
            raise _quality_failed_error(quality)
        quality["acknowledged"] = bool(payload.acknowledge_quality and quality["status"] == "fail")
        if quality["acknowledged"]:
            logger.info("Pushing a change with failing checks after the user acknowledged them")
        default_title = payload.pr_title or (f"Update {files[0]['file_path']}" if len(files) == 1 else f"Update {len(files)} files")
        default_body = payload.pr_body or (
            (f"Reviewed changes to `{files[0]['file_path']}`" if len(files) == 1 else f"Reviewed changes to {len(files)} files")
            + " created by CodeGlyph."
        )
        if len(files) == 1:
            default_commit = f"{'Update' if files[0]['action'] == 'modify' else 'Add'} {files[0]['file_path']}"
        else:
            default_commit = f"Update {len(files)} files"
        proposal = await _stored_proposal(store, payload.proposal_id, current_user.id, str(repo_row["id"]))
        conventions = proposal.get("conventions") if isinstance(proposal.get("conventions"), dict) else {}
        commit_message, conventions_applied, convention_warnings = _pr_conventions(
            conventions, title=default_title, body=default_body,
            commit_message=payload.commit_message or default_commit, generated_body=str(proposal.get("pr_body") or ""),
        )
        push_deadline = asyncio.get_running_loop().time() + PUSH_DEADLINE_SECONDS
        # Set before the write: if its answer is lost, the failure handlers
        # still release the claim, and they match nothing when it was not made.
        operation_id, claimed_at = operation_key, _timestamp()
        if operation:
            # Claim exactly the row that was read. Another retry may have
            # claimed it, recorded a commit and failed since, and this
            # request's copy of the progress would then be out of date.
            claimed = await store.execute(
                "UPDATE github_change_operations SET status = 'processing', updated_at = ? "
                "WHERE operation_id = ? AND status = ? AND updated_at = ?",
                [claimed_at, operation_key, operation.get("status"), operation.get("updated_at")],
            )
            if not claimed.rows_affected:
                raise _push_in_progress()
        else:
            inserted = await store.execute("INSERT OR IGNORE INTO github_change_operations (operation_id, user_id, repo_name, file_path, content_hash, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'processing', ?, ?)", [operation_key, current_user.id, payload.repo_name, file_key, content_hash, claimed_at, claimed_at])
            if not inserted.rows_affected:
                raise _push_in_progress()
        # Once a commit is recorded, a retry continues with that commit, branch
        # and repository even if the request now names another branch: one
        # operation produces one set of commits and one pull request.
        resume_commit = str(progress.get("commit_sha") or "")
        recorded_owner, _, recorded_repo = str(progress.get("target_repo") or "").partition("/")
        if not (resume_commit and recorded_owner and recorded_repo and progress.get("branch_name")):
            resume_commit, progress = "", {}
        async with asyncio.timeout_at(push_deadline):
            details = await get_repo_details(token, base_owner, base_repo)
            upstream_branch = str(details.get("default_branch") or "main")
            has_push = bool((details.get("permissions") or {}).get("push") or (details.get("permissions") or {}).get("admin"))
            target_owner, target_repo = base_owner, base_repo
            if resume_commit:
                target_owner, target_repo, target_branch = recorded_owner, recorded_repo, str(progress["branch_name"])
            elif not has_push:
                fork = await fork_repo(token, base_owner, base_repo, username=username)
                target_owner = str(fork.get("owner", {}).get("login") or username)
                target_repo = str(fork.get("name") or base_repo)
            is_fork = (target_owner.lower(), target_repo.lower()) != (base_owner.lower(), base_repo.lower())
            pr_head = f"{target_owner}:{target_branch}" if is_fork else target_branch

            async def record_commit(commit_sha: str, refreshed: list[dict[str, str]]) -> None:
                """Save what a retry must resume; an empty SHA forgets it."""
                nonlocal progress
                latest = {
                    "branch_name": target_branch, "commit_sha": commit_sha,
                    "target_repo": f"{target_owner}/{target_repo}", "refreshed_files": refreshed,
                } if commit_sha else {}
                if latest == progress:
                    return
                written = await _write_operation(
                    store,
                    "UPDATE github_change_operations SET result_json = ? WHERE operation_id = ? AND status = 'processing' AND updated_at = ?",
                    [json.dumps({"progress": latest}, separators=(",", ":")) if latest else None, operation_id, claimed_at],
                )
                if not written.rows_affected:
                    raise _push_in_progress()
                progress = latest

            # The branch is always built on the upstream default-branch head and
            # checked against upstream (where the change was reviewed). For a fork
            # the objects and branch are created in the fork, which shares
            # GitHub's object network; the fork's own, possibly stale or
            # diverged, default branch is never used.
            commit_options = {
                "expected_base_sha": payload.base_sha,
                "source_owner": base_owner,
                "source_repo": base_repo,
                "resume_commit_sha": resume_commit,
                "resume_started_at": str((operation or {}).get("created_at") or ""),
                "record_commit": record_commit,
            }
            if len(files) == 1 and files[0]["action"] == "modify":
                item = files[0]
                committed = await create_branch_and_commit(
                    token, target_owner, target_repo, upstream_branch, target_branch,
                    item["file_path"], item["new_content"],
                    commit_message,
                    expected_file_sha=item["expected_file_sha"],
                    **commit_options,
                )
            else:
                # A new file must use the path that carries each file's action:
                # the legacy one-file wrapper treats everything as a modification
                # and would skip the "still absent upstream" check, silently
                # overwriting a file that appeared after the review.
                committed = await create_branch_and_commit_files(
                    token, target_owner, target_repo, upstream_branch, target_branch,
                    files,
                    commit_message,
                    **commit_options,
                )
            # A resumed commit was refreshed (or not) by the earlier attempt.
            refreshed_files = committed.get("refreshed_files")
            if not isinstance(refreshed_files, list):
                refreshed_files = progress.get("refreshed_files") if isinstance(progress.get("refreshed_files"), list) else []
            await record_commit(str(committed.get("commit_sha") or ""), refreshed_files)
            pr = committed.get("pull_request") or await open_pull_request(
                token, base_owner, base_repo, pr_head, upstream_branch, default_title, default_body,
            )
        result = {
            "success": True, **pr, "branch_name": committed["branch_name"], "target_repo": f"{target_owner}/{target_repo}",
            "is_fork": is_fork,
            "refreshed_files": refreshed_files,
            "conventions_applied": conventions_applied,
            "convention_warnings": convention_warnings,
            "quality": quality,
        }
        try:
            await _write_operation(
                store,
                "UPDATE github_change_operations SET status = 'completed', result_json = ?, updated_at = ? "
                "WHERE operation_id = ? AND status = 'processing' AND updated_at = ?",
                [json.dumps(result, separators=(",", ":")), _timestamp(), operation_id, claimed_at],
            )
        except Exception:
            # GitHub is the source of truth for the already-created PR. Do not
            # turn a successful external write into a misleading 502 when a
            # transient Turso write fails; the URL remains actionable and the
            # warning makes the persistence gap observable.
            logger.exception("GitHub PR created but operation result could not be persisted")
            result["operation_persisted"] = False
            # The commit is already recorded, so a retry finds this same PR.
            await _mark_push_failed(store, operation_id, claimed_at)
        return result
    except HTTPException:
        raise
    except asyncio.CancelledError:
        # The server is stopping or the client left. Release the claim even so.
        await asyncio.shield(_mark_push_failed(store, operation_id, claimed_at))
        raise
    except GitHubAPIError as error:
        await _mark_push_failed(store, operation_id, claimed_at)
        raise _github_http_error(error) from error
    except TokenCryptoError as error:
        await _mark_push_failed(store, operation_id, claimed_at)
        raise _token_storage_unavailable(GITHUB_UNAVAILABLE) from error
    except Exception as error:
        await _mark_push_failed(store, operation_id, claimed_at)
        logger.exception("GitHub branch or PR creation failed")
        raise HTTPException(status_code=502, detail="GitHub could not create the branch and pull request. Please try again.") from error


@router.get("/github/pr-status")
async def pull_request_status(
    repo_name: str = Query(min_length=1, max_length=200),
    pr_number: int = Query(ge=1, le=1_000_000_000),
    current_user=Depends(get_current_user),
):
    """CI checks and merge readiness of a pull request opened for this repository."""
    try:
        store = get_turso_store()
        await _ensure_github_table(store)
        token, _ = await _load_token(store, current_user.id)
        repo = await resolve_repository_access(store, current_user.id, repo_name)
        owner, name = _parse_github_url(str(repo["github_url"]))
        try:
            return await get_pull_request_status(token, owner, name, pr_number)
        except GitHubNotFoundError as error:
            raise HTTPException(
                status_code=404,
                detail=f"Pull request #{pr_number} was not found in {owner}/{name}, or it is not visible to your GitHub account.",
                headers={"X-Error-Code": "github_pr_not_found"},
            ) from error
    except HTTPException:
        raise
    except (GitHubAuthRequiredError, GitHubRateLimitError, GitHubPermissionError, GitHubRepositoryMovedError) as error:
        raise _github_http_error(error) from error
    except GitHubAPIError as error:
        logger.warning("GitHub pull request status failed: %s", error)
        raise HTTPException(status_code=502, detail=f"{error} Try again in a moment.") from error
    except TokenCryptoError as error:
        raise _token_storage_unavailable(GITHUB_UNAVAILABLE) from error
    except DatabaseConfigurationError as error:
        detail = storage_error_detail(error, "read the pull request status", logger)
        raise HTTPException(status_code=503, detail=detail) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        logger.exception("Could not read the pull request status")
        raise HTTPException(status_code=502, detail="Could not read the pull request status from GitHub. Try again.") from error
