from __future__ import annotations

from contextlib import contextmanager
import hashlib
import ipaddress
import socket
import ssl
import threading
import unittest
from collections import deque
from typing import Iterator
from unittest.mock import MagicMock, patch

from app.web_fetch import (
    FetchBlocked,
    FetchFailed,
    SafeHTTPSFetcher,
    ValidatedTarget,
    _PinnedHTTPSConnection,
    _is_public_address,
)


PUBLIC_IP = "93.184.216.34"
SECOND_PUBLIC_IP = "1.1.1.1"


def resolver_records(*addresses: str) -> list[tuple[object, ...]]:
    records: list[tuple[object, ...]] = []
    for address in addresses:
        parsed = ipaddress.ip_address(address)
        if parsed.version == 4:
            sockaddr: tuple[object, ...] = (str(parsed), 443)
            family = socket.AF_INET
        else:
            sockaddr = (str(parsed), 443, 0, 0)
            family = socket.AF_INET6
        records.append((family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr))
    return records


def fixed_public_resolver(hostname: str, port: int) -> list[tuple[object, ...]]:
    del hostname
    if port != 443:
        raise AssertionError(f"unexpected resolver port: {port}")
    return resolver_records(PUBLIC_IP)


class FakeSocket:
    def __init__(self) -> None:
        self.timeouts: list[float] = []
        self.closed = False

    def settimeout(self, timeout: float) -> None:
        self.timeouts.append(timeout)

    def close(self) -> None:
        self.closed = True


class FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: list[tuple[str, str]] | None = None,
        body: bytes = b"",
        version: int = 11,
    ) -> None:
        self.status = status
        self.version = version
        self._headers = list(headers or [])
        self._body = body
        self._offset = 0
        self.read_calls: list[int] = []

    def getheaders(self) -> list[tuple[str, str]]:
        return list(self._headers)

    def read1(self, amount: int) -> bytes:
        self.read_calls.append(amount)
        if self._offset >= len(self._body):
            return b""
        end = min(len(self._body), self._offset + amount)
        chunk = self._body[self._offset:end]
        self._offset = end
        return chunk


class FixtureConnection:
    def __init__(
        self,
        transport: "FixtureTransport",
        target: ValidatedTarget,
        address: str,
        timeout: float,
    ) -> None:
        self.transport = transport
        self.target = target
        self.address = address
        self.timeout = timeout
        self.sock = FakeSocket()
        self.method: str | None = None
        self.request_target: str | None = None
        self.request_headers: list[tuple[str, str]] = []
        self.closed = False

    def putrequest(
        self,
        method: str,
        request_target: str,
        *,
        skip_host: bool = False,
        skip_accept_encoding: bool = False,
    ) -> None:
        self.method = method
        self.request_target = request_target
        self.skip_host = skip_host
        self.skip_accept_encoding = skip_accept_encoding

    def putheader(self, name: str, value: str) -> None:
        self.request_headers.append((name, value))

    def endheaders(self) -> None:
        return None

    def getresponse(self) -> FakeResponse:
        if not self.transport.responses:
            raise AssertionError("fixture transport ran out of responses")
        response = self.transport.responses.popleft()
        if isinstance(response, BaseException):
            raise response
        return response

    def close(self) -> None:
        self.closed = True
        self.sock.close()


class FixtureTransport:
    def __init__(self, responses: list[FakeResponse | BaseException]) -> None:
        self.responses = deque(responses)
        self.connections: list[FixtureConnection] = []

    def connect(self, target: ValidatedTarget, address: str, timeout: float) -> FixtureConnection:
        connection = FixtureConnection(self, target, address, timeout)
        self.connections.append(connection)
        return connection


@contextmanager
def fixture_transport(responses: list[FakeResponse | BaseException]) -> Iterator[FixtureTransport]:
    transport = FixtureTransport(responses)
    with patch("app.web_fetch._PinnedHTTPSConnection", side_effect=transport.connect):
        yield transport


def html_response(body: bytes, *, content_type: str = "text/html; charset=utf-8") -> FakeResponse:
    return FakeResponse(
        headers=[("Content-Type", content_type), ("Content-Length", str(len(body)))],
        body=body,
    )


class SafeHTTPSFetcherTests(unittest.TestCase):
    def test_constructor_enforces_fixed_resource_bounds(self) -> None:
        invalid_options = (
            {"max_response_bytes": 0},
            {"max_response_bytes": 2_000_001},
            {"max_text_chars": 0},
            {"max_text_chars": 100_001},
            {"socket_timeout_seconds": 0.1},
            {"socket_timeout_seconds": 31},
            {"total_timeout_seconds": 0.9},
            {"total_timeout_seconds": 61},
            {"max_redirects": -1},
            {"max_redirects": 6},
        )
        for options in invalid_options:
            with self.subTest(options=options), self.assertRaises(ValueError):
                SafeHTTPSFetcher(**options)

    def test_url_policy_rejects_schemes_credentials_ports_fragments_and_local_hosts(self) -> None:
        fetcher = SafeHTTPSFetcher(resolver=fixed_public_resolver)
        blocked_urls = (
            "http://example.test/",
            "ftp://example.test/",
            "https://user@example.test/",
            "https://user:password@example.test/",
            "https://example.test:444/",
            "https://example.test/#",
            "https://example.test/path#fragment",
            "https://localhost/",
            "https://LOCALHOST.localdomain/",
            "https://metadata.google.internal/",
            "https://metadata.azure.com/",
            "https://printer.local/",
            "https://host.internal/",
            "https://router.home/",
            "https://printer.home.arpa/",
            "https://nas.lan/",
            "https://foo..example.test/",
            "https://example.test../",
            "https://bad\\host.example/",
            "https://[fe80::1%25eth0]/",
            "https://example.test:invalid/",
            "not a URL",
            " https://example.test/",
            "https://example.test/line\nbreak",
            "https://example.test/%zz",
            "https://example.test/?access_token=fixture-secret",
            "https://example.test/?%61pi_key=fixture-secret",
            "https://example.test/?" + "&".join(f"p{index}=x" for index in range(65)),
        )
        for url in blocked_urls:
            with self.subTest(url=url), self.assertRaises(FetchBlocked):
                fetcher.resolve_public_url(url)

    def test_oversized_url_is_rejected_before_dns(self) -> None:
        resolver = MagicMock(side_effect=fixed_public_resolver)
        fetcher = SafeHTTPSFetcher(resolver=resolver)
        with self.assertRaises(FetchBlocked):
            fetcher.resolve_public_url("https://example.test/" + "a" * 2048)
        resolver.assert_not_called()

    def test_url_is_canonicalized_and_unicode_request_target_is_percent_encoded(self) -> None:
        calls: list[tuple[str, int]] = []

        def resolver(hostname: str, port: int) -> list[tuple[object, ...]]:
            calls.append((hostname, port))
            return resolver_records(PUBLIC_IP)

        target = SafeHTTPSFetcher(resolver=resolver).resolve_public_url(
            "HTTPS://Example.Test:443/café?q=зима"
        )
        self.assertEqual(target.hostname, "example.test")
        self.assertEqual(target.port, 443)
        self.assertEqual(target.host_header, "example.test")
        self.assertEqual(target.request_target, "/caf%C3%A9?q=%D0%B7%D0%B8%D0%BC%D0%B0")
        self.assertEqual(target.url, "https://example.test/caf%C3%A9?q=%D0%B7%D0%B8%D0%BC%D0%B0")
        self.assertEqual(target.addresses, (PUBLIC_IP,))
        self.assertEqual(calls, [("example.test", 443)])

    def test_idn_host_is_resolved_in_ascii_form(self) -> None:
        calls: list[str] = []

        def resolver(hostname: str, _port: int) -> list[tuple[object, ...]]:
            calls.append(hostname)
            return resolver_records(PUBLIC_IP)

        target = SafeHTTPSFetcher(resolver=resolver).resolve_public_url("https://bücher.example/")
        self.assertEqual(target.hostname, "xn--bcher-kva.example")
        self.assertEqual(calls, ["xn--bcher-kva.example"])

    def test_ipv6_public_literal_is_bracketed_and_private_literals_are_blocked(self) -> None:
        resolver = MagicMock(side_effect=fixed_public_resolver)
        fetcher = SafeHTTPSFetcher(resolver=resolver)
        target = fetcher.resolve_public_url("https://[2606:4700:4700::1111]/path")
        self.assertEqual(target.hostname, "2606:4700:4700::1111")
        self.assertEqual(target.host_header, "[2606:4700:4700::1111]")
        self.assertEqual(target.addresses, ("2606:4700:4700::1111",))
        resolver.assert_not_called()
        for url in ("https://127.0.0.1/", "https://10.0.0.1/", "https://[::1]/", "https://169.254.169.254/"):
            with self.subTest(url=url), self.assertRaises(FetchBlocked):
                fetcher.resolve_public_url(url)

    def test_public_address_classifier_rejects_non_global_ranges(self) -> None:
        blocked = (
            "0.0.0.0",
            "10.1.2.3",
            "100.64.0.1",
            "127.0.0.1",
            "169.254.169.254",
            "172.16.0.1",
            "192.0.2.1",
            "192.168.1.1",
            "198.51.100.1",
            "203.0.113.1",
            "224.0.0.1",
            "240.0.0.1",
            "255.255.255.255",
            "::",
            "::1",
            "::ffff:127.0.0.1",
            "2001:db8::1",
            "fc00::1",
            "fe80::1",
            "ff02::1",
        )
        for address in blocked:
            with self.subTest(address=address):
                self.assertFalse(_is_public_address(address))
        self.assertTrue(_is_public_address(PUBLIC_IP))
        self.assertTrue(_is_public_address("2606:4700:4700::1111"))

    def test_dns_rejects_every_non_global_or_mixed_answer_set(self) -> None:
        for addresses in (("127.0.0.1",), ("169.254.169.254",), (PUBLIC_IP, "10.0.0.1")):
            with self.subTest(addresses=addresses):
                fetcher = SafeHTTPSFetcher(resolver=lambda _host, _port: resolver_records(*addresses))
                with self.assertRaises(FetchBlocked):
                    fetcher.resolve_public_url("https://example.test/")

    def test_dns_answer_set_is_bounded(self) -> None:
        addresses = tuple(f"8.8.8.{last_octet}" for last_octet in range(1, 18))
        fetcher = SafeHTTPSFetcher(resolver=lambda _host, _port: resolver_records(*addresses))
        with self.assertRaises(FetchBlocked):
            fetcher.resolve_public_url("https://example.test/")

    def test_dns_failure_and_malformed_records_fail_closed(self) -> None:
        def failed_resolver(_hostname: str, _port: int) -> list[tuple[object, ...]]:
            raise socket.gaierror("fixture DNS failure")

        with self.assertRaises(FetchFailed):
            SafeHTTPSFetcher(resolver=failed_resolver).resolve_public_url("https://example.test/")
        with self.assertRaises(FetchBlocked):
            SafeHTTPSFetcher(resolver=lambda _host, _port: [(socket.AF_INET,) ]).resolve_public_url(
                "https://example.test/"
            )
        with self.assertRaises(FetchBlocked):
            SafeHTTPSFetcher(resolver=lambda _host, _port: []).resolve_public_url("https://example.test/")

    def test_dns_lookup_has_a_timeout_and_releases_its_fixture_worker(self) -> None:
        release = threading.Event()
        finished = threading.Event()

        def slow_resolver(_hostname: str, _port: int) -> list[tuple[object, ...]]:
            try:
                release.wait(timeout=2)
                return resolver_records(PUBLIC_IP)
            finally:
                finished.set()

        fetcher = SafeHTTPSFetcher(resolver=slow_resolver, socket_timeout_seconds=0.2)
        with self.assertRaises(FetchFailed):
            fetcher.resolve_public_url("https://slow.example.test/")
        release.set()
        self.assertTrue(finished.wait(timeout=1))

    def test_tls_uses_pinned_ip_and_original_hostname_for_certificate_validation(self) -> None:
        target = SafeHTTPSFetcher(resolver=fixed_public_resolver).resolve_public_url(
            "https://www.example.test/"
        )
        default_context_connection = _PinnedHTTPSConnection(target, target.addresses[0], 2.5)
        self.assertTrue(default_context_connection._context.check_hostname)
        self.assertEqual(default_context_connection._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(default_context_connection._context.minimum_version, ssl.TLSVersion.TLSv1_2)
        default_context_connection.close()

        raw_socket = MagicMock()
        tls_socket = MagicMock()
        context = MagicMock()
        context.wrap_socket.return_value = tls_socket
        with (
            patch("app.web_fetch.ssl.create_default_context", return_value=context) as make_context,
            patch("app.web_fetch.socket.create_connection", return_value=raw_socket) as create_connection,
        ):
            connection = _PinnedHTTPSConnection(target, target.addresses[0], 2.5)
            connection.connect()
        make_context.assert_called_once_with(purpose=ssl.Purpose.SERVER_AUTH)
        self.assertEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
        context.set_alpn_protocols.assert_called_once_with(["http/1.1"])
        create_connection.assert_called_once_with((PUBLIC_IP, 443), timeout=2.5)
        context.wrap_socket.assert_called_once_with(raw_socket, server_hostname="www.example.test")
        self.assertIs(connection.sock, tls_socket)
        connection.close()

    def test_fetch_follows_and_revalidates_redirect_then_returns_text_only_projection(self) -> None:
        calls: list[tuple[str, int]] = []

        def resolver(hostname: str, port: int) -> list[tuple[object, ...]]:
            calls.append((hostname, port))
            address = PUBLIC_IP if hostname == "source.example.test" else SECOND_PUBLIC_IP
            return resolver_records(address)

        body = (
            b"<!doctype html><html><head><title>Fixture page</title>"
            b"<script>title-side script</script></head><body><main>"
            b"<h1>Visible heading</h1><p>Visible &amp; helpful.</p>"
            b"<script>EXTERNAL SCRIPT SECRET</script><style>CSS SECRET</style>"
            b"<noscript>NOSCRIPT SECRET</noscript><iframe>IFRAME SECRET</iframe>"
            b"<svg>SVG SECRET</svg><template>TEMPLATE SECRET</template>"
            b"<object>OBJECT SECRET</object></main></body></html>"
        )
        responses = [
            FakeResponse(status=302, headers=[("lOcAtIoN", "https://article.example.test/articles/caf%C3%A9?source=fixture")]),
            html_response(body, content_type='Text/HTML; charset="utf-8"'),
        ]
        fetcher = SafeHTTPSFetcher(resolver=resolver)
        with fixture_transport(responses) as transport:
            page = fetcher.fetch("https://source.example.test/start?private=query")

        self.assertEqual(calls, [("source.example.test", 443), ("article.example.test", 443)])
        self.assertEqual(len(transport.connections), 2)
        final_connection = transport.connections[1]
        self.assertEqual(final_connection.address, SECOND_PUBLIC_IP)
        self.assertEqual(final_connection.method, "GET")
        self.assertEqual(final_connection.request_target, "/articles/caf%C3%A9?source=fixture")
        self.assertTrue(final_connection.skip_host)
        self.assertTrue(final_connection.skip_accept_encoding)
        self.assertEqual(
            sum(name.lower() == "host" for name, _value in final_connection.request_headers), 1
        )
        request_header_names = {name.lower() for name, _value in final_connection.request_headers}
        self.assertEqual(
            request_header_names,
            {"host", "user-agent", "accept", "accept-encoding", "connection"},
        )
        self.assertNotIn("cookie", request_header_names)
        self.assertNotIn("authorization", request_header_names)
        self.assertIn(("Host", "article.example.test"), final_connection.request_headers)
        self.assertIn(("Accept-Encoding", "identity"), final_connection.request_headers)

        self.assertEqual(page.url, "https://article.example.test/articles/caf%C3%A9")
        self.assertNotIn("source=fixture", page.url)
        self.assertNotIn("private=query", page.url)
        self.assertEqual(page.title, "Fixture page")
        self.assertIn("Visible heading", page.text)
        self.assertIn("Visible & helpful.", page.text)
        for hidden in (
            "EXTERNAL SCRIPT SECRET",
            "CSS SECRET",
            "NOSCRIPT SECRET",
            "IFRAME SECRET",
            "SVG SECRET",
            "TEMPLATE SECRET",
            "OBJECT SECRET",
            "title-side script",
        ):
            self.assertNotIn(hidden, page.text + page.title)
        self.assertNotIn("<html", page.text)
        self.assertEqual(page.content_type, "text/html")
        self.assertEqual(page.bytes_received, len(body))
        self.assertEqual(page.content_sha256, hashlib.sha256(body).hexdigest())
        self.assertEqual(page.redirects, 1)
        self.assertEqual(page.trust, "untrusted_external")
        self.assertTrue(page.fetched_at.endswith("+00:00"))

    def test_plain_text_is_normalized_and_capped(self) -> None:
        body = b"hello\nworld and more"
        fetcher = SafeHTTPSFetcher(resolver=fixed_public_resolver, max_text_chars=8)
        with fixture_transport(
            [FakeResponse(headers=[("content-type", "text/plain; charset=utf-8")], body=body)]
        ):
            page = fetcher.fetch("https://example.test/plain")
        self.assertEqual(page.text, "hello wo")
        self.assertEqual(page.title, "")
        self.assertEqual(page.content_type, "text/plain")

    def test_visible_html_text_is_capped_and_script_only_pages_fail(self) -> None:
        fetcher = SafeHTTPSFetcher(resolver=fixed_public_resolver, max_text_chars=4)
        with fixture_transport([html_response(b"<p>abcdefgh</p>")]):
            page = fetcher.fetch("https://example.test/long")
        self.assertTrue(page.text.startswith("abc"))
        self.assertLessEqual(len(page.text), 4)
        with fixture_transport([html_response(b"<script>no visible text</script>")]):
            with self.assertRaises(FetchFailed):
                fetcher.fetch("https://example.test/empty")

    def test_missing_malformed_or_disallowed_content_types_are_rejected(self) -> None:
        responses = (
            FakeResponse(body=b"plain body"),
            FakeResponse(headers=[("Content-Type", "application/pdf")], body=b"pdf"),
            FakeResponse(headers=[("Content-Type", "nonsense")], body=b"body"),
            FakeResponse(headers=[("Content-Type", "text/html, application/json")], body=b"body"),
            FakeResponse(headers=[("Content-Type", "text/html; charset=" + "x" * 600)], body=b"body"),
        )
        for index, response in enumerate(responses):
            with self.subTest(index=index), fixture_transport([response]):
                fetcher = SafeHTTPSFetcher(resolver=fixed_public_resolver)
                with self.assertRaises(FetchBlocked):
                    fetcher.fetch("https://example.test/resource")
                self.assertEqual(response.read_calls, [])

    def test_duplicate_ambiguous_and_invalid_response_headers_are_rejected(self) -> None:
        invalid_headers = (
            [("Content-Type", "text/html"), ("content-type", "text/plain")],
            [("Content-Type", "text/plain"), ("Content-Length", "2"), ("content-length", "2")],
            [("Content-Type", "text/plain"), ("Content-Length", "-1")],
            [("Content-Type", "text/plain"), ("Content-Length", "+1")],
            [("Content-Type", "text/plain"), ("Content-Length", "999999999999999999999999")],
            [("Content-Type", "text/plain"), ("Content-Length", "2"), ("Transfer-Encoding", "chunked")],
            [("Content-Type", "text/plain"), ("Transfer-Encoding", "gzip")],
            [("Content-Type", "text/plain"), ("Content-Encoding", "gzip")],
        )
        for headers in invalid_headers:
            with self.subTest(headers=headers):
                response = FakeResponse(headers=headers, body=b"x")
                fetcher = SafeHTTPSFetcher(resolver=fixed_public_resolver)
                with fixture_transport([response]):
                    with self.assertRaises(FetchBlocked):
                        fetcher.fetch("https://example.test/resource")
                self.assertEqual(response.read_calls, [])

    def test_response_size_limits_apply_to_headers_and_streamed_body(self) -> None:
        fetcher = SafeHTTPSFetcher(resolver=fixed_public_resolver, max_response_bytes=5)
        too_large_by_header = FakeResponse(
            headers=[("Content-Type", "text/plain"), ("Content-Length", "6")], body=b"x" * 6
        )
        with fixture_transport([too_large_by_header]):
            with self.assertRaises(FetchBlocked):
                fetcher.fetch("https://example.test/header-limit")
        self.assertEqual(too_large_by_header.read_calls, [])

        too_large_stream = FakeResponse(headers=[("Content-Type", "text/plain")], body=b"abcdef")
        with fixture_transport([too_large_stream]):
            with self.assertRaises(FetchBlocked):
                fetcher.fetch("https://example.test/stream-limit")
        self.assertEqual(too_large_stream.read_calls, [6])

    def test_non_success_status_and_unsupported_http_version_fail_closed(self) -> None:
        with fixture_transport([FakeResponse(status=404, headers=[("Content-Type", "text/plain")])]):
            with self.assertRaises(FetchFailed):
                SafeHTTPSFetcher(resolver=fixed_public_resolver).fetch("https://example.test/missing")
        response = html_response(b"<p>hello</p>")
        response.version = 20
        with fixture_transport([response]):
            with self.assertRaises(FetchBlocked):
                SafeHTTPSFetcher(resolver=fixed_public_resolver).fetch("https://example.test/http2")
        self.assertEqual(response.read_calls, [])

    def test_redirect_to_http_credentials_or_loopback_is_blocked_before_second_request(self) -> None:
        locations = (
            "http://example.test/insecure",
            "https://user@example.test/private",
            "https://127.0.0.1/admin",
            "https://[::1]/admin",
        )
        for location in locations:
            with self.subTest(location=location):
                resolver_calls: list[str] = []

                def resolver(hostname: str, _port: int) -> list[tuple[object, ...]]:
                    resolver_calls.append(hostname)
                    return resolver_records(PUBLIC_IP)

                fetcher = SafeHTTPSFetcher(resolver=resolver)
                redirect = FakeResponse(status=302, headers=[("Location", location)])
                with fixture_transport([redirect]) as transport:
                    with self.assertRaises(FetchBlocked):
                        fetcher.fetch("https://example.test/start")
                self.assertEqual(len(transport.connections), 1)
                self.assertEqual(resolver_calls, ["example.test"])

    def test_redirect_target_dns_answers_are_rechecked(self) -> None:
        calls: list[str] = []

        def resolver(hostname: str, _port: int) -> list[tuple[object, ...]]:
            calls.append(hostname)
            return resolver_records("10.0.0.10" if hostname == "private.example.test" else PUBLIC_IP)

        fetcher = SafeHTTPSFetcher(resolver=resolver)
        redirect = FakeResponse(status=302, headers=[("Location", "https://private.example.test/")])
        with fixture_transport([redirect]) as transport:
            with self.assertRaises(FetchBlocked):
                fetcher.fetch("https://example.test/start")
        self.assertEqual(calls, ["example.test", "private.example.test"])
        self.assertEqual(len(transport.connections), 1)

    def test_redirects_are_bounded_and_must_have_a_location(self) -> None:
        fetcher = SafeHTTPSFetcher(resolver=fixed_public_resolver, max_redirects=1)
        responses = [
            FakeResponse(status=302, headers=[("Location", "/next")]),
            FakeResponse(status=307, headers=[("Location", "/again")]),
        ]
        with fixture_transport(responses) as transport:
            with self.assertRaises(FetchBlocked):
                fetcher.fetch("https://example.test/start")
        self.assertEqual(len(transport.connections), 2)

        missing_location = FakeResponse(status=301, headers=[])
        with fixture_transport([missing_location]) as transport:
            with self.assertRaises(FetchBlocked):
                SafeHTTPSFetcher(resolver=fixed_public_resolver).fetch("https://example.test/start")
        self.assertEqual(len(transport.connections), 1)

    def test_total_deadline_limits_socket_and_body_read(self) -> None:
        fetcher = SafeHTTPSFetcher(total_timeout_seconds=1)
        response = html_response(b"<p>deadline</p>")
        with (
            fixture_transport([response]) as transport,
            patch("app.web_fetch.monotonic", side_effect=[0.0, 0.0, 0.5, 1.0]),
        ):
            with self.assertRaises(FetchFailed):
                fetcher.fetch(f"https://{PUBLIC_IP}/deadline")
        self.assertEqual(len(transport.connections), 1)
        self.assertEqual(transport.connections[0].timeout, 1.0)
        self.assertIn(0.5, transport.connections[0].sock.timeouts)
        self.assertEqual(response.read_calls, [])

    def test_transport_failure_is_reported_without_network_fallback(self) -> None:
        fetcher = SafeHTTPSFetcher(resolver=fixed_public_resolver)
        with fixture_transport([OSError("offline fixture failure")]) as transport:
            with self.assertRaises(FetchFailed):
                fetcher.fetch("https://example.test/offline")
        self.assertEqual(len(transport.connections), 1)
        self.assertTrue(transport.connections[0].closed)


if __name__ == "__main__":
    unittest.main()
