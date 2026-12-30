"""One consistent, tenant-scoped view of repository and indexing state.

The UI needs three independent facts that the legacy ``status`` string mixed
together: whether a job is running (``is_indexing``), whether questions can be
answered (``queryable``), and the human-readable phase. They are derived here
from the durable job row, the published chunk count, and the index state so
every endpoint reports the same thing.
"""

from __future__ import annotations

import json
import logging
import math
import re
import statistics
import time
from datetime import UTC, datetime
from typing import Any, NoReturn

from fastapi import HTTPException

from database import DatabaseConfigurationError, explain_database_error
from ingest.cloner import RepositoryValidationError, parse_github_repository
from ingest.pipeline import ACTIVE_REPOSITORY_STATUSES, INDEX_PHASES_IN_PROGRESS, is_initial_run

logger = logging.getLogger(__name__)

_ACTIVE_JOB = {"queued", "processing"}

# The indexing steps and their labels mirror ``frontend/src/lib/phase.js`` so
# a label computed here reads exactly like the one the UI already shows.
INDEX_STEPS = (
    ("queued", "Queued"),
    ("cloning", "Downloading snapshot"),
    ("scanning", "Selecting files"),
    ("manifesting", "Comparing changes"),
    ("chunking", "Building keyword search"),
    ("searchable", "Semantic index"),
    ("ready", "Ready"),
)
_STEP_INDEX = {
    "queued": 0, "cloning": 1, "scanning": 2, "manifesting": 3, "chunking": 4, "keyword": 4,
    "searchable": 5, "embedding": 5, "ready": 6,
}
_STEP_DETAILS = (
    "Waiting for an indexing worker to pick this repository up.",
    "Downloading the repository snapshot from GitHub.",
    "Choosing which files to index, most important first.",
    "Checking which files changed so unchanged ones can be reused.",
    "Reading the code into searchable sections with exact line numbers.",
    "Keyword search is ready, so you can ask questions now. Meaning-based (semantic) search is still being added.",
    "Fully indexed.",
)
# A processing job heartbeats its lease throughout a run (see
# ``pipeline._watch_job``); this long without one means the worker stopped.
_STALLED_AFTER_SECONDS = 180
# Messages the pipeline publishes while a run is in progress. Once the run is
# over they are stale and must not be shown as the repository's status.
_IN_PROGRESS_MESSAGE_PREFIXES = (
    "Downloading the repository snapshot",
    "Refreshing the index.",
    "Hashing files and resolving imports",
    "Reading source files (",
    "Building the semantic index:",
    "Building the keyword index.",
    "Ready to explore with keyword search.",
    "Stopping indexing",
)
# Operator-facing database explanations (``database.explain_database_error``)
# can be stored as a failed run's message. Users see plain language instead.
_STORAGE_MESSAGE_REWRITES = (
    ("The Turso database connection is temporarily unavailable. Please retry in a moment.",
     "The database was briefly unreachable."),
    ("Turso schema is not initialized. Run the SQL files in turso/ or enable AUTO_MIGRATE, then restart the backend.",
     "A server problem interrupted indexing."),
    ("The configured embedding dimension does not match the Turso schema. "
     "Set EMBEDDING_DIMENSION=2048 and run the current turso/00_init.sql.",
     "A server problem interrupted indexing."),
    ("Turso rejected the database credential. Replace TURSO_AUTH_TOKEN and restart the backend.",
     "A server problem interrupted indexing."),
    ("The database could not complete that request. Please try again shortly.",
     "A temporary server problem interrupted indexing."),
)
_OPERATOR_JARGON = ("Turso", "TURSO_", "AUTO_MIGRATE", "EMBEDDING_DIMENSION", "Traceback", "turso/")
# The worker reports embedding progress batch by batch in its message, against
# the best known total (sections still being chunked included). The stored
# ``semantic_progress`` is only refreshed per buffer and divides by the rows
# written so far, so the two disagreed ("semantic 66%" next to "258 of 465").
_SEMANTIC_COUNTS = re.compile(r"Building the semantic index: ([\d,]+) of ([\d,]+) code sections")

REPOSITORY_SELECT = (
    "SELECT r.id, r.repo_name, r.github_url, r.status AS repo_status, r.chunk_count, r.error_message, "
    "r.created_at, r.updated_at, "
    "COALESCE(s.phase, r.status) AS index_phase, COALESCE(s.semantic_progress, 0) AS semantic_progress, "
    "COALESCE(s.embedding_status, 'complete') AS embedding_status, COALESCE(s.keyword_files, 0) AS keyword_files, "
    "COALESCE(s.keyword_chunks, 0) AS keyword_chunks, s.searchable_at, s.semantic_ready_at, "
    "j.status AS job_status, j.attempts AS job_attempts, "
    "COALESCE(c.total_seen_files, 0) AS total_seen_files, COALESCE(c.eligible_files, 0) AS eligible_files, "
    "COALESCE(c.indexed_files, 0) AS indexed_files, COALESCE(c.excluded_files, 0) AS excluded_files, "
    "COALESCE(c.excluded_bytes, 0) AS excluded_bytes, COALESCE(c.excluded_reasons, '{}') AS excluded_reasons, "
    "snap.commit_sha, COALESCE(snap.selection_json, '{}') AS selection_json, snap.fetched_at AS indexed_at, "
    "runs.chunk_prefix AS run_prefix, runs.started_at AS run_started_at, s.updated_at AS index_updated_at, "
    "j.created_at AS job_created_at, j.claimed_at AS job_claimed_at, j.heartbeat_at AS job_heartbeat_at "
    "FROM repos r "
    "LEFT JOIN repo_coverage c ON c.repo_id = r.id "
    "LEFT JOIN repo_index_state s ON s.repo_id = r.id "
    "LEFT JOIN ingestion_jobs j ON j.repo_id = r.id "
    "LEFT JOIN repo_snapshots snap ON snap.repo_id = r.id "
    "LEFT JOIN repo_index_runs runs ON runs.repo_id = r.id "
)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def friendly_stored_message(message: Any) -> str | None:
    """A stored status/error message in plain language (no settings or SQL)."""
    text = " ".join(str(message or "").split())
    if not text:
        return None
    for operator, friendly in _STORAGE_MESSAGE_REWRITES:
        text = text.replace(operator, friendly)
    if any(marker in text for marker in _OPERATOR_JARGON):
        return "A server problem interrupted indexing."
    return text


def eta_label(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    if seconds < 60:
        return "Less than a minute left"
    minutes = math.ceil(seconds / 60)
    if minutes < 60:
        return f"About {minutes} minute{'s' if minutes != 1 else ''} left"
    hours = round(seconds / 3600)
    if hours > 6:
        return "Several hours left"
    return f"About {max(1, hours)} hour{'s' if max(1, hours) != 1 else ''} left"


def _estimate_remaining_seconds(view: dict[str, Any], row: dict[str, Any], now: datetime) -> float | None:
    """Remaining time of the section/embedding loop from its real progress.

    Keyword sections and embeddings are written batch by batch from the run's
    start, so ``semantic_progress`` over the run's elapsed time is an honest
    rate. Earlier phases have no measurable progress and get no estimate.
    """
    if not view["is_indexing"] or view["status"] not in {"searchable", "embedding"}:
        return None
    progress = view["semantic_progress"]
    started = _parse_time(row.get("run_started_at"))
    if started is None or not 3 <= progress < 100:
        return None
    elapsed = (now - started).total_seconds()
    if elapsed < 20:
        return None
    return min(elapsed * (100 - progress) / progress, 24 * 3600.0)


def _failure_next_step(message: str | None) -> tuple[str, str]:
    text = (message or "").lower()
    if "workspace includes up to" in text:
        return "free_space", "Delete a repository you no longer need or upgrade your plan, then re-index."
    if "not found" in text or "make sure the repository is public" in text:
        return "check_url", "Check the URL (and the branch, tag or commit, if you linked one), then add the repository again."
    if "download limit" in text:
        return "check_url", "This repository is larger than the download limit. Try a smaller repository."
    return "reindex", "Re-index to try again."


def describe_index_state(view: dict[str, Any], row: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """User-facing description of where indexing stands and what works now.

    Everything here is derived from the same row as ``status``; it adds the
    words, step position, rough time estimate and next action a progress UI
    needs so every client describes a repository the same way.
    """
    now = now or datetime.now(UTC)
    status = view["status"]
    phase = view["index_phase"]
    indexing = view["is_indexing"]
    queryable = view["queryable"]
    refreshing = view["refreshing"]
    progress = view["semantic_progress"]
    step = _STEP_INDEX.get(status, _STEP_INDEX.get(phase, 0))
    repo_status = str(row.get("repo_status") or "")
    stopping = status == "cancelled" and repo_status not in {"cancelled", "failed"}

    message = friendly_stored_message(row.get("error_message"))
    if message and not indexing and not stopping and message.startswith(_IN_PROGRESS_MESSAGE_PREFIXES):
        message = None  # left over from a run that already ended

    keyword_only = (progress < 100 and view["embedding_status"] == "degraded") or "searchable" in {status, phase}
    semantic_ready = queryable and view["embedding_status"] != "degraded" and (
        refreshing or (not indexing and not keyword_only)
    )

    stalled = False
    if indexing and view["job_status"] == "processing":
        beat = _parse_time(row.get("job_heartbeat_at")) or _parse_time(row.get("job_claimed_at"))
        stalled = beat is not None and (now - beat).total_seconds() > _STALLED_AFTER_SECONDS

    if status == "failed":
        label = "Needs attention"
        detail = message or "Indexing didn't finish."
        action, next_step = _failure_next_step(message)
        percent = 0
    elif status == "cancelled":
        label = "Stopping" if stopping else "Stopped"
        detail = "Stopping indexing. This takes a few seconds." if stopping else "Indexing was stopped before it finished."
        action, next_step = ("wait", "Wait a moment while indexing stops.") if stopping else (
            "reindex", "Re-index whenever you're ready to build the index.")
        percent = 0
    elif not indexing:
        label = "Ready · keyword search" if keyword_only else "Ready"
        if keyword_only:
            detail = "Questions, code search and file browsing work. Meaning-based (semantic) search isn't available for this index."
            action, next_step = "ask", "Ask a question now. Re-index later to add semantic search."
        else:
            detail = "Fully indexed: questions, code search and file browsing all work."
            action, next_step = "ask", "Ask a question, search the code, or open a file."
        percent = 100
    else:
        step_label = INDEX_STEPS[step][1]
        if refreshing:
            label = f"Refreshing · {step_label}"
        elif "searchable" in {status, phase}:
            label = f"Ready · semantic {progress}%"
        else:
            label = step_label
        if stalled:
            detail = (
                "Indexing hasn't reported progress for a few minutes. It resumes automatically if the worker "
                "restarted; if it stays stuck, stop it and re-index."
            )
        elif refreshing:
            base = _STEP_DETAILS[min(step, 4)] if step < 5 else "Building the refreshed index."
            detail = f"{base} Questions use the current index until the refresh finishes."
        else:
            detail = _STEP_DETAILS[step]
        if queryable and refreshing:
            action, next_step = "ask", "Ask questions now; answers use the current index until the refresh finishes."
        elif queryable:
            action, next_step = "ask", "Ask questions now. Answers get better once semantic search finishes."
        else:
            action, next_step = "wait", "You can ask questions as soon as keyword search is ready."
        percent = round(55 + progress * 0.44) if step >= 5 else round(step / 5 * 55)

    remaining = _estimate_remaining_seconds(view, row, now) if not stalled else None
    claimed = row.get("job_claimed_at") if indexing and view["job_status"] == "processing" else None
    return {
        "phase_label": label,
        "phase_detail": detail,
        # 1-based position among the seven steps (Queued ... Ready).
        "phase_step": step + 1,
        "phase_steps": len(INDEX_STEPS),
        "progress_percent": max(0, min(100, int(percent))),
        "status_message": detail if stalled else (message or detail),
        "next_action": action,
        "next_step": next_step,
        "eta_seconds": int(round(remaining)) if remaining is not None else None,
        "eta_label": eta_label(remaining),
        "stalled": stalled,
        "indexing_started_at": claimed,
        "searchable_at": row.get("searchable_at"),
        "semantic_ready_at": row.get("semantic_ready_at"),
        "progress_updated_at": row.get("index_updated_at"),
        # What already works, so a UI can enable features before indexing ends.
        "capabilities": {
            "ask": queryable,
            "search": queryable,
            "browse_files": queryable,
            "semantic_search": bool(semantic_ready),
            "propose_changes": queryable,
        },
        "message": message,
    }


def semantic_sections(view: dict[str, Any], message: Any) -> dict[str, int] | None:
    """Sections embedded so far and the total, while a first index embeds.

    Read from the worker's progress message, the one source that is updated
    every batch and counts sections still being chunked. A refresh reports
    the new rows against the whole index there, so it keeps the stored
    percentage instead.
    """
    if not view["is_indexing"] or view["refreshing"] or view["status"] not in {"searchable", "embedding"}:
        return None
    match = _SEMANTIC_COUNTS.search(str(message or ""))
    if not match:
        return None
    embedded = int(match.group(1).replace(",", ""))
    total = int(match.group(2).replace(",", ""))
    if total <= 0:
        return None
    return {"embedded": min(embedded, total), "total": total}


def searchable_files(view: dict[str, Any]) -> int:
    """Files answers and code search can use right now.

    ``indexed_files`` is written when a run finishes (and reset to 0 while the
    next run selects files); ``keyword_files`` follows the published sections
    during a first index and keeps the current index's count during a refresh.
    """
    if not view["queryable"]:
        return 0
    if view["is_indexing"]:
        return view["keyword_files"] or view["indexed_files"]
    return view["indexed_files"] or view["keyword_files"]


def present_repository(row: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Translate a joined repository row into the public API shape."""
    phase = str(row.get("index_phase") or row.get("repo_status") or "queued")
    repo_status = str(row.get("repo_status") or phase)
    job_status = row.get("job_status")
    chunk_count = _int(row.get("chunk_count"))
    run_prefix = row.get("run_prefix")
    initial_run = is_initial_run(run_prefix)
    staged_refresh = bool(run_prefix) and not initial_run
    is_indexing = job_status in _ACTIVE_JOB or (job_status is None and repo_status == "queued")
    if is_indexing:
        if phase in INDEX_PHASES_IN_PROGRESS or phase == "searchable":
            status = phase
        elif phase == "ready" and chunk_count > 0:
            # The worker publishes "ready" a moment before it closes the job
            # row; never fall back to "queued" in that window.
            status = "searchable"
        else:
            status = "queued"
    elif job_status == "cancelled" and repo_status in ACTIVE_REPOSITORY_STATUSES | {"ready"} and (
        chunk_count == 0 or initial_run
    ):
        # Stop was requested and the worker is still winding down (or has
        # gone): this is a stop in progress, never a failure.
        status = "cancelled"
    elif repo_status in {"failed", "cancelled"} and chunk_count == 0:
        status = repo_status
    elif chunk_count > 0:
        status = "ready"
    else:
        status = repo_status if repo_status in {"failed", "cancelled", "ready"} else "failed"
    try:
        owner, name = parse_github_repository(str(row.get("github_url") or ""))
        full_name = f"{owner}/{name}"
    except (RepositoryValidationError, ValueError):
        owner, name, full_name = "", "", ""
    selection = row.get("selection_json") if isinstance(row.get("selection_json"), dict) else {}
    # The omitted-file sample is served by the coverage endpoint only; this
    # shape is polled for every repository.
    selection = {key: value for key, value in selection.items() if key != "budget_omitted_sample"}
    # The pipeline records the indexed branch/tag/commit in the snapshot
    # summary; it is null until a snapshot with a pinned ref is published.
    ref = selection.get("ref") if isinstance(selection.get("ref"), str) and selection.get("ref") else None
    ref_kind = selection.get("ref_kind") if ref and isinstance(selection.get("ref_kind"), str) else None
    view = {
        "id": row.get("id"),
        "repo_name": row.get("repo_name"),
        "github_url": row.get("github_url"),
        "owner": owner,
        "full_name": full_name,
        "status": status,
        "index_phase": phase,
        "job_status": job_status,
        "is_indexing": bool(is_indexing),
        "queryable": chunk_count > 0 and not (job_status == "cancelled" and initial_run),
        "chunk_count": chunk_count,
        "error_message": row.get("error_message"),
        "message": row.get("error_message"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "semantic_progress": max(0, min(100, _int(row.get("semantic_progress")))),
        "embedding_status": row.get("embedding_status") or "complete",
        "keyword_files": _int(row.get("keyword_files")),
        "keyword_chunks": _int(row.get("keyword_chunks")),
        "total_seen_files": _int(row.get("total_seen_files")),
        "eligible_files": _int(row.get("eligible_files")),
        "indexed_files": _int(row.get("indexed_files")),
        "excluded_files": _int(row.get("excluded_files")),
        "excluded_bytes": _int(row.get("excluded_bytes")),
        "excluded_reasons": row.get("excluded_reasons") if isinstance(row.get("excluded_reasons"), dict) else {},
        "commit_sha": row.get("commit_sha"),
        "ref": ref,
        "ref_kind": ref_kind,
        "indexed_at": row.get("indexed_at"),
        "selection": selection,
        # Only a run that replaces an earlier completed index is a refresh; a
        # first index that is already keyword-searchable is not.
        "refreshing": bool(
            is_indexing and chunk_count > 0 and not initial_run
            and (staged_refresh or row.get("commit_sha") or row.get("indexed_at"))
        ),
    }
    sections = semantic_sections(view, row.get("error_message"))
    if sections:
        # One number everywhere: the label, the step and the detail line all
        # read embedded / total (rounded half up, as the UI rounds).
        view["semantic_progress"] = (sections["embedded"] * 200 + sections["total"]) // (2 * sections["total"])
    view["semantic_sections"] = sections
    view["searchable_files"] = searchable_files(view)
    # Filled in by ``attach_queue_positions`` for a job waiting for a worker.
    view["queue"] = None
    # ``message`` is the stored text in plain language (stale progress from a
    # finished run removed); ``error_message`` keeps the stored value as is.
    view.update(describe_index_state(view, row, now))
    return view


# ---------------------------------------------------------------------------
# Queue position for a job waiting for a worker
# ---------------------------------------------------------------------------

_QUEUE_SCAN_LIMIT = 500
_DURATION_SAMPLE = 20
_DURATIONS_TTL_SECONDS = 60.0
_durations_cache: tuple[float, list[float]] | None = None


async def recent_job_durations(store) -> list[float]:
    """Seconds the most recent completed indexing runs took (cached briefly)."""
    global _durations_cache
    now = time.monotonic()
    if _durations_cache and now - _durations_cache[0] < _DURATIONS_TTL_SECONDS:
        return _durations_cache[1]
    rows = await store.fetch_all(
        "SELECT m.metrics_json FROM ingestion_metrics m JOIN ingestion_jobs j ON j.id = m.job_id "
        "WHERE j.status = 'completed' ORDER BY m.updated_at DESC LIMIT ?",
        [_DURATION_SAMPLE],
    )
    durations: list[float] = []
    for row in rows:
        try:
            total_ms = float(json.loads(row.get("metrics_json") or "{}").get("total_ms") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if total_ms > 0:
            durations.append(total_ms / 1000)
    _durations_cache = (now, durations)
    return durations


def estimate_queue_wait(running_elapsed: list[float], queued_ahead: int, durations: list[float]) -> float | None:
    """Seconds until a waiting job starts, from how long recent runs took.

    Each running job is expected to take the typical (median) run time; one
    already past it gets a tenth of it, never zero. Queued jobs ahead take a
    typical run each, shared across the workers that are busy now.
    """
    if not durations:
        return None
    typical = statistics.median(durations)
    remaining = sum(max(typical - elapsed, typical * 0.1, 5.0) for elapsed in running_elapsed)
    workers = max(1, len(running_elapsed))
    return (remaining + queued_ahead * typical) / workers


def queue_label(ahead: int, wait_seconds: float | None) -> str:
    """"2 repositories ahead of yours · usually starts in about 3 min"."""
    if ahead <= 0:
        return "Next in line for an indexing worker"
    text = f"{ahead} {'repository' if ahead == 1 else 'repositories'} ahead of yours"
    if wait_seconds is None:
        return text
    minutes = max(1, math.ceil(wait_seconds / 60))
    if minutes >= 90:
        hours = round(minutes / 60)
        return f"{text} · usually starts in about {hours} hour{'s' if hours != 1 else ''}"
    return f"{text} · usually starts in about {minutes} min"


async def attach_queue_positions(store, views: list[dict[str, Any]], now: datetime | None = None) -> None:
    """Add ``queue`` (place in line and an estimated start) to waiting jobs.

    Jobs are claimed by priority, then age (``claim_next_ingestion_job``), so
    the ones ahead are every running job plus every queued job that sorts
    earlier. Only counts are exposed, never other workspaces' repositories.
    """
    waiting = [view for view in views if view.get("status") == "queued" and view.get("job_status") == "queued"]
    if not waiting:
        return
    now = now or datetime.now(UTC)
    jobs = await store.fetch_all(
        "SELECT j.repo_id, j.status, j.created_at, j.claimed_at, j.heartbeat_at, COALESCE(m.priority, 20) AS priority "
        "FROM ingestion_jobs j LEFT JOIN ingestion_job_meta m ON m.job_id = j.id "
        "WHERE j.status IN ('queued', 'processing') LIMIT ?",
        [_QUEUE_SCAN_LIMIT],
    )
    running_elapsed = []
    for job in jobs:
        if job.get("status") == "processing":
            started = _parse_time(job.get("claimed_at"))
            running_elapsed.append(max(0.0, (now - started).total_seconds()) if started else 0.0)
    order = {
        str(job["repo_id"]): (_int(job.get("priority")), str(job.get("created_at") or ""))
        for job in jobs if job.get("status") == "queued"
    }
    durations = await recent_job_durations(store)
    for view in waiting:
        mine = order.get(str(view["id"]))
        if mine is None:
            continue
        queued_ahead = sum(1 for repo_id, key in order.items() if key < mine and repo_id != str(view["id"]))
        ahead = len(running_elapsed) + queued_ahead
        wait = estimate_queue_wait(running_elapsed, queued_ahead, durations) if ahead else None
        view["queue"] = {
            "ahead": ahead,
            "running": len(running_elapsed),
            "position": ahead + 1,
            "estimated_wait_seconds": int(round(wait)) if wait is not None else None,
            "estimate_runs": len(durations) if wait is not None else 0,
            "label": queue_label(ahead, wait),
            "estimate_note": (
                f"Estimate based on how long the last {len(durations)} indexing "
                f"run{'s' if len(durations) != 1 else ''} took."
                if wait is not None else None
            ),
        }


async def _with_queue_positions(store, views: list[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        await attach_queue_positions(store, views)
    except Exception:
        # The place in line is a convenience; the status itself still loads.
        logger.warning("Could not compute queue positions", exc_info=True)
    return views


async def list_repositories(store, user_id: str) -> list[dict[str, Any]]:
    rows = await store.fetch_all(REPOSITORY_SELECT + "WHERE r.user_id = ? ORDER BY r.created_at DESC", [user_id])
    return await _with_queue_positions(store, [present_repository(row) for row in rows])


async def fetch_owned_repository(store, user_id: str, repo_name: str) -> dict[str, Any]:
    """Return the presented repository plus internal fields, or raise 404.

    ``staging_prefix`` is internal: retrieval uses it to hide the rows of an
    in-progress refresh. It is never returned to clients.
    """
    row = await store.fetch_one(REPOSITORY_SELECT + "WHERE r.user_id = ? AND r.repo_name = ?", [user_id, repo_name])
    if not row:
        raise HTTPException(status_code=404, detail="Repository not found.")
    presented = (await _with_queue_positions(store, [present_repository(row)]))[0]
    run_prefix = row.get("run_prefix")
    # A first index's rows are visible while it builds; only a refresh's
    # replacement rows are hidden from retrieval.
    presented["staging_prefix"] = None if not run_prefix or is_initial_run(run_prefix) else run_prefix
    return presented


# ---------------------------------------------------------------------------
# Shared repositories
# ---------------------------------------------------------------------------

# What each role may do. The owner is the user who indexed the repository;
# members join through an invite link (``api.sharing_router``). Members ask
# questions against the owner's index; their conversations, proposals and
# GitHub connection stay their own.
ROLE_PERMISSIONS = {
    "owner": frozenset({"view", "edit", "manage"}),
    "editor": frozenset({"view", "edit"}),
    "viewer": frozenset({"view"}),
}
NO_LONGER_SHARED = "This repository is no longer shared with you."
_MEMBER_SELECT = REPOSITORY_SELECT.replace(
    "SELECT ", "SELECT m.role AS member_role, m.alias AS member_alias, m.owner_label AS member_owner_label, ", 1,
) + "JOIN repo_members m ON m.repo_id = r.id "


def role_allows(role: str, permission: str) -> bool:
    return permission in ROLE_PERMISSIONS.get(role, frozenset())


async def _sharing_rows(store, sql: str, args: list[Any]) -> list[dict[str, Any]]:
    """Rows from the sharing tables; none until ``08_sharing.sql`` has run.

    Owners' lookups never touch these tables, so a deploy that precedes the
    migration keeps every repository working (and unknown names still 404).
    """
    try:
        return await store.fetch_all(sql, args)
    except Exception as error:
        if "no such table" in str(error).lower():
            return []
        raise


def _require_permission(access: dict[str, Any], permission: str) -> None:
    """Raise 403 when a member's role does not allow ``permission``."""
    if role_allows(access["role"], permission):
        return
    owner = access.get("owner_label") or "its owner"
    if permission == "edit":
        detail = (
            f"You have view access to {access['repo_name']}, so Edit & PR is off. "
            f"Ask {owner} for editor access to propose changes."
        )
    else:
        detail = (
            f"Only the owner of {access['repo_name']} ({owner}) can rename, re-index, stop indexing, "
            "delete or share it."
        )
    raise HTTPException(status_code=403, detail=detail, headers={"X-Error-Code": "insufficient_role"})


async def _raise_unavailable(store, user_id: str, repo_name: str) -> NoReturn:
    """404 for a name the user cannot open, saying so when the owner removed them."""
    removed = await _sharing_rows(
        store,
        "SELECT 1 AS removed FROM repo_members WHERE user_id = ? AND alias = ? AND removed_at IS NOT NULL "
        "AND left_at IS NULL LIMIT 1",
        [user_id, repo_name],
    )
    if removed:
        raise HTTPException(status_code=404, detail=NO_LONGER_SHARED, headers={"X-Error-Code": "share_removed"})
    raise HTTPException(status_code=404, detail="Repository not found.")


def _access(role: str, repo_name: str, row: dict[str, Any], owner_label: str | None = None) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "owner_id": row.get("user_id"),
        "github_url": row.get("github_url"),
        "role": role,
        # The name the requesting user knows the repository by.
        "repo_name": repo_name,
        "owner_label": owner_label or None,
    }


async def resolve_repository_access(store, user_id: str, repo_name: str, *, permission: str = "view") -> dict[str, Any]:
    """The caller's access to ``repo_name`` in their namespace, or raise.

    A light lookup (``repos`` only for an owner) for routes that need the
    repository's id and URL but not its indexing state. Non-members get 404;
    a member whose role lacks ``permission`` gets 403.
    """
    row = await store.fetch_one(
        "SELECT id, user_id, repo_name, github_url FROM repos WHERE user_id = ? AND repo_name = ?", [user_id, repo_name],
    )
    if row:
        access = _access("owner", repo_name, row)
    else:
        rows = await _sharing_rows(
            store,
            "SELECT r.id, r.user_id, r.repo_name, r.github_url, m.role, m.owner_label FROM repo_members m "
            "JOIN repos r ON r.id = m.repo_id WHERE m.user_id = ? AND m.alias = ? AND m.removed_at IS NULL",
            [user_id, repo_name],
        )
        if not rows:
            await _raise_unavailable(store, user_id, repo_name)
        row = rows[0]
        access = _access(str(row["role"]), repo_name, row, row.get("owner_label"))
    _require_permission(access, permission)
    return access


async def repository_access_by_id(store, user_id: str, repo_id: str) -> dict[str, Any] | None:
    """The caller's access to the repository with ``repo_id``, or None."""
    row = await store.fetch_one("SELECT id, user_id, repo_name, github_url FROM repos WHERE id = ?", [repo_id])
    if not row:
        return None
    if row.get("user_id") == user_id:
        return _access("owner", str(row["repo_name"]), row)
    members = await _sharing_rows(
        store,
        "SELECT role, alias, owner_label FROM repo_members WHERE repo_id = ? AND user_id = ? AND removed_at IS NULL",
        [repo_id, user_id],
    )
    if not members:
        return None
    return _access(str(members[0]["role"]), str(members[0]["alias"]), row, members[0].get("owner_label"))


def _apply_access(presented: dict[str, Any], access: dict[str, Any], member_count: int | None = None) -> dict[str, Any]:
    """Name the repository as the caller knows it and say what they may do."""
    shared = access["role"] != "owner"
    if shared:
        presented["owner_repo_name"] = presented.get("repo_name")
        presented["repo_name"] = access["repo_name"]
    presented["access_role"] = access["role"]
    presented["shared"] = shared
    presented["owner_label"] = access.get("owner_label") if shared else None
    if not shared and member_count is not None:
        # Listed for the owner only: how many people the repository is shared with.
        presented["member_count"] = member_count
    capabilities = presented.get("capabilities")
    if isinstance(capabilities, dict):
        capabilities["propose_changes"] = bool(capabilities.get("propose_changes")) and role_allows(access["role"], "edit")
    return presented


def _with_staging(presented: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    run_prefix = row.get("run_prefix")
    presented["staging_prefix"] = None if not run_prefix or is_initial_run(run_prefix) else run_prefix
    return presented


async def fetch_accessible_repository(store, user_id: str, repo_name: str, *, permission: str = "view") -> dict[str, Any]:
    """Like ``fetch_owned_repository``, for the owner or a member it is shared with.

    The owner's lookup is the same single query as before. A member's
    repository is found by their alias and reported under that name, with
    ``access_role`` and ``owner_label``. Non-members get 404 (never data) and
    a member whose role lacks ``permission`` ("view", "edit" or "manage")
    gets 403.
    """
    row = await store.fetch_one(REPOSITORY_SELECT + "WHERE r.user_id = ? AND r.repo_name = ?", [user_id, repo_name])
    if row:
        access = _access("owner", repo_name, row)
    else:
        rows = await _sharing_rows(
            store, _MEMBER_SELECT + "WHERE m.user_id = ? AND m.alias = ? AND m.removed_at IS NULL", [user_id, repo_name],
        )
        if not rows:
            await _raise_unavailable(store, user_id, repo_name)
        row = rows[0]
        access = _access(str(row["member_role"]), repo_name, row, row.get("member_owner_label"))
    _require_permission(access, permission)
    return _with_staging(_apply_access(present_repository(row), access), row)


def unique_alias(name: str, taken: set[str]) -> str:
    """``name``, or ``name-shared`` (then ``-shared-2``...) when it is taken."""
    if name not in taken:
        return name
    base = f"{name[:180]}-shared"
    candidate, number = base, 2
    while candidate in taken:
        candidate, number = f"{base}-{number}", number + 1
    return candidate


async def taken_repository_names(store, user_id: str) -> set[str]:
    """Every name in a user's namespace: their repositories and active shares."""
    rows = await store.fetch_all(
        "SELECT repo_name AS name FROM repos WHERE user_id = ? "
        "UNION SELECT alias AS name FROM repo_members WHERE user_id = ? AND removed_at IS NULL",
        [user_id, user_id],
    )
    return {str(row["name"]) for row in rows}


async def list_accessible_repositories(store, user_id: str) -> list[dict[str, Any]]:
    """The user's repositories (newest first), then the ones shared with them."""
    owned = await list_repositories(store, user_id)
    counts = {
        str(row["repo_id"]): _int(row.get("members"))
        for row in await _sharing_rows(
            store,
            "SELECT m.repo_id, COUNT(*) AS members FROM repo_members m JOIN repos r ON r.id = m.repo_id "
            "WHERE r.user_id = ? AND m.removed_at IS NULL GROUP BY m.repo_id",
            [user_id],
        )
    }
    for repo in owned:
        _apply_access(repo, {"role": "owner", "repo_name": repo["repo_name"]}, counts.get(str(repo["id"]), 0))
    rows = await _sharing_rows(
        store, _MEMBER_SELECT + "WHERE m.user_id = ? AND m.removed_at IS NULL ORDER BY m.joined_at DESC", [user_id],
    )
    taken = {str(repo["repo_name"]) for repo in owned}
    shared = []
    for row in rows:
        alias = str(row["member_alias"])
        if alias in taken:
            # The member later indexed or renamed a repository of their own to
            # this name; their own one keeps it and the share moves aside.
            alias = unique_alias(alias, taken | {str(item["member_alias"]) for item in rows})
            await store.execute(
                "UPDATE repo_members SET alias = ?, updated_at = ? WHERE repo_id = ? AND user_id = ? AND removed_at IS NULL",
                [alias, datetime.now(UTC).isoformat(), row["id"], user_id],
            )
        taken.add(alias)
        access = _access(str(row["member_role"]), alias, row, row.get("member_owner_label"))
        shared.append(_apply_access(present_repository(row), access))
    return owned + shared


async def remove_repository_access(store, repo_id: str) -> None:
    """Delete a repository's memberships, invite links and shared answers (with the repository)."""
    for table in ("repo_members", "repo_invites", "answer_shares"):
        try:
            await store.execute(f"DELETE FROM {table} WHERE repo_id = ?", [repo_id])
        except Exception as error:
            if "no such table" not in str(error).lower():
                raise


def public_view(repo: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in repo.items() if key != "staging_prefix"}


# Conflict messages raised below the API layer, in the words the UI shows.
_CONFLICT_REWRITES = {
    "Repository ingestion is already in progress.":
        "This repository is already being indexed. Wait for it to finish, or stop it first.",
}


def friendly_conflict(message: Any) -> str:
    text = str(message or "").strip()
    return _CONFLICT_REWRITES.get(text, text or "That can't be done right now. Refresh the page and try again.")


def is_database_misconfigured(error: Exception) -> bool:
    """A missing or misconfigured database, not a connection that dropped for a moment."""
    return isinstance(error, DatabaseConfigurationError) and not str(error).startswith("The Turso database connection")


def storage_error_detail(error: Exception, action: str, log: logging.Logger) -> str:
    """Log a failed storage operation and return the text that is safe to show.

    ``action`` completes "Couldn't ..." (e.g. "load the repository overview").
    Operator detail (setting names, schema hints) goes to the log only; the
    user gets what happened and what to do next. The caller picks the status.
    """
    if is_database_misconfigured(error):
        log.error("Could not %s: %s", action, error)
        return f"Couldn't {action} because the service is temporarily unavailable. Try again in a few minutes."
    log.exception("Could not %s", action, exc_info=error)
    explanation = explain_database_error(error)
    if "temporarily unavailable" in explanation:
        return f"Couldn't {action} because the database is briefly unavailable. Wait a few seconds and try again."
    if explanation.startswith("The database could not complete"):
        return f"Couldn't {action} right now. Try again in a moment."
    log.error("Storage needs operator attention: %s", explanation)
    return (
        f"Couldn't {action} because of a server problem. Try again later; "
        "if it keeps happening, contact support."
    )


def raise_storage_error(error: Exception, action: str, log: logging.Logger) -> NoReturn:
    """Raise a safe, actionable HTTP error for a failed storage operation.

    See ``storage_error_detail`` for the wording. Status codes: 503 for a
    missing/misconfigured database, 502 for a failed request.
    """
    if isinstance(error, HTTPException):
        raise error
    status_code = 503 if is_database_misconfigured(error) else 502
    raise HTTPException(status_code=status_code, detail=storage_error_detail(error, action, log)) from error
