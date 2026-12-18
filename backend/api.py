"""Minimal HTTP API over stored radio intelligence (Phase 4/6).

Smallest implementation consistent with the repository's zero-dependency
policy: Python stdlib ``http.server`` serving JSON. It is a thin, stateless
adapter over the persistence service — no business logic, no crawling, no
secrets. Routing is delegated to ``backend.routes`` so this reference
server and the single-origin webapp server (``backend.webapp``, Phase 7)
stay behaviorally identical. The FastAPI application remains the
documented production stack.

Endpoints:

    GET  /api/v1/health
    GET  /api/v1/stations?limit&offset&q&status[&genre&format&country&min_confidence]
    GET  /api/v1/stations/{identity_key}
    GET  /api/v1/stations/{identity_key}/intelligence
    GET  /api/v1/stations/{identity_key}/contacts
    GET  /api/v1/stations/{identity_key}/verification
    POST /api/v1/ingest          {"records": [...], "source": str?}
    GET  /api/v1/runs/{run_id}

Envelope contract:
    success -> {"ok": true,  "data": <payload>, "error": null}
    failure -> {"ok": false, "data": null,
                "error": {"code": <str>, "message": <str>}}

Configuration comes from CLI flags or environment variable NAMES
(MIE_DATABASE_PATH / MIE_API_HOST / MIE_API_PORT). Values are never logged
or echoed into responses.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from backend.routes import dispatch, redirect_target

from database.schema import SCHEMA_VERSION
from database.service import PersistenceService

LOGGER = logging.getLogger("mie.api")


def build_handler(service: PersistenceService, track_store=None,
                  link_fetcher=None, allow_private: bool = False,
                  discover_fetcher=None):
    """Create a request handler class bound to *service*.

    ``track_store``/``link_fetcher`` inject the Phase 8 submission
    dependencies; process defaults are constructed when omitted.
    """
    if track_store is None:
        from submissions import service as submission_service
        track_store = submission_service.default_track_store()
    if link_fetcher is None:
        from submissions import service as submission_service
        link_fetcher = submission_service.default_link_fetcher()
    from discovery.async_discovery import DiscoveryJobScheduler
    discovery_scheduler = DiscoveryJobScheduler(
        service, fetcher=discover_fetcher)

    class RadioIntelligenceAPIHandler(BaseHTTPRequestHandler):
        server_version = "MIE-API/0.6"
        protocol_version = "HTTP/1.1"

        # -- plumbing ------------------------------------------------------
        def _send_json(self, status: int, body: dict) -> None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self._send(status, "application/json; charset=utf-8", payload)

        def _send(self, status: int, content_type: str, payload: bytes,
                  extra_headers: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for name, value in extra_headers.items():
                    self.send_header(name, value)
            self.end_headers()
            self.wfile.write(payload)

        def _send_redirect(self, location: str) -> None:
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

        def _dispatch(self, method: str) -> None:
            parts = urlsplit(self.path)
            try:
                status, body = dispatch(
                    service, method, unquote(parts.path),
                    parse_qs(parts.query), self._read_body(),
                    track_store=track_store, link_fetcher=link_fetcher,
                    allow_private=allow_private,
                    discover_fetcher=discover_fetcher,
                    headers=self.headers,
                    discovery_scheduler=discovery_scheduler)
                location = redirect_target(body)
                if location is not None:
                    self._send_redirect(location)
                else:
                    self._send_json(status, body)
            except Exception:
                LOGGER.exception("handler failure")
                self._send_json(500, {
                    "ok": False, "data": None,
                    "error": {"code": "internal_error",
                              "message": "unexpected server error; "
                                         "see server logs"}})

        def log_message(self, fmt, *args):   # keep default access logs quiet
            pass

        # -- routing ---------------------------------------------------------
        def do_GET(self):   # noqa: N802 (http.server API)
            self._dispatch("GET")

        def do_POST(self):   # noqa: N802 (http.server API)
            self._dispatch("POST")

        def do_DELETE(self):   # noqa: N802 (http.server API)
            self._dispatch("DELETE")

        def do_PUT(self):   # noqa: N802 (http.server API)
            self._dispatch("PUT")

        def do_PATCH(self):   # noqa: N802 (http.server API)
            self._dispatch("PATCH")

    return RadioIntelligenceAPIHandler


def create_server(db_path: str, host: str, port: int, *,
                  track_store=None, link_fetcher=None,
                  allow_private: bool = False,
                  discover_fetcher=None) -> ThreadingHTTPServer:
    service = PersistenceService(db_path)
    handler = build_handler(service, track_store=track_store,
                            link_fetcher=link_fetcher,
                            allow_private=allow_private,
                            discover_fetcher=discover_fetcher)
    server = ThreadingHTTPServer((host, port), handler)
    server.service = service      # type: ignore[attr-defined]
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m backend.api",
        description="Serve stored radio intelligence (read-only JSON API "
                    "plus ingestion endpoints).")
    parser.add_argument("--db", default=os.environ.get("MIE_DATABASE_PATH"),
                        help="SQLite DB path (env: MIE_DATABASE_PATH)")
    parser.add_argument("--host",
                        default=os.environ.get("MIE_API_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("MIE_API_PORT", "8787")))
    args = parser.parse_args(argv)
    if not args.db:
        parser.error("--db or MIE_DATABASE_PATH is required")

    server = create_server(args.db, args.host, args.port)
    print(f"radio intelligence API listening on http://{args.host}:{args.port}"
          f" (db schema v{SCHEMA_VERSION}); Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.service.close()   # type: ignore[attr-defined]
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
