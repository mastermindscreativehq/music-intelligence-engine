"""Single-origin operator server: static frontend + JSON API (Phase 7).

Serves the zero-dependency SPA in ``frontend/`` and the Phase 4-9 API
under one origin so the operator UI needs no build step and no CDN. The
same process also answers CORS for a separately hosted console (the Vercel
build against a Railway API): see MIE_CORS_ORIGINS / MIE_FRONTEND_ORIGIN.

    python -m backend.webapp --dsn postgresql://... [--static frontend]
    python -m backend.webapp --db path/to/db.sqlite [--static frontend]

PostgreSQL (via ``--dsn`` / ``MIE_PG_DSN``) is the intended production
persistence. SQLite (via ``--db`` / ``MIE_DATABASE_PATH``) is retained as
an offline-test / local-development fallback. Configuration uses CLI flags
or environment variable NAMES only; values are never logged.

Security posture:
- Static files resolve strictly under the static root; traversal attempts
  (``..``, absolute paths, encoded variants) are rejected.
- Only a small extension allow-list is served; dotfiles are never served.
- Every response carries ``X-Content-Type-Options: nosniff``; API routes
  additionally send ``Cache-Control: no-store``.
- Cross-origin requests from an allowed console origin (production default
  plus ``MIE_CORS_ORIGINS``) carry the exact matched
  ``Access-Control-Allow-Origin`` (never a wildcard) and OPTIONS preflight is
  answered; the same-origin/local case sends no CORS header.
- ``/api/v1/*`` dispatch is delegated to ``backend.routes`` (shared with
  the reference server), so behavior is identical across servers.

Configuration uses CLI flags or environment variable NAMES only
(MIE_PG_DSN / MIE_DATABASE_PATH / MIE_WEB_HOST / MIE_WEB_PORT /
MIE_CORS_ORIGINS / MIE_FRONTEND_ORIGIN). Values are never logged or echoed
into responses.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from dotenv import load_dotenv

load_dotenv(
    Path(__file__).resolve().parents[1] / ".env",
    override=False,
    verbose=False,
)

from backend.routes import (
    absolute_redirect,
    console_origins,
    dispatch,
    oauth_error_target,
    redirect_target,
)

from backend.storage_config import env_dsn, resolve_storage
from database.service import PersistenceService
from submissions import service as submission_service

DEFAULT_STATIC_ROOT = Path(__file__).resolve().parents[1] / "frontend"

_ALLOWED_SUFFIXES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}


def build_handler(service, static_root: Path, track_store=None,
                  link_fetcher=None, allow_private: bool = False,
                  discover_fetcher=None):
    """Create a request handler bound to *service* + *static_root*.

    ``track_store``/``link_fetcher`` inject the Phase 8 submission
    dependencies; process defaults are constructed when omitted.
    """
    if track_store is None:
        track_store = submission_service.default_track_store()
    if link_fetcher is None:
        link_fetcher = submission_service.default_link_fetcher()
    from discovery.async_discovery import DiscoveryJobScheduler
    discovery_scheduler = DiscoveryJobScheduler(
        service, fetcher=discover_fetcher)

    class OperatorWebappHandler(BaseHTTPRequestHandler):
        server_version = "MIE-WEB/0.7"
        protocol_version = "HTTP/1.1"

        # -- plumbing ------------------------------------------------------
        def _cors_origin(self) -> str | None:
            """The request Origin, but only when it is an allowed console.

            The console may be hosted on a different origin (Vercel) from this
            API (Railway); returning the exact matched origin (never "*")
            lets the browser read the response. A same-origin request sends no
            Origin header, so nothing is added.
            """
            origin = (self.headers.get("Origin") or "").strip()
            return origin if origin in console_origins() else None

        def _send(self, status: int, content_type: str, payload: bytes,
                  extra_headers: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Content-Type-Options", "nosniff")
            cors = self._cors_origin()
            if cors:
                self.send_header("Access-Control-Allow-Origin", cors)
                self.send_header("Vary", "Origin")
            if extra_headers:
                for name, value in extra_headers.items():
                    self.send_header(name, value)
            self.end_headers()
            self.wfile.write(payload)

        def do_OPTIONS(self):   # noqa: N802 (http.server API)
            # CORS preflight for cross-origin console calls. Mirrors the
            # FastAPI CORSMiddleware: only the Authorization/Content-Type/
            # Accept headers the SPA actually sends, and the real methods.
            self.send_response(204)
            cors = self._cors_origin()
            if cors:
                self.send_header("Access-Control-Allow-Origin", cors)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods",
                             "GET, POST, PUT, PATCH, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, Accept, Authorization")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_json(self, status: int, body: dict) -> None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self._send(status, "application/json; charset=utf-8", payload,
                       {"Cache-Control": "no-store"})

        def _send_redirect(self, location: str) -> None:
            # Top-level OAuth hop: tell the browser where the SPA lives. The
            # tiny HTML body mirrors the Location header as a <meta> refresh
            # so even a client that ignores 303 lands on the app.
            safe = html.escape(location)
            payload = (
                '<!doctype html><html><head>'
                f'<meta http-equiv="refresh" content="0; url={safe}">'
                "</head><body>Redirecting…</body></html>"
            ).encode("utf-8")
            self._send(303, "text/html; charset=utf-8", payload,
                       {"Location": location, "Cache-Control": "no-store"})

        def _read_body(self) -> bytes | None:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return None
            return self.rfile.read(length)

        def log_message(self, fmt, *args):
            pass

        # -- routing ---------------------------------------------------------
        def do_GET(self):   # noqa: N802 (http.server API)
            parts = urlsplit(self.path)
            path = unquote(parts.path)
            if path == "/api/v1" or path.startswith("/api/v1/"):
                self._api("GET", path, parse_qs(parts.query))
            else:
                self._static(path)

        def do_POST(self):   # noqa: N802 (http.server API)
            parts = urlsplit(self.path)
            path = unquote(parts.path)
            if path == "/api/v1" or path.startswith("/api/v1/"):
                self._api("POST", path, parse_qs(parts.query))
            else:
                self._send_json(404, {
                    "ok": False, "data": None,
                    "error": {"code": "route_not_found",
                              "message": f"no route for {path!r}"}})

        def do_DELETE(self):   # noqa: N802 (http.server API)
            parts = urlsplit(self.path)
            path = unquote(parts.path)
            if path == "/api/v1" or path.startswith("/api/v1/"):
                self._api("DELETE", path, parse_qs(parts.query))
            else:
                self._send_json(404, {
                    "ok": False, "data": None,
                    "error": {"code": "route_not_found",
                              "message": f"no route for {path!r}"}})

        def do_PUT(self):   # noqa: N802 (http.server API)
            parts = urlsplit(self.path)
            path = unquote(parts.path)
            if path == "/api/v1" or path.startswith("/api/v1/"):
                self._api("PUT", path, parse_qs(parts.query))
            else:
                self._send_json(404, {
                    "ok": False, "data": None,
                    "error": {"code": "route_not_found",
                              "message": f"no route for {path!r}"}})

        def do_PATCH(self):   # noqa: N802 (http.server API)
            parts = urlsplit(self.path)
            path = unquote(parts.path)
            if path == "/api/v1" or path.startswith("/api/v1/"):
                self._api("PATCH", path, parse_qs(parts.query))
            else:
                self._send_json(404, {
                    "ok": False, "data": None,
                    "error": {"code": "route_not_found",
                              "message": f"no route for {path!r}"}})

        # -- api -------------------------------------------------------------
        def _api(self, method: str, path: str, params: dict) -> None:
            try:
                status, body = dispatch(
                    service, method, path, params, self._read_body(),
                    track_store=track_store, link_fetcher=link_fetcher,
                    allow_private=allow_private,
                    discover_fetcher=discover_fetcher,
                    headers=self.headers,
                    discovery_scheduler=discovery_scheduler)
                location = absolute_redirect(redirect_target(body))
                if location is None and path == "/api/v1/auth/google/callback":
                    # A top-level OAuth hop must always land back on the
                    # console: turn a callback failure envelope into a
                    # "/?oauth=error&reason=..." redirect instead of a JSON
                    # screen the operator cannot recover from.
                    location = absolute_redirect(oauth_error_target(body))
                if location is not None:
                    self._send_redirect(location)
                else:
                    self._send_json(status, body)
            except Exception:
                self._send_json(500, {
                    "ok": False, "data": None,
                    "error": {"code": "internal_error",
                              "message": "unexpected server error; "
                                         "see server logs"}})

        # -- static ------------------------------------------------------------
        def _static(self, path: str) -> None:
            if "\x00" in path or "\\" in path:
                self._send(403, "text/plain; charset=utf-8", b"forbidden")
                return
            relative = path.lstrip("/")
            if not relative:
                relative = "index.html"
            candidate = (static_root / relative).resolve()
            root = static_root.resolve()
            if not str(candidate).startswith(str(root) + os.sep) \
                    and candidate != root:
                self._send(403, "text/plain; charset=utf-8", b"forbidden")
                return
            suffix = candidate.suffix.lower()
            if suffix not in _ALLOWED_SUFFIXES \
                    or candidate.name.startswith("."):
                self._send(404, "text/plain; charset=utf-8", b"not found")
                return
            try:
                payload = candidate.read_bytes()
            except OSError:
                self._send(404, "text/plain; charset=utf-8", b"not found")
                return
            self._send(200, _ALLOWED_SUFFIXES[suffix], payload,
                       {"Cache-Control": "no-cache"})

    return OperatorWebappHandler


def create_server(db_path, host: str, port: int,
                  static_root: Path | None = None, *,
                  track_store=None, link_fetcher=None,
                  allow_private: bool = False,
                  discover_fetcher=None) -> ThreadingHTTPServer:
    service = PersistenceService(db_path) if isinstance(db_path, str) \
        else db_path
    handler = build_handler(service,
                            Path(static_root or DEFAULT_STATIC_ROOT),
                            track_store=track_store,
                            link_fetcher=link_fetcher,
                            allow_private=allow_private,
                            discover_fetcher=discover_fetcher)
    server = ThreadingHTTPServer((host, port), handler)
    server.service = service      # type: ignore[attr-defined]
    return server


def build_storage(db_path: str | None = None,
                  pg_dsn: str | None = None):
    """Delegates to ``backend.storage_config.resolve_storage``.

    A configured PostgreSQL DSN wins. SQLite is used only for intentional local
    operation and is never used on a hosted deployment.
    """
    return resolve_storage(db_path=db_path, pg_dsn=pg_dsn)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m backend.webapp",
        description="Serve the operator UI and the intelligence API from "
                    "one origin.")
    parser.add_argument("--db", default=os.environ.get("MIE_DATABASE_PATH"),
                        help="SQLite DB path (env: MIE_DATABASE_PATH)")
    parser.add_argument("--dsn",
                        default=os.environ.get("MIE_PG_DSN"),
                        help="PostgreSQL DSN (env: MIE_PG_DSN)")
    parser.add_argument("--host",
                        default=os.environ.get("MIE_WEB_HOST",
                                               os.environ.get(
                                                   "MIE_API_HOST",
                                                   "127.0.0.1")))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get(
                            "MIE_WEB_PORT",
                            os.environ.get("MIE_API_PORT", "8788"))))
    parser.add_argument("--static", default=str(DEFAULT_STATIC_ROOT),
                        help="directory containing index.html")
    args = parser.parse_args(argv)

    storage = resolve_storage(db_path=args.db,
                              pg_dsn=args.dsn or env_dsn())
    server = create_server(storage, args.host, args.port,
                           Path(args.static))
    print(f"operator UI listening on http://{args.host}:{args.port}"
          f" (db schema v{getattr(server.service, 'version', '?')}); "
          f"Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        close = getattr(server.service, "close", None)
        if callable(close):
            close()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
