"""Run the full backend locally against a local libSQL database.

    backend/venv/bin/python scripts/dev_server.py --insecure-local-auth

* Uses a local database (default: a sqld server at http://127.0.0.1:18090 if
  one is running, otherwise an embedded file under .local/) so development
  never touches a production Turso database. Override with --database.
* --insecure-local-auth replaces Supabase sign-in with one fixed local user so
  the UI can be exercised without Google OAuth. A bearer token of the form
  `local:<id>` acts as that local user instead, so several people (or test
  agents) can use separate accounts against one local server. It only works
  when the server is bound to 127.0.0.1 and every request comes from the
  loopback interface. Never use this for anything reachable from a network.
* Requests must name the server as 127.0.0.1 or localhost in the Host header,
  and a browser request that carries an Origin header must come from one of
  the --cors-origins or from this server itself. Together these stop another
  web page (including one whose hostname was re-pointed at 127.0.0.1) from
  driving the local user. Requests without an Origin header (curl, scripts,
  test agents) are unaffected.
* /api/docs and /api/openapi.json are served here; deployments leave them off
  unless EXPOSE_API_DOCS=true.

The frontend can then be started with
    VITE_API_BASE_URL=http://127.0.0.1:8000/api npm --prefix frontend run dev
and, with --insecure-local-auth, a browser session token is not required by
the API (any bearer value is accepted from loopback).
"""

import argparse
import os
import re
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"

# The only names this server answers to. A page on another hostname that was
# re-pointed at 127.0.0.1 (DNS rebinding) still sends its own name in Host.
LOCAL_ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
LOOPBACK_CLIENTS = frozenset({"127.0.0.1", "::1"})


def allowed_local_origins(cors_origins: str, port: int) -> frozenset[str]:
    """Browser origins that may act as the local user: the configured frontend
    origins plus this server itself, which also serves the built SPA."""
    configured = {origin.strip().rstrip("/") for origin in cors_origins.split(",") if origin.strip()}
    return frozenset(configured | {f"http://127.0.0.1:{port}", f"http://localhost:{port}"})


def local_user_id(client_host: str, origin: str | None, authorization: str, *, default_user_id: str, allowed_origins) -> str:
    """Decide which local user a request acts as, or raise PermissionError.

    Loopback alone is not proof the developer sent the request: any web page
    can make the browser call 127.0.0.1. Browsers attach Origin to cross-site
    and to non-GET same-origin requests, so a present Origin must be known.
    """
    if client_host not in LOOPBACK_CLIENTS:
        raise PermissionError("Local auth only accepts loopback requests.")
    if origin is not None and origin.strip().rstrip("/") not in allowed_origins:
        raise PermissionError("Local auth does not accept requests from this origin.")
    token = authorization.removeprefix("Bearer ").strip()
    named = re.fullmatch(r"local:([A-Za-z0-9_-]{1,64})", token)
    return named.group(1) if named else default_user_id


def _sqld_running(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", help="libSQL URL (http://127.0.0.1:PORT for sqld, or file:path)")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--insecure-local-auth", action="store_true", help="accept a fixed local user from loopback only")
    parser.add_argument("--local-user-id", default="local-dev-user", help="user id for --insecure-local-auth (default: local-dev-user)")
    parser.add_argument("--cors-origins", default="http://localhost:5173,http://127.0.0.1:5173", help="comma-separated browser origins allowed by CORS")
    parser.add_argument("--no-worker", action="store_true", help="do not run the ingestion worker in-process")
    args = parser.parse_args()

    database = args.database
    if not database:
        if _sqld_running("127.0.0.1", 18090):
            database = "http://127.0.0.1:18090"
        else:
            local = ROOT / ".local"
            local.mkdir(exist_ok=True)
            database = f"file:{local / 'dev.db'}"
    if not (database.startswith("file:") or "127.0.0.1" in database or "localhost" in database):
        print("Refusing to run the dev server against a non-local database.", file=sys.stderr)
        return 2

    os.environ["TURSO_DATABASE_URL"] = database
    os.environ["TURSO_AUTH_TOKEN"] = os.environ.get("DEV_TURSO_AUTH_TOKEN", "")
    os.environ["KEEPALIVE_DURING_INGESTION"] = "false"
    os.environ["CORS_ORIGINS"] = args.cors_origins
    os.environ["GITHUB_FRONTEND_ORIGIN"] = "http://localhost:5173"
    # Deployments keep the API docs off; local development keeps them.
    os.environ.setdefault("EXPOSE_API_DOCS", "true")
    if args.no_worker:
        os.environ["LOCAL_INGESTION_WORKER"] = "false"
    sys.path.insert(0, str(BACKEND))
    os.chdir(BACKEND)

    import uvicorn
    from fastapi import HTTPException, Request
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    from api.auth import AuthenticatedUser, get_current_user
    from main import app

    # Always on, with or without local auth: refuse any Host but this machine.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_ALLOWED_HOSTS)

    if args.insecure_local_auth:
        allowed_origins = allowed_local_origins(args.cors_origins, args.port)

        def local_user(request: Request) -> AuthenticatedUser:
            try:
                user_id = local_user_id(
                    request.client.host if request.client else "",
                    request.headers.get("origin"),
                    request.headers.get("authorization", ""),
                    default_user_id=args.local_user_id,
                    allowed_origins=allowed_origins,
                )
            except PermissionError as error:
                raise HTTPException(status_code=401, detail=str(error))
            return AuthenticatedUser(id=user_id, access_token="local", raw_user=None)

        app.dependency_overrides[get_current_user] = local_user
        print("WARNING: insecure local auth is enabled (loopback only).", file=sys.stderr)

    print(f"Backend: http://127.0.0.1:{args.port}/api  (database: {database})")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
