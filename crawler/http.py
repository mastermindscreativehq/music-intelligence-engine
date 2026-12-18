"""Bounded, polite HTTP retrieval.

Design rules (docs/radio-discovery.md §6):
- http/https only; no authentication, CAPTCHA, or anti-bot interaction ever
- configurable timeout and maximum response size
- content-type gate (HTML/plain text only)
- robots.txt respected via urllib.robotparser with a per-host cache
- per-host rate limiting between requests
- every failure is classified so the pipeline can record it and continue

The fetcher is an implicit protocol: anything exposing ``fetch(url) ->
FetchResult`` can replace it (tests use a fixture-backed fake).
"""

from __future__ import annotations

import http.client
import logging
import socket
import threading
import time
import urllib.error
import urllib.request
import urllib.robotparser
from dataclasses import dataclass, field
from datetime import datetime, timezone

DEFAULT_USER_AGENT = (
    "MusicIntelligenceEngine/0.2 (+public station discovery; "
    "contact: operator-configured)"
)

logger = logging.getLogger("mie.crawler.http")


class RedirectBlocked(Exception):
    """A redirect target was refused by the URL guard; it was never contacted."""


class PinRegistry:
    """Addresses verified for each hostname. Guarded connections use only these.

    Pinning defeats DNS rebinding: the name is resolved and judged once, and
    the socket connects to those judged addresses. The hostname itself is
    still used for the Host header and for TLS (SNI and certificate checks).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pins: dict[str, tuple[str, ...]] = {}

    def pin(self, host: str, addresses) -> None:
        values = tuple(str(a) for a in addresses)
        if not values:
            raise ValueError("no verified address to pin")
        with self._lock:
            self._pins[host.lower()] = values

    def lookup(self, host: str) -> tuple[str, ...]:
        with self._lock:
            return self._pins.get(host.lower(), ())


def _connect_pinned(conn, registry: PinRegistry, *, tls: bool) -> None:
    """Open the socket to a verified address; fail closed if none is pinned."""
    addresses = registry.lookup(conn.host)
    if not addresses:
        raise ConnectionError(
            f"no verified address pinned for {conn.host!r}; refusing to connect")
    last_error: OSError | None = None
    for address in addresses:
        try:
            sock = socket.create_connection(
                (address, conn.port), conn.timeout, conn.source_address)
        except OSError as exc:
            last_error = exc
            continue
        try:
            if tls:
                # server_hostname is the NAME, so SNI and certificate
                # verification check the hostname, not the pinned IP.
                conn.sock = conn._context.wrap_socket(
                    sock, server_hostname=conn.host)
            else:
                conn.sock = sock
            return
        except OSError as exc:
            sock.close()
            last_error = exc
    raise last_error or OSError(f"no usable pinned address for {conn.host!r}")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    _registry: PinRegistry | None = None

    def connect(self) -> None:
        _connect_pinned(self, self._registry, tls=False)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    _registry: PinRegistry | None = None

    def connect(self) -> None:
        _connect_pinned(self, self._registry, tls=True)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, registry: PinRegistry) -> None:
        super().__init__()
        self._registry = registry

    def http_open(self, req):
        conn = type("_PinnedHTTP", (_PinnedHTTPConnection,),
                    {"_registry": self._registry})
        return self.do_open(conn, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, registry: PinRegistry) -> None:
        super().__init__()
        self._registry = registry

    def https_open(self, req):
        conn = type("_PinnedHTTPS", (_PinnedHTTPSConnection,),
                    {"_registry": self._registry})
        # Same arguments as the stdlib handler (check_hostname is not passed:
        # the default context verifies hostnames and certificates).
        return self.do_open(conn, req, context=self._context)


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-run the URL guard on every redirect hop before it is followed.

    ``redirect_request`` runs before the new request is issued, so a refused
    redirect target (for example a cloud metadata address) is never connected.
    """

    def __init__(self, guard) -> None:
        self._guard = guard

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            self._guard(newurl)
        except Exception as exc:
            raise RedirectBlocked(
                f"redirect to {newurl!r} refused: {exc}") from exc
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class FetchResult:
    """Outcome of a single fetch attempt. Exactly one of body/error set."""

    url: str
    final_url: str | None = None
    status: int | None = None
    content_type: str | None = None
    body: str | None = None
    error_kind: str | None = None   # timeout|dns_error|http_status|invalid_url|
                                    # content_type|too_large|connection_error|
                                    # ssl_error|robots_disallowed|ssrf_blocked|
                                    # unexpected
    error_message: str | None = None
    fetched_at: str = field(default_factory=utc_now_iso)

    @property
    def ok(self) -> bool:
        return self.error_kind is None and self.body is not None


def _open(opener, request, timeout):
    """Open via the guarded opener when present, else plain urlopen.

    With no opener the call is exactly ``urllib.request.urlopen(request,
    timeout=timeout)``, so unguarded callers behave as before.
    """
    if opener is not None:
        return opener.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


class RateLimiter:
    """Enforce a minimum delay between requests to the same host."""

    def __init__(self, min_interval_seconds: float) -> None:
        self.min_interval = max(0.0, float(min_interval_seconds))
        self._last_request: dict[str, float] = {}

    def wait(self, host_key: str) -> None:
        if self.min_interval <= 0:
            return
        now = time.monotonic()
        last = self._last_request.get(host_key)
        if last is not None:
            remaining = self.min_interval - (now - last)
            if remaining > 0:
                time.sleep(remaining)
        self._last_request[host_key] = time.monotonic()


class RobotsCache:
    """Per-host robots.txt cache built on urllib.robotparser."""

    def __init__(self, user_agent: str, timeout: float,
                 enabled: bool = True, opener=None) -> None:
        self.user_agent = user_agent
        self.timeout = timeout
        self.enabled = enabled
        self.opener = opener  # guarded opener when a URL guard is configured
        self._cache: dict[str, urllib.robotparser.RobotFileParser] = {}

    def allows(self, url: str) -> bool:
        if not self.enabled:
            return True
        parts = urllib.request.urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        parser = self._cache.get(base)
        if parser is None:
            parser = urllib.robotparser.RobotFileParser()
            parser.set_url(f"{base}/robots.txt")
            try:
                self._load(parser)
            except Exception as exc:  # unreachable robots -> fail open
                logger.info("robots_unreadable host=%s error=%s", base, exc)
                self._cache[base] = parser
                return True
            self._cache[base] = parser
        try:
            return parser.can_fetch(self.user_agent, url)
        except Exception:
            return True

    def _load(self, parser: urllib.robotparser.RobotFileParser) -> None:
        """Read a host's robots.txt under the fetcher's OWN User-Agent.

        ``RobotFileParser.read()`` requests with ``User-Agent:
        Python-urllib/<ver>``, which several station sites 403 — the parser
        then marks every path ``disallow_all`` and the engine wrongly reports
        ``robots_disallowed`` for sites whose policy actually allows ``*``.
        By fetching with the real bot agent the policy that is evaluated is
        the one the server applies to this bot. 401/403 responses to our UA
        are still treated as an explicit robots block (robotparser's
        semantics); a non-readable robots file fails open (allow).
        """
        request = urllib.request.Request(
            parser.url,
            headers={"User-Agent": self.user_agent,
                     "Accept": "text/plain,*/*"})
        try:
            with _open(self.opener, request, self.timeout) as resp:
                status = int(getattr(resp, "status", 0) or 0)
                if status == 401 or status == 403:
                    parser.disallow_all = True
                    parser.allow_all = False
                elif status == 404:
                    parser.disallow_all = False
                    parser.allow_all = True
                else:
                    parser.disallow_all = False
                    parser.allow_all = False
                    parser.parse((resp.read(200_000) or b"")
                                 .decode("utf-8", "replace").splitlines())
        except urllib.error.HTTPError as exc:
            if getattr(exc, "code", None) in (401, 403):
                parser.disallow_all = True
                parser.allow_all = False
            else:
                raise  # any other failure -> caller fails open (allow)
        parser.modified()


class StdlibHttpFetcher:
    """Conservative stdlib-based fetcher implementing fetch(url)->FetchResult."""

    def __init__(
        self,
        timeout_seconds: float = 15.0,
        max_bytes: int = 2_000_000,
        rate_limit_seconds: float = 1.0,
        respect_robots: bool = True,
        user_agent: str = DEFAULT_USER_AGENT,
        allowed_content_types: tuple[str, ...] = (
            "text/html", "application/xhtml+xml", "text/plain"),
        url_guard=None,
    ) -> None:
        """``url_guard(url)`` is called before every request this fetcher makes:
        the URL itself, before robots.txt, and each redirect target. It must
        raise to refuse the URL. ``None`` (the default) disables the guard."""
        self.timeout = timeout_seconds
        self.max_bytes = max_bytes
        self.user_agent = user_agent
        self.rate_limiter = RateLimiter(rate_limit_seconds)
        self.url_guard = url_guard
        self._pins = PinRegistry()
        # Guarded fetches never use an environment proxy: a proxy would resolve
        # the name itself and bypass both the address check and the pin.
        self._opener = (
            urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                _PinnedHTTPHandler(self._pins),
                _PinnedHTTPSHandler(self._pins),
                _GuardedRedirectHandler(self._guard_and_pin))
            if url_guard is not None else None)
        self.robots = RobotsCache(user_agent, timeout_seconds, respect_robots,
                                  opener=self._opener)
        self.allowed_content_types = tuple(allowed_content_types)

    def _guard_and_pin(self, url: str) -> None:
        """Judge the URL's host, then pin its connections to the judged IPs.

        Runs before every request this fetcher makes, including redirect hops.
        Any exception refuses the URL; the caller maps it to ``ssrf_blocked``.
        """
        addresses = self.url_guard(url)
        if not addresses:
            raise ValueError("URL guard returned no verified address")
        host = (urllib.request.urlsplit(url).hostname or "").strip("[]")
        self._pins.pin(host, addresses)

    def fetch(self, url: str, *, timeout: float | None = None) -> FetchResult:
        result = FetchResult(url=url)
        try:
            normalized_scheme_ok = url.lower().startswith(("http://", "https://"))
        except Exception:
            normalized_scheme_ok = False
        if not normalized_scheme_ok:
            result.error_kind = "invalid_url"
            result.error_message = "only http/https URLs are fetched"
            return result
        if self.url_guard is not None:
            # Checked before robots.txt, which is itself a network request.
            try:
                self._guard_and_pin(url)
            except Exception as exc:
                result.error_kind = "ssrf_blocked"
                result.error_message = str(exc)
                logger.info("page_fetch event=page_fetched status=ssrf_blocked")
                return result
        if not self.robots.allows(url):
            result.error_kind = "robots_disallowed"
            result.error_message = "disallowed by robots.txt"
            logger.info("page_fetch event=page_fetched status=robots_disallowed")
            return result

        host_key = urllib.request.urlsplit(url).netloc.lower()
        self.rate_limiter.wait(host_key)

        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        try:
            with _open(self._opener, request,
                       self.timeout if timeout is None else timeout) as resp:
                result.status = int(getattr(resp, "status", 0) or 0)
                result.final_url = resp.geturl()
                raw_type = resp.headers.get("Content-Type", "") if resp.headers else ""
                result.content_type = raw_type.split(";", 1)[0].strip().lower()
                payload = resp.read(self.max_bytes + 1)
        except RedirectBlocked as exc:
            result.error_kind = "ssrf_blocked"
            result.error_message = str(exc)
            return result
        except urllib.error.HTTPError as exc:
            result.status = int(exc.code)
            result.error_kind = "http_status"
            result.error_message = f"HTTP {exc.code}"
            return result
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            text = str(reason).lower()
            if isinstance(reason, socket.timeout) or "timed out" in text:
                result.error_kind = "timeout"
            elif "getaddrinfo" in text or "name or service" in text or "nodename" in text:
                result.error_kind = "dns_error"
            elif "certificate" in text or "ssl" in text:
                result.error_kind = "ssl_error"
            else:
                result.error_kind = "connection_error"
            result.error_message = str(reason)
            return result
        except socket.timeout as exc:
            result.error_kind = "timeout"
            result.error_message = str(exc)
            return result
        except Exception as exc:  # never crash a run on one page
            result.error_kind = "unexpected"
            result.error_message = f"{type(exc).__name__}: {exc}"
            return result

        if len(payload) > self.max_bytes:
            result.error_kind = "too_large"
            result.error_message = f"body exceeds {self.max_bytes} bytes"
            return result
        if result.content_type not in self.allowed_content_types:
            result.error_kind = "content_type"
            result.error_message = f"unsupported content type {result.content_type!r}"
            return result

        charset = "utf-8"
        try:
            body_text = payload.decode(charset, errors="replace")
        except Exception:
            body_text = payload.decode("latin-1", errors="replace")
        result.body = body_text
        logger.info(
            "page_fetched url=%s status=%s bytes=%d",
            result.final_url or url, result.status, len(payload),
        )
        return result
