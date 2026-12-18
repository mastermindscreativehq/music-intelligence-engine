"""SSRF protection on the DJ discovery fetch path.

Candidate URLs come from search results and are untrusted. The default DJ
fetcher must refuse any destination that is not public unicast, judged both
from IP literals and from DNS resolution, before a socket is opened. Redirect
hops are re-checked before they are followed.

No external network is used. DNS is replaced by an injected resolver. The
redirect tests use a loopback server created by the test itself.
"""

from __future__ import annotations

import os
import socket
import ssl
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import urlsplit

from crawler.http import StdlibHttpFetcher
from discovery.djs.pipeline import DjsDiscoveryEngine
from discovery.models import DiscoveryRequest
from discovery.providers import StaticListProvider
from submissions.links import SsrfBlocked, assert_public_url

PUBLIC_IP = "93.184.216.34"
METADATA_IP = "169.254.169.254"


def _resolver(mapping):
    """Fake getaddrinfo: host -> list of IPs. Unknown hosts fail like DNS."""
    def resolve(host, _port):
        if host not in mapping:
            raise socket.gaierror("no such host (fixture)")
        family = socket.AF_INET6 if ":" in mapping[host][0] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, 0))
                for ip in mapping[host]]
    return resolve


def _no_network():
    """Any attempt to open a socket or call urlopen fails the test."""
    return (
        mock.patch("socket.create_connection",
                   side_effect=AssertionError("network attempted")),
        mock.patch("urllib.request.urlopen",
                   side_effect=AssertionError("urlopen attempted")),
    )


class PublicAddressGuardTests(unittest.TestCase):
    """assert_public_url: literal addresses and DNS-resolved addresses."""

    def _blocked(self, url, resolve=None):
        with self.assertRaises(SsrfBlocked):
            assert_public_url(url, resolve=resolve)

    def test_ip_literals_outside_public_space_are_refused(self):
        for url in ("http://127.0.0.1/", "http://10.0.0.5/",
                    "http://192.168.1.10/", "http://172.16.4.4/",
                    "http://169.254.169.254/latest/meta-data/",
                    "http://100.64.1.1/", "http://0.0.0.0/",
                    "http://224.0.0.1/", "http://[::1]/", "http://[fe80::1]/"):
            with self.subTest(url=url):
                self._blocked(url)

    def test_public_ip_literal_is_allowed(self):
        assert_public_url(f"https://{PUBLIC_IP}/")  # no exception

    def test_hostname_resolving_to_loopback_is_refused(self):
        resolve = _resolver({"alias.example": ["127.0.0.1"]})
        self._blocked("https://alias.example/", resolve=resolve)

    def test_hostname_resolving_to_private_is_refused(self):
        resolve = _resolver({"internal.example": ["10.1.2.3"]})
        self._blocked("https://internal.example/", resolve=resolve)

    def test_hostname_resolving_to_metadata_is_refused(self):
        resolve = _resolver({"meta.example": [METADATA_IP]})
        self._blocked("http://meta.example/latest/", resolve=resolve)

    def test_mixed_answers_are_refused_if_any_address_is_private(self):
        # A host with one public and one private address is still refused.
        resolve = _resolver({"mixed.example": [PUBLIC_IP, "10.0.0.9"]})
        self._blocked("https://mixed.example/", resolve=resolve)

    def test_public_hostname_is_allowed(self):
        resolve = _resolver({"dj.example": [PUBLIC_IP]})
        assert_public_url("https://dj.example/", resolve=resolve)

    def test_dns_failure_is_refused_not_fetched(self):
        resolve = _resolver({})  # every lookup fails
        self._blocked("https://unresolvable.example/", resolve=resolve)

    def test_ip_literal_never_triggers_dns(self):
        calls = []

        def spy(host, port):
            calls.append(host)
            raise AssertionError("DNS consulted for an IP literal")

        assert_public_url(f"https://{PUBLIC_IP}/", resolve=spy)
        self.assertEqual(calls, [])


class GuardedFetcherTests(unittest.TestCase):
    """The guard runs before robots.txt and before any socket is opened."""

    def setUp(self):
        self.guard_patches = _no_network()
        for patch in self.guard_patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _fetcher(self, resolve=None):
        def guard(url):
            return assert_public_url(url, resolve=resolve)
        fetcher = StdlibHttpFetcher(timeout_seconds=2, rate_limit_seconds=0,
                                    url_guard=guard)
        fetcher.robots.allows = mock.Mock(
            side_effect=AssertionError("robots fetched before guard"))
        return fetcher

    def test_metadata_literal_is_refused_before_robots_or_socket(self):
        result = self._fetcher().fetch(
            f"http://{METADATA_IP}/latest/meta-data/")
        self.assertEqual(result.error_kind, "ssrf_blocked")
        self.assertFalse(result.ok)
        self.assertIsNone(result.body)

    def test_private_hostname_is_refused_before_any_request(self):
        resolve = _resolver({"rebind.example": ["10.9.8.7"]})
        result = self._fetcher(resolve).fetch("https://rebind.example/page")
        self.assertEqual(result.error_kind, "ssrf_blocked")

    def test_unresolvable_host_is_refused_not_dns_error(self):
        result = self._fetcher(_resolver({})).fetch("https://gone.example/")
        self.assertEqual(result.error_kind, "ssrf_blocked")

    def test_unguarded_fetcher_keeps_previous_behaviour(self):
        # Callers that pass no guard get the unchanged StdlibHttpFetcher path.
        fetcher = StdlibHttpFetcher(timeout_seconds=2, rate_limit_seconds=0)
        self.assertIsNone(fetcher.url_guard)
        self.assertIsNone(fetcher._opener)
        self.assertIsNone(fetcher.robots.opener)


class _Recorder(BaseHTTPRequestHandler):
    """Loopback origin: /start redirects to the metadata address."""

    def do_GET(self):  # noqa: N802 - stdlib naming
        self.server.hits.append(self.path)
        self.server.host_headers.append(self.headers.get("Host"))
        if self.path == "/start":
            self.send_response(302)
            self.send_header("Location", f"http://{METADATA_IP}/latest/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/robots.txt":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    def log_message(self, *args):  # keep test output quiet
        return


class RedirectGuardTests(unittest.TestCase):
    """Real sockets on 127.0.0.1 (the test's own server, not the internet)."""

    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
        self.server.hits = []
        self.server.host_headers = []
        self.port = self.server.server_address[1]
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_redirect_to_metadata_is_refused_and_never_contacted(self):
        def policy(url):
            # Test policy: loopback is allowed so the first hop can happen;
            # the metadata address must be refused on the redirect.
            if urlsplit(url).hostname == METADATA_IP:
                raise SsrfBlocked("metadata address refused by test policy")
            return ("127.0.0.1",)

        fetcher = StdlibHttpFetcher(timeout_seconds=3, rate_limit_seconds=0,
                                    url_guard=policy)
        result = fetcher.fetch(f"http://127.0.0.1:{self.port}/start")
        self.assertEqual(result.error_kind, "ssrf_blocked")
        self.assertIsNone(result.body)
        self.assertEqual(self.server.hits.count("/start"), 1)
        self.assertNotIn("/latest/", self.server.hits)

    def test_loopback_first_hop_is_refused_with_the_real_guard(self):
        fetcher = StdlibHttpFetcher(timeout_seconds=3, rate_limit_seconds=0,
                                    url_guard=assert_public_url)
        result = fetcher.fetch(f"http://127.0.0.1:{self.port}/start")
        self.assertEqual(result.error_kind, "ssrf_blocked")
        self.assertEqual(self.server.hits, [],
                         "loopback origin was contacted")


class DnsRebindingPinTests(unittest.TestCase):
    """Connections use the judged address; the name keeps Host and TLS."""

    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
        self.server.hits = []
        self.server.host_headers = []
        self.port = self.server.server_address[1]
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_pinned_name_connects_to_pinned_address_with_host_header(self):
        # "pinned.example" is a reserved name that does not resolve in DNS.
        # It connects only because the verified address is pinned to loopback.
        def policy(url):
            if urlsplit(url).hostname == "pinned.example":
                return ("127.0.0.1",)
            raise SsrfBlocked("unexpected host in test")

        fetcher = StdlibHttpFetcher(timeout_seconds=3, rate_limit_seconds=0,
                                    url_guard=policy)
        result = fetcher.fetch(f"http://pinned.example:{self.port}/ok")
        self.assertIsNone(result.error_kind, result.error_message)
        self.assertEqual(result.body, "ok")
        self.assertTrue(self.server.host_headers)
        self.assertTrue(all(h == f"pinned.example:{self.port}"
                            for h in self.server.host_headers),
                        self.server.host_headers)

    def test_second_dns_answer_is_never_connected(self):
        # The guard resolves once and gets a public address. A later DNS answer
        # (loopback) must never be connected. Connections are intercepted, so
        # no real public address is contacted.
        answers = iter(["93.184.216.34", "127.0.0.1", "127.0.0.1"])
        lookups = []

        def resolver(host, _port):
            lookups.append(host)
            address = next(answers, "127.0.0.1")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

        def guard(url):
            return assert_public_url(url, resolve=resolver)

        fetcher = StdlibHttpFetcher(timeout_seconds=2, rate_limit_seconds=0,
                                    url_guard=guard, respect_robots=False)
        attempted = []

        def fake_connect(address, *args, **kwargs):
            attempted.append(address[0])
            raise OSError("intercepted by test")

        with mock.patch("socket.create_connection", side_effect=fake_connect):
            result = fetcher.fetch("https://rebind.example/page")
        self.assertEqual(result.error_kind, "connection_error")
        self.assertEqual(attempted, ["93.184.216.34"])
        self.assertEqual(len(lookups), 1, "DNS consulted again at connect time")

    def test_tls_uses_hostname_and_keeps_certificate_verification(self):
        from crawler.http import _PinnedHTTPSConnection, PinRegistry

        registry = PinRegistry()
        registry.pin("tls.example", ["93.184.216.34"])
        conn_cls = type("_T", (_PinnedHTTPSConnection,), {"_registry": registry})
        conn = conn_cls("tls.example", port=443, timeout=5)
        self.assertTrue(conn._context.check_hostname)
        self.assertEqual(conn._context.verify_mode, ssl.CERT_REQUIRED)
        fake_sock = mock.Mock(name="raw_socket")
        wrapped = mock.Mock(name="tls_socket")
        with mock.patch("socket.create_connection", return_value=fake_sock) as cc, \
                mock.patch.object(ssl.SSLContext, "wrap_socket",
                                  return_value=wrapped) as wrap:
            conn.connect()
        cc.assert_called_once()
        self.assertEqual(cc.call_args.args[0], ("93.184.216.34", 443))
        wrap.assert_called_once()
        self.assertEqual(wrap.call_args.kwargs.get("server_hostname"),
                         "tls.example")
        self.assertIs(conn.sock, wrapped)

    def test_unpinned_host_fails_closed_without_connecting(self):
        from crawler.http import _PinnedHTTPConnection, PinRegistry

        conn_cls = type("_U", (_PinnedHTTPConnection,),
                        {"_registry": PinRegistry()})
        conn = conn_cls("nopin.example", port=80, timeout=2)
        with mock.patch("socket.create_connection",
                        side_effect=AssertionError("connected unpinned")):
            with self.assertRaises(ConnectionError):
                conn.connect()

    def test_guarded_opener_has_no_proxy_handler_and_ignores_env(self):
        policy = mock.Mock(return_value=("127.0.0.1",))
        fetcher = StdlibHttpFetcher(timeout_seconds=2, rate_limit_seconds=0,
                                    url_guard=policy)
        # urllib drops an empty ProxyHandler, so no handler can apply a proxy
        # even when the environment defines one.
        env = {"HTTP_PROXY": "http://proxy.invalid:8080",
               "HTTPS_PROXY": "http://proxy.invalid:8080"}
        with mock.patch.dict(os.environ, env):
            active = [h for h in fetcher._opener.handlers
                      if isinstance(h, urllib.request.ProxyHandler)
                      and h.proxies]
            self.assertEqual(active, [])
            self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler)
                                 for h in fetcher._opener.handlers))


class RadioPathSsrfTests(unittest.TestCase):
    """Radio station discovery applies the same guard as DJ discovery."""

    def test_default_radio_discovery_fetcher_is_guarded(self):
        from discovery.radio.pipeline import RadioDiscoveryEngine
        engine = RadioDiscoveryEngine(StaticListProvider([]))
        self.assertIs(engine.fetcher.url_guard, assert_public_url)

    def test_default_enrichment_fetcher_is_guarded_when_live(self):
        from discovery.radio.enrich_pipeline import EnrichmentEngine
        engine = EnrichmentEngine()
        engine.set_live()
        self.assertIs(engine._fetcher.url_guard, assert_public_url)

    def test_metadata_station_candidate_is_dropped_without_network(self):
        from discovery.radio.pipeline import RadioDiscoveryEngine
        provider = StaticListProvider([
            {"name": "KZZZ Community Radio 88.1 FM",
             "url": f"http://{METADATA_IP}/latest/meta-data/",
             "city": "Portland"},
        ])
        engine = RadioDiscoveryEngine(provider)
        connect, urlopen = _no_network()
        with connect, urlopen:
            result = engine.run(DiscoveryRequest(query="community radio",
                                                 limit=5))
        self.assertFalse(any(METADATA_IP in str(record)
                             for record in result.records),
                         "refused metadata address was stored")
        blocked = [f for f in result.failures
                   if getattr(f, "error_kind", None) == "ssrf_blocked"]
        self.assertTrue(blocked, result.failures)
        self.assertEqual(blocked[0].stage, "homepage_fetch")


class DjPipelineSsrfTests(unittest.TestCase):
    """Default DJ engine: candidate with a non-public URL never becomes a DJ."""

    def test_metadata_candidate_is_dropped_and_never_fetched(self):
        provider = StaticListProvider([
            {"name": "DJ Metadata Probe",
             "url": f"http://{METADATA_IP}/latest/meta-data/",
             "city": "Lagos"},
        ])
        engine = DjsDiscoveryEngine(provider)  # default, guarded fetcher
        self.assertIs(engine.fetcher.url_guard, assert_public_url)
        connect, urlopen = _no_network()
        with connect, urlopen:
            result = engine.run(DiscoveryRequest(query="DJ", limit=5))
        self.assertEqual(result.records, [])
        blocked = [f for f in result.failures
                   if getattr(f, "error_kind", None) == "ssrf_blocked"]
        self.assertTrue(blocked, result.failures)
        self.assertEqual(blocked[0].stage, "homepage_fetch")


if __name__ == "__main__":
    unittest.main()
