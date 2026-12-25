import asyncio
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request as UrlRequest, urlopen

from fastapi import Depends, FastAPI, HTTPException
from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials
from api.auth import AuthenticatedUser, forget_user_sessions, get_current_user, revoke_user_sessions
from config import get_cors_origins, should_run_local_ingestion_worker, settings, validate_secret_configuration
from api.ingest_router import router as ingest_router
from api.query_router import router as query_router
from api.repos_router import router as repos_router
from api.billing_router import router as billing_router
from api.github_router import router as github_router
from api.explore_router import router as explore_router
from api.sharing_router import RedactLinkTokens, redact_link_tokens, router as sharing_router
from agent.nemotron import close_async_client
from database import DatabaseConfigurationError, assert_turso_schema, get_turso_store
from frontend_static import HashedAssets, revalidated_file, site_file
from ingest.local_worker import process_queue_forever

logger = logging.getLogger("codebase_intel")
# Invite and shared-answer links carry a token in the path; keep it out of logs.
logging.getLogger("uvicorn.access").addFilter(RedactLinkTokens())
_dependency_cache: dict[bool, tuple[float, dict]] = {}
_dependency_cache_lock = asyncio.Lock()


async def _bootstrap_schema() -> None:
    """Apply additive migrations at startup so the first request is fast."""
    try:
        await assert_turso_schema()
    except DatabaseConfigurationError as error:
        logger.warning("Turso schema bootstrap skipped: %s", error)
    except Exception:
        logger.warning("Turso schema bootstrap failed; requests will retry it", exc_info=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Bootstrap the schema and start the automatic ingestion worker."""
    validate_secret_configuration()
    bootstrap_task = asyncio.create_task(_bootstrap_schema(), name="turso-schema-bootstrap")
    worker_task = None
    if should_run_local_ingestion_worker():
        worker_task = asyncio.create_task(process_queue_forever(), name="local-ingestion-worker")
    try:
        yield
    finally:
        for task in (worker_task, bootstrap_task):
            if task and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
        with suppress(Exception):
            await close_async_client()
        with suppress(Exception):
            await get_turso_store().close()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"

app = FastAPI(
    title="CodeGlyph",
    lifespan=lifespan,
    # Reserve the public /docs route for the React marketing page when the
    # application is deployed as one Render web service.
    # The interactive docs and the schema are off unless EXPOSE_API_DOCS is
    # set (scripts/dev_server.py sets it), so a deployment does not hand every
    # route and request model to anonymous callers. FastAPI requires docs_url
    # to be None whenever openapi_url is None.
    docs_url="/api/docs" if settings.expose_api_docs else None,
    openapi_url="/api/openapi.json" if settings.expose_api_docs else None,
    redoc_url=None,
)

# Request bodies are capped before routing. FastAPI reads and JSON-decodes a
# body before it resolves Depends(get_current_user), so without this a single
# anonymous request could buffer hundreds of MB and OOM the 512 MB instance.
DEFAULT_MAX_BODY_BYTES = 256 * 1024
_LARGE_BODY_PATHS = frozenset({"/api/github/push-pr"})
# A body above the default cap is only accepted on a large-body path, and only
# from a caller whose bearer token verifies. It is checked here, before the
# body is read, because FastAPI buffers the whole body before it resolves
# Depends(get_current_user): otherwise anonymous callers could each hold about
# 21 MB (several copies while it is decoded). Verified callers are limited to
# a few such bodies in flight so they cannot exhaust the instance either, and
# each account to one of them, so no account can occupy every slot. A slot is
# held until the request ends, not just until the body has arrived: the
# decoded copies of the body live on in the push handler.
# Bodies at or under the default cap never take this path.
MAX_CONCURRENT_LARGE_BODIES = 2
# An admitted body must arrive in full within this time, or a stalled upload
# would keep its slot for as long as the socket stays open. The review UI
# gives up on a push after the same 180 seconds.
LARGE_BODY_READ_SECONDS = 180
_LARGE_BODY_TIMEOUT_DETAIL = "The upload took too long to arrive. Try again."
_large_bodies_in_flight = 0
_large_body_user_ids: set[str] = set()


async def _verify_large_body_caller(scope) -> tuple[JSONResponse | None, str | None]:
    """Return (refusal, user id) for the caller of a large body. The refusal
    is None when the caller may send it. The id is None when authentication is
    overridden, and then only the global limit applies."""
    if get_current_user in app.dependency_overrides:
        # Tests and scripts/dev_server.py replace authentication wholesale;
        # the route dependency stays the authority there. Production never
        # installs an override.
        return None, None
    header = b""
    for name, value in scope.get("headers") or []:
        if name == b"authorization":
            header = value
            break
    scheme, _, token = header.decode("latin-1").strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return JSONResponse(
            status_code=401,
            content={"detail": "Not authenticated"},
            headers={"WWW-Authenticate": "Bearer", "Connection": "close"},
        ), None
    try:
        # The same check (and session cache) the route dependency uses.
        user = await asyncio.to_thread(
            get_current_user, HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        )
    except HTTPException as error:
        headers = {"Connection": "close"}
        # A sign-in outage (503) says when to try again; keep that answer.
        retry_after = (error.headers or {}).get("Retry-After")
        if retry_after:
            headers["Retry-After"] = retry_after
        return JSONResponse(
            status_code=error.status_code,
            content={"detail": error.detail},
            headers=headers,
        ), None
    return None, user.id


class _LargeBodySlot:
    """One admitted large body: who holds the slot, and when the body is due."""

    def __init__(self, user_id: str | None):
        self.user_id = user_id
        self.deadline = time.monotonic() + LARGE_BODY_READ_SECONDS

    async def receive(self, receive):
        """Await the next body message, raising TimeoutError at the deadline.
        Only for messages up to the end of the body: a later receive() waits
        for the client to disconnect and must not be timed."""
        return await asyncio.wait_for(receive(), max(0.0, self.deadline - time.monotonic()))


def max_body_bytes_for(path: str) -> int:
    """Per-route body cap. Push bodies carry complete reviewed files: allow
    the configured change size with headroom for JSON string escaping."""
    if path.rstrip("/") in _LARGE_BODY_PATHS:
        return 2 * max(1, int(settings.max_github_change_bytes)) + 1024 * 1024
    return DEFAULT_MAX_BODY_BYTES


class BodySizeLimitMiddleware:
    """Pure ASGI middleware that rejects oversized bodies with 413.

    A declared Content-Length above the cap is refused without reading the
    body. A body without a length (chunked transfer) is read here only up to
    the cap and then replayed to the application, so memory stays bounded.
    """

    def __init__(self, app):
        self.app = app

    @staticmethod
    async def _reject(scope, receive, send, limit: int) -> None:
        response = JSONResponse(
            status_code=413,
            content={"detail": f"The request body is too large (limit {limit} bytes)."},
            headers={"Connection": "close"},
        )
        await response(scope, receive, send)

    @staticmethod
    async def _admit_large_body(scope, receive, send) -> _LargeBodySlot | None:
        """Admit a body above the default cap: the slot now held (the caller
        must pass it to _release_large_body), or None after sending a refusal.
        Nothing more of the body is read before this returns."""
        global _large_bodies_in_flight
        refusal, user_id = await _verify_large_body_caller(scope)
        # No await between these checks and taking the slot, so two requests
        # cannot both take the last slot or both slots for one account.
        if refusal is None and user_id is not None and user_id in _large_body_user_ids:
            # 503, not 429: the review UI reads 429 as a GitHub rate limit.
            refusal = JSONResponse(
                status_code=503,
                content={"detail": "Another large upload from your account is still in progress. Try again when it finishes."},
                headers={"Retry-After": "5", "Connection": "close"},
            )
        elif refusal is None and _large_bodies_in_flight >= MAX_CONCURRENT_LARGE_BODIES:
            refusal = JSONResponse(
                status_code=503,
                content={"detail": "The server is handling other large uploads. Try again in a few seconds."},
                headers={"Retry-After": "5", "Connection": "close"},
            )
        if refusal is not None:
            await refusal(scope, receive, send)
            return None
        _large_bodies_in_flight += 1
        if user_id is not None:
            _large_body_user_ids.add(user_id)
        return _LargeBodySlot(user_id)

    @staticmethod
    def _release_large_body(slot: _LargeBodySlot) -> None:
        global _large_bodies_in_flight
        if slot.user_id is not None:
            _large_body_user_ids.discard(slot.user_id)
        _large_bodies_in_flight = max(0, _large_bodies_in_flight - 1)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") in {"GET", "HEAD", "OPTIONS"}:
            await self.app(scope, receive, send)
            return
        limit = max_body_bytes_for(scope.get("path") or "")
        # Only a large-body path can carry more than the default cap.
        gated = limit > DEFAULT_MAX_BODY_BYTES
        declared = None
        for name, value in scope.get("headers") or []:
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = -1
                break
        if declared is not None and (declared < 0 or declared > limit):
            await self._reject(scope, receive, send, limit)
            return
        if declared is not None:
            # The server enforces the declared length; still count defensively.
            received = 0
            slot = None
            body_complete = False

            async def counted_receive():
                nonlocal received, body_complete
                if slot is None or body_complete:
                    message = await receive()
                else:
                    try:
                        message = await slot.receive(receive)
                    except asyncio.TimeoutError:
                        # FastAPI re-raises an HTTPException from reading the
                        # body; any other exception would become a 400.
                        raise HTTPException(
                            status_code=408,
                            detail=_LARGE_BODY_TIMEOUT_DETAIL,
                            headers={"Connection": "close"},
                        ) from None
                if message["type"] != "http.request" or not message.get("more_body"):
                    body_complete = True
                if message["type"] == "http.request":
                    received += len(message.get("body") or b"")
                    if received > limit:
                        raise _BodyTooLarge()
                return message

            if gated and declared > DEFAULT_MAX_BODY_BYTES:
                slot = await self._admit_large_body(scope, receive, send)
                if slot is None:
                    return
            try:
                await self.app(scope, counted_receive, send)
            except _BodyTooLarge:
                logger.warning("Request body exceeded its declared length path=%s", redact_link_tokens(scope.get("path")))
            finally:
                if slot is not None:
                    self._release_large_body(slot)
            return
        # No declared length: buffer at most ``limit`` bytes, then replay.
        messages, total = [], 0
        slot = None
        try:
            while True:
                if slot is None:
                    message = await receive()
                else:
                    try:
                        message = await slot.receive(receive)
                    except asyncio.TimeoutError:
                        response = JSONResponse(
                            status_code=408,
                            content={"detail": _LARGE_BODY_TIMEOUT_DETAIL},
                            headers={"Connection": "close"},
                        )
                        await response(scope, receive, send)
                        return
                if message["type"] != "http.request":
                    messages.append(message)
                    break
                total += len(message.get("body") or b"")
                if total > limit:
                    await self._reject(scope, receive, send, limit)
                    return
                if gated and slot is None and total > DEFAULT_MAX_BODY_BYTES:
                    # Checked the moment the body crosses the default cap,
                    # before any more of it is read.
                    slot = await self._admit_large_body(scope, receive, send)
                    if slot is None:
                        return
                messages.append(message)
                if not message.get("more_body"):
                    break
            replay = iter(messages)

            async def replay_receive():
                try:
                    return next(replay)
                except StopIteration:
                    return await receive()

            await self.app(scope, replay_receive, send)
        finally:
            if slot is not None:
                self._release_large_body(slot)


class _BodyTooLarge(Exception):
    pass


# JSON payloads (repository lists, citations) compress well. Starlette skips
# text/event-stream, so streamed answers are never buffered.
# Added first so it sits inside CORS: a browser can still read the 413.
app.add_middleware(BodySizeLimitMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    # The editing review endpoint carries a short-lived, file-scoped ticket
    # in this header. Without it, the browser rejects the cross-origin
    # preflight before FastAPI can validate the ticket or call GitHub.
    allow_headers=["Authorization", "Content-Type", "X-Editing-Ticket", "X-Request-ID"],
    # X-Error-Code / Retry-After let the review UI tell a GitHub permission
    # refusal or rate limit apart from an editing-ticket 403.
    expose_headers=["X-Request-ID", "X-Error-Code", "Retry-After"],
)



def _safe_validation_errors(errors) -> list:
    """Validation details without the rejected input.

    The default handler echoes ``input``: that can be megabytes of file
    content, and a lone UTF-16 surrogate in it made the JSON encoder raise,
    turning a 422 into a plain-text 500.
    """
    cleaned = []
    for error in errors:
        if isinstance(error, dict):
            error = {key: value for key, value in error.items() if key not in {"input", "url"}}
        cleaned.append(error)
    return jsonable_encoder(cleaned)


@app.exception_handler(RequestValidationError)
async def request_validation_handler(_request: Request, exc: RequestValidationError):
    body = json.dumps({"detail": _safe_validation_errors(exc.errors())}, ensure_ascii=True, default=str)
    return Response(content=body, status_code=422, media_type="application/json")


app.include_router(ingest_router, prefix="/api")
app.include_router(query_router, prefix="/api")
app.include_router(repos_router, prefix="/api")
app.include_router(billing_router, prefix="/api")
app.include_router(github_router, prefix="/api")
app.include_router(explore_router, prefix="/api")
app.include_router(sharing_router, prefix="/api")


_SUPABASE_WILDCARD_SOURCE = "https://*.supabase.co"


def _origin_source(url: str) -> str | None:
    """``scheme://host[:port]`` of ``url`` as a CSP source, or None when the
    value is empty or is not a plain http(s) URL."""
    try:
        parts = urlsplit((url or "").strip())
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not host or not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        return None
    return f"{parts.scheme}://{host}" + (f":{port}" if port else "")


def _supabase_connect_sources() -> str:
    """The Supabase origin(s) this deployment uses, for connect-src.

    Naming the project keeps injected script from posting a session to some
    other Supabase project, which the old ``*.supabase.co`` wildcard allowed.
    VITE_SUPABASE_URL is what the bundled SPA was built with on the single
    service (the same environment builds and runs it), so it is allowed too in
    case it differs from SUPABASE_URL. With neither configured (tests, local
    API-only runs) the wildcard stays.
    """
    sources = []
    for value in (settings.supabase_url, os.environ.get("VITE_SUPABASE_URL", "")):
        source = _origin_source(value)
        if source and source not in sources:
            sources.append(source)
    return " ".join(sources) or _SUPABASE_WILDCARD_SOURCE


def _is_https_request(request: Request) -> bool:
    """True when the browser reached this service over TLS, either directly or
    through the platform proxy (which reports it in X-Forwarded-Proto)."""
    if request.url.scheme == "https":
        return True
    forwarded = request.headers.get("x-forwarded-proto", "")
    return forwarded.split(",")[0].strip().lower() == "https"


# FastAPI's Swagger page loads its script and styles from jsDelivr and starts
# with an inline script, which the app's policy refuses. Only that page, and
# only while the docs are switched on, gets this policy instead.
_API_DOCS_CSP = (
    "default-src 'none'; "
    "script-src https://cdn.jsdelivr.net 'unsafe-inline'; "
    "style-src https://cdn.jsdelivr.net 'unsafe-inline'; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'"
)
# Pages whose URL contains a working invite or shared-answer token. Lower case:
# the SPA router matches paths without regard to case.
_TOKEN_PAGE_PREFIXES = ("/invite/", "/shared/answer/")


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    request_id = request.headers.get("x-request-id", "").strip()
    if len(request_id) > 96 or not request_id.replace("-", "").replace("_", "").isalnum():
        request_id = uuid.uuid4().hex
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("request failed method=%s path=%s request_id=%s", request.method, redact_link_tokens(request.url.path), request_id)
        raise
    # The SPA uses only same-origin scripts and API calls. Supabase is needed
    # for OAuth/session traffic. The only remote images are Google account
    # avatars: allowing every https image would let injected script send data
    # to any host in an image URL, and *.googleusercontent.com would include
    # every Google Cloud VM (*.bc.googleusercontent.com). font-src allows data:
    # because the build inlines small font files. Keep both in step with
    # frontend/vercel.json.
    # The transient GitHub OAuth popup supplies its own nonce-based CSP. The
    # SPA itself uses only bundled self-hosted scripts.
    if settings.expose_api_docs and request.url.path == "/api/docs":
        response.headers.setdefault("Content-Security-Policy", _API_DOCS_CSP)
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        f"connect-src 'self' {_supabase_connect_sources()} https://checkout.razorpay.com https://api.razorpay.com https://api.github.com https://github.com; "
        "img-src 'self' data: https://lh3.googleusercontent.com https://lh4.googleusercontent.com https://lh5.googleusercontent.com https://lh6.googleusercontent.com; "
        "font-src 'self' data:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' https://checkout.razorpay.com; "
        "frame-src https://checkout.razorpay.com https://api.razorpay.com https://github.com; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'",
    )
    if _is_https_request(request):
        # Only on HTTPS: browsers ignore it over plain HTTP, and local
        # development on http://localhost must never be pinned to HTTPS.
        # No includeSubDomains: on a custom domain that would force HTTPS on
        # sibling hosts this service does not control.
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    if request.url.path.startswith("/api/"):
        # Authentication is a bearer header, which browser caches do not key
        # on. Routes that set their own policy (the commit-pinned file view,
        # the answer stream, the OAuth redirect) keep it.
        response.headers.setdefault("Cache-Control", "no-store")
    if request.url.path.lower().startswith(_TOKEN_PAGE_PREFIXES):
        # A link pasted somewhere public must not end up in a search index.
        # Not a robots.txt rule: that would stop crawlers seeing this header.
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers["X-Request-ID"] = request_id
    logger.info(
        "request completed method=%s path=%s status=%s latency_ms=%s request_id=%s",
        request.method,
        redact_link_tokens(request.url.path),
        response.status_code,
        int((time.perf_counter() - started) * 1000),
        request_id,
    )
    return response

@app.post("/api/auth/signout", status_code=204, include_in_schema=False)
def sign_out(current_user: AuthenticatedUser = Depends(get_current_user)) -> Response:
    """Revoke the caller's sessions and forget the ones cached here.

    The SPA calls this before it revokes the session itself: the token has to
    verify first, and once revoked an uncached one no longer does, which left
    the user's other cached tokens working until they expired. Revoking here
    means the SPA's own request is only a fallback.
    """
    forget_user_sessions(current_user.id)
    revoke_user_sessions(current_user)
    # Again, for a token verified and cached while the revocation was under way.
    forget_user_sessions(current_user.id)
    return Response(status_code=204)


@app.get("/api/health", include_in_schema=False)
async def health_check():
    """Fast operational snapshot: liveness plus dependency configuration."""
    checks = await _dependency_checks(probe_nvidia=False)
    healthy = checks["turso"]["status"] == "ok" and checks["nvidia"]["status"] in {"ok", "configured"}
    return {"status": "ok" if healthy else "degraded", "dependencies": checks}


def _probe_nvidia_sync() -> str:
    """Perform a bounded provider probe without creating a chat/embedding job."""
    base_url = settings.nvidia_base_url.strip().rstrip("/")
    request = UrlRequest(f"{base_url}/models", headers={"Authorization": f"Bearer {settings.nvidia_api_key.strip()}"})
    try:
        with urlopen(request, timeout=3.0) as response:
            return "ok" if 200 <= response.status < 300 else "unavailable"
    except HTTPError as error:
        # A healthy API can reject a model-list permission while still being
        # reachable; only transport/server failures make readiness fail.
        return "ok" if 400 <= error.code < 500 else "unavailable"
    except (URLError, TimeoutError, OSError):
        return "unavailable"


async def _dependency_checks(*, probe_nvidia: bool) -> dict:
    cache_ttl = 3.0 if probe_nvidia else 10.0
    cached = _dependency_cache.get(probe_nvidia)
    if cached and time.monotonic() - cached[0] < cache_ttl:
        return cached[1]

    async def check_turso() -> dict:
        try:
            await assert_turso_schema()
            row = await get_turso_store().fetch_one("SELECT 1 AS ok")
            return {"status": "ok" if row and int(row.get("ok", 0)) == 1 else "unavailable"}
        except DatabaseConfigurationError:
            return {"status": "unconfigured"}
        except Exception:
            logger.warning("Turso health probe failed", exc_info=True)
            return {"status": "unavailable"}

    async def check_nvidia() -> dict:
        if not settings.nvidia_api_key.strip():
            return {"status": "unconfigured"}
        if not settings.nvidia_base_url.strip().lower().startswith("https://"):
            return {"status": "invalid_configuration"}
        if not probe_nvidia:
            return {"status": "configured"}
        return {"status": await asyncio.to_thread(_probe_nvidia_sync)}

    # Serialize refreshes so a burst of deployment probes does not open many
    # Turso streams or provider sockets at once. Callers still receive the
    # cached snapshot during the normal probe interval.
    async with _dependency_cache_lock:
        cached = _dependency_cache.get(probe_nvidia)
        if cached and time.monotonic() - cached[0] < cache_ttl:
            return cached[1]
        turso, nvidia = await asyncio.gather(check_turso(), check_nvidia())
        result = {"turso": turso, "nvidia": nvidia}
        _dependency_cache[probe_nvidia] = (time.monotonic(), result)
        return result


@app.get("/api/ready", include_in_schema=False)
async def readiness_check():
    """Dependency readiness probe for deployment checks and incident diagnosis."""
    checks = await _dependency_checks(probe_nvidia=True)
    ready = checks["turso"]["status"] == "ok" and checks["nvidia"]["status"] == "ok"
    payload = {"status": "ready" if ready else "not_ready", "dependencies": checks}
    return JSONResponse(status_code=200 if ready else 503, content=payload)


if FRONTEND_DIST.is_dir():
    # Render builds the Vite site before starting FastAPI. Serve assets directly
    # and send all remaining non-API paths to the SPA for client-side routing.
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", HashedAssets(directory=assets_dir), name="frontend-assets")

    @app.get("/{frontend_path:path}", include_in_schema=False)
    def serve_frontend(frontend_path: str):
        # Unknown API paths are API errors, not SPA routes.
        if frontend_path == "api" or frontend_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")
        return revalidated_file(site_file(FRONTEND_DIST, frontend_path))
else:
    # Local API-only startup does not package frontend/dist.
    @app.get("/")
    def read_root():
        return {"status": "ok", "message": "CodeGlyph API v2"}
