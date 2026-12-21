from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import Message
from html.parser import HTMLParser
import hashlib
import http.client
import ipaddress
import queue
import re
import socket
import ssl
from threading import BoundedSemaphore, Thread
from time import monotonic
from typing import Any, Callable
from urllib.parse import parse_qsl, quote, urljoin, urlsplit, urlunsplit


_ALLOWED_MEDIA_TYPES = {"text/html", "application/xhtml+xml", "text/plain"}
_CRITICAL_RESPONSE_HEADERS = {"content-type", "content-length", "content-encoding", "transfer-encoding", "location"}
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home", ".home.arpa", ".lan")
_BLOCKED_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "metadata",
    "metadata.google.internal",
    "metadata.google",
    "metadata.azure.internal",
    "metadata.azure.com",
}
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x20\x7f]")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
_BAD_PERCENT_ESCAPE_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_SENSITIVE_QUERY_KEYS = {
    "accesskey", "accesstoken", "apikey", "authorization", "auth", "awsaccesskeyid", "bearer",
    "clientsecret", "code", "cookie", "credential", "credentials", "googleaccessid", "jwt", "key",
    "oauthcode", "password", "passwd", "privatekey", "secret", "secretkey", "session", "sessionid",
    "sessiontoken", "samlresponse", "sid", "sig", "signature", "state", "token", "xamzcredential",
    "xamzsecuritytoken", "xamzsignature", "xgoogcredential", "xgoogsignature",
}
_SPACE_RE = re.compile(r"\s+")
_REDIRECT_LIMIT = 5


class FetchBlocked(ValueError):
    """The target or response violates the public HTTPS fetch policy."""


class FetchFailed(RuntimeError):
    """A public page could not be fetched within the configured bounds."""


@dataclass(frozen=True, slots=True)
class ValidatedTarget:
    url: str
    hostname: str
    port: int
    request_target: str
    host_header: str
    addresses: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FetchedPage:
    """Text-only projection of an untrusted public page; never an HTML archive."""

    url: str
    title: str
    text: str
    content_type: str
    fetched_at: str
    content_sha256: str
    bytes_received: int
    redirects: int
    trust: str = "untrusted_external"


def _system_resolver(hostname: str, port: int) -> list[tuple[Any, ...]]:
    return socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)


def _response_headers(response: http.client.HTTPResponse) -> dict[str, str]:
    """Normalize only policy-relevant headers and reject ambiguous duplicates."""
    headers: dict[str, str] = {}
    for name, value in response.getheaders():
        key = name.strip().lower()
        if key not in _CRITICAL_RESPONSE_HEADERS:
            continue
        if key in headers:
            raise FetchBlocked(f"Remote page supplied duplicate {key} headers.")
        headers[key] = value.strip()
    return headers


def _content_type_and_charset(headers: dict[str, str]) -> tuple[str, str]:
    raw_content_type = headers.get("content-type", "").strip()
    if not raw_content_type or len(raw_content_type) > 512:
        raise FetchBlocked("Remote page must supply a bounded content type.")
    media_type = raw_content_type.split(";", 1)[0].strip().lower()
    if media_type not in _ALLOWED_MEDIA_TYPES:
        raise FetchBlocked("Only HTML, XHTML and plain-text responses are accepted.")
    message = Message()
    message["content-type"] = raw_content_type
    return media_type, message.get_content_charset() or "utf-8"


def _query_contains_sensitive_key(query: str) -> bool:
    try:
        parameters = parse_qsl(query.replace(";", "&"), keep_blank_values=True, max_num_fields=64)
    except ValueError:
        return True
    return any(re.sub(r"[^a-z0-9]", "", key.lower()) in _SENSITIVE_QUERY_KEYS for key, _ in parameters)


def _is_public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if getattr(address, "ipv4_mapped", None) is not None:
        address = address.ipv4_mapped
    return bool(
        address.is_global
        and not address.is_loopback
        and not address.is_private
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


class _VisibleTextParser(HTMLParser):
    _SKIP_TAGS = {"head", "script", "style", "noscript", "svg", "template", "iframe", "object"}
    _VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"
    }
    _BLOCK_TAGS = {
        "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt", "fieldset", "figcaption",
        "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main",
        "nav", "ol", "p", "pre", "section", "table", "td", "th", "tr", "ul",
    }

    def __init__(self, max_chars: int) -> None:
        super().__init__(convert_charrefs=True)
        self.max_chars = max_chars
        self._text: list[str] = []
        self._title: list[str] = []
        self._skip_stack: list[str] = []
        self._inside_title = False
        self._title_size = 0
        self._size = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        tag = tag.lower()
        if tag == "title" and (not self._skip_stack or self._skip_stack == ["head"]):
            self._inside_title = True
            self._skip_stack.append(tag)
            return
        if self._skip_stack:
            if tag not in self._VOID_TAGS:
                self._skip_stack.append(tag)
            return
        if tag in self._SKIP_TAGS:
            if tag not in self._VOID_TAGS:
                self._skip_stack.append(tag)
            return
        if tag in self._BLOCK_TAGS:
            self._append_text("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._skip_stack:
            if tag == "title":
                self._inside_title = False
            for index in range(len(self._skip_stack) - 1, -1, -1):
                if self._skip_stack[index] == tag:
                    del self._skip_stack[index:]
                    break
            return
        if tag in self._BLOCK_TAGS:
            self._append_text("\n")

    def handle_data(self, data: str) -> None:
        if self._inside_title:
            if self._skip_stack and self._skip_stack[-1] == "title" and self._title_size < 500:
                clipped = data[: 500 - self._title_size]
                self._title.append(clipped)
                self._title_size += len(clipped)
        elif not self._skip_stack:
            self._append_text(data)

    def _append_text(self, value: str) -> None:
        if self._size >= self.max_chars:
            return
        clipped = value[: self.max_chars - self._size]
        self._text.append(clipped)
        self._size += len(clipped)

    def result(self) -> tuple[str, str]:
        title = _SPACE_RE.sub(" ", " ".join(self._title)).strip()[:250]
        text = _SPACE_RE.sub(" ", " ".join(self._text)).strip()[: self.max_chars]
        return title, text


def _extract_text(body: bytes, media_type: str, charset: str, max_chars: int) -> tuple[str, str]:
    try:
        decoded = body.decode(charset, errors="replace")
    except LookupError:
        decoded = body.decode("utf-8", errors="replace")
    if media_type == "text/plain":
        text = _SPACE_RE.sub(" ", decoded).strip()[:max_chars]
        return "", text
    parser = _VisibleTextParser(max_chars=max_chars)
    try:
        parser.feed(decoded)
        parser.close()
    except Exception as exc:
        raise FetchBlocked("Page markup could not be safely parsed.") from exc
    return parser.result()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection to a previously vetted IP, with original-host TLS verification."""

    def __init__(self, target: ValidatedTarget, address: str, timeout: float) -> None:
        context = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.set_alpn_protocols(["http/1.1"])
        super().__init__(host=target.hostname, port=target.port, timeout=timeout, context=context)
        self._pinned_address = address
        self._tls_hostname = target.hostname

    def connect(self) -> None:
        raw = socket.create_connection((self._pinned_address, self.port), timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self._tls_hostname)
        except Exception:
            raw.close()
            raise


class SafeHTTPSFetcher:
    """Bounded public HTTPS GET with pinned DNS results and no proxy/cookie support.

    This class is intentionally not wired into the AIC API or the default search
    provider. Instantiating it does not issue a request; `fetch` is an explicit
    network operation and is currently exercised only through offline fixtures.
    """

    def __init__(
        self,
        *,
        max_response_bytes: int = 512_000,
        max_text_chars: int = 20_000,
        socket_timeout_seconds: float = 5.0,
        total_timeout_seconds: float = 15.0,
        max_redirects: int = 3,
        resolver: Callable[[str, int], list[tuple[Any, ...]]] | None = None,
    ) -> None:
        if not 1 <= max_response_bytes <= 2_000_000:
            raise ValueError("max_response_bytes must be between 1 and 2,000,000.")
        if not 1 <= max_text_chars <= 100_000:
            raise ValueError("max_text_chars must be between 1 and 100,000.")
        if not 0.2 <= socket_timeout_seconds <= 30:
            raise ValueError("socket_timeout_seconds must be between 0.2 and 30.")
        if not 1 <= total_timeout_seconds <= 60:
            raise ValueError("total_timeout_seconds must be between 1 and 60.")
        if not 0 <= max_redirects <= _REDIRECT_LIMIT:
            raise ValueError(f"max_redirects must be between 0 and {_REDIRECT_LIMIT}.")
        self.max_response_bytes = max_response_bytes
        self.max_text_chars = max_text_chars
        self.socket_timeout_seconds = socket_timeout_seconds
        self.total_timeout_seconds = total_timeout_seconds
        self.max_redirects = max_redirects
        self._resolver = resolver or _system_resolver
        self._resolver_slots = BoundedSemaphore(2)

    def resolve_public_url(self, url: str, *, deadline: float | None = None) -> ValidatedTarget:
        """Validate HTTPS and DNS answers without opening a network connection."""
        if not isinstance(url, str) or not url or len(url) > 2048 or _CONTROL_CHARS_RE.search(url):
            raise FetchBlocked("URL is invalid or exceeds the size limit.")
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError as exc:
            raise FetchBlocked("URL is malformed.") from exc
        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or "#" in url
            or port not in {None, 443}
        ):
            raise FetchBlocked("Only credential-free public HTTPS URLs on port 443 are allowed.")
        if _BAD_PERCENT_ESCAPE_RE.search(parsed.path) or _BAD_PERCENT_ESCAPE_RE.search(parsed.query):
            raise FetchBlocked("URL contains an invalid percent escape.")
        if _query_contains_sensitive_key(parsed.query):
            raise FetchBlocked("Credential-like or excessive query parameters are not allowed.")

        raw_hostname = parsed.hostname
        if raw_hostname.endswith("."):
            raw_hostname = raw_hostname[:-1]
        hostname_lower = raw_hostname.lower()
        if (
            not hostname_lower
            or hostname_lower.endswith(".")
            or hostname_lower in _BLOCKED_HOSTS
            or hostname_lower.endswith(_BLOCKED_HOST_SUFFIXES)
        ):
            raise FetchBlocked("Local and metadata hostnames are not allowed or are malformed.")
        try:
            hostname = raw_hostname.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise FetchBlocked("URL hostname is invalid.") from exc
        if hostname.endswith("."):
            hostname = hostname[:-1]
        if (
            not hostname
            or hostname.endswith(".")
            or "%" in hostname
            or hostname in _BLOCKED_HOSTS
            or hostname.endswith(_BLOCKED_HOST_SUFFIXES)
        ):
            raise FetchBlocked("Local and metadata hostnames are not allowed or are malformed.")

        literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None
        try:
            literal = ipaddress.ip_address(hostname)
        except ValueError:
            literal = None
        if literal is not None:
            addresses = [str(literal)]
        else:
            labels = hostname.split(".")
            if len(hostname) > 253 or any(
                len(label) > 63 or not _HOST_LABEL_RE.fullmatch(label) for label in labels
            ):
                raise FetchBlocked("URL hostname is invalid.")
            addresses = self._resolve_host(hostname, deadline=deadline)
        if not addresses or len(addresses) > 16:
            raise FetchBlocked("Hostname did not resolve to a bounded set of addresses.")
        if any(not _is_public_address(address) for address in addresses):
            raise FetchBlocked("Every resolved address must be globally routable.")

        try:
            path = quote(parsed.path or "/", safe="/:@!$&'()*+,;=-._~%")
            query = quote(parsed.query, safe="/?:@!$&'()*+,;=-._~%")
        except UnicodeError as exc:
            raise FetchBlocked("URL request target is invalid.") from exc
        request_target = path + (f"?{query}" if query else "")
        if _CONTROL_CHARS_RE.search(request_target) or not request_target.startswith("/"):
            raise FetchBlocked("URL request target is invalid.")
        if ":" in hostname:
            host_header = f"[{hostname}]"
        else:
            host_header = hostname
        clean_url = urlunsplit(("https", host_header, path, query, ""))
        return ValidatedTarget(
            url=clean_url,
            hostname=hostname,
            port=443,
            request_target=request_target,
            host_header=host_header,
            addresses=tuple(dict.fromkeys(addresses)),
        )

    def _resolve_host(self, hostname: str, *, deadline: float | None) -> list[str]:
        if not self._resolver_slots.acquire(blocking=False):
            raise FetchFailed("DNS resolver is busy; retry later.")
        result_queue: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

        def lookup() -> None:
            try:
                value: tuple[bool, Any] = (True, self._resolver(hostname, 443))
            except Exception:
                value = (False, None)
            finally:
                self._resolver_slots.release()
            try:
                result_queue.put_nowait(value)
            except queue.Full:
                pass

        Thread(target=lookup, name="aic-safe-dns", daemon=True).start()
        wait_seconds = self.socket_timeout_seconds
        if deadline is not None:
            wait_seconds = min(wait_seconds, deadline - monotonic())
        if wait_seconds <= 0:
            raise FetchFailed("Web fetch exceeded its time limit.")
        try:
            succeeded, result = result_queue.get(timeout=wait_seconds)
        except queue.Empty as exc:
            raise FetchFailed("DNS lookup exceeded its time limit.") from exc
        if not succeeded:
            raise FetchFailed("DNS lookup failed.")

        addresses: list[str] = []
        try:
            for record in result:
                sockaddr = record[4]
                address = str(sockaddr[0]).split("%", 1)[0]
                if address not in addresses:
                    addresses.append(address)
        except (IndexError, TypeError) as exc:
            raise FetchBlocked("DNS resolver returned an invalid address record.") from exc
        return addresses

    def fetch(self, url: str) -> FetchedPage:
        deadline = monotonic() + self.total_timeout_seconds
        current_url = url
        redirects = 0
        while True:
            target = self.resolve_public_url(current_url, deadline=deadline)
            status, headers, body = self._request_once(target, deadline=deadline)
            if status in _REDIRECT_CODES:
                location = headers.get("location")
                if not location or redirects >= self.max_redirects:
                    raise FetchBlocked("Redirect is missing a location or exceeds the redirect limit.")
                current_url = urljoin(target.url, location)
                redirects += 1
                continue
            if status != 200:
                raise FetchFailed("Remote page returned a non-success status.")

            media_type, charset = _content_type_and_charset(headers)
            content_encoding = headers.get("content-encoding", "identity").strip().lower()
            if content_encoding not in {"", "identity"}:
                raise FetchBlocked("Compressed response bodies are not accepted.")
            title, text = _extract_text(body, media_type, charset, self.max_text_chars)
            if not text:
                raise FetchFailed("Remote page contained no extractable text.")
            display_url = urlunsplit(("https", target.host_header, urlsplit(target.url).path or "/", "", ""))
            return FetchedPage(
                url=display_url,
                title=title,
                text=text,
                content_type=media_type,
                fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                content_sha256=hashlib.sha256(body).hexdigest(),
                bytes_received=len(body),
                redirects=redirects,
            )

    def _request_once(self, target: ValidatedTarget, *, deadline: float) -> tuple[int, dict[str, str], bytes]:
        last_error: Exception | None = None
        for address in target.addresses:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise FetchFailed("Web fetch exceeded its time limit.")
            timeout = min(self.socket_timeout_seconds, remaining)
            connection = _PinnedHTTPSConnection(target, address, timeout)
            try:
                connection.putrequest(
                    "GET", target.request_target, skip_host=True, skip_accept_encoding=True
                )
                connection.putheader("Host", target.host_header)
                connection.putheader("User-Agent", "AIC-Local-Research/0.1")
                connection.putheader("Accept", "text/html, application/xhtml+xml, text/plain;q=0.9")
                connection.putheader("Accept-Encoding", "identity")
                connection.putheader("Connection", "close")
                connection.endheaders()
                remaining = deadline - monotonic()
                if remaining <= 0 or connection.sock is None:
                    raise FetchFailed("Web fetch exceeded its time limit.")
                connection.sock.settimeout(min(self.socket_timeout_seconds, remaining))
                response = connection.getresponse()
                headers = _response_headers(response)
                if response.status in _REDIRECT_CODES:
                    return response.status, headers, b""
                if response.status != 200:
                    return response.status, headers, b""
                self._check_response_headers(response, headers)
                body = self._read_limited(response, connection, deadline)
                return response.status, headers, body
            except (FetchBlocked, FetchFailed):
                raise
            except (OSError, http.client.HTTPException, ssl.SSLError, TimeoutError) as exc:
                last_error = exc
            finally:
                connection.close()
        if monotonic() >= deadline:
            raise FetchFailed("Web fetch exceeded its time limit.") from last_error
        raise FetchFailed("Remote page could not be fetched safely.") from last_error

    def _check_response_headers(self, response: http.client.HTTPResponse, headers: dict[str, str]) -> None:
        content_length = headers.get("content-length")
        if content_length is not None:
            if not content_length.isascii() or not content_length.isdecimal() or len(content_length) > 20:
                raise FetchBlocked("Remote page supplied an invalid content length.")
            length = int(content_length)
            if length > self.max_response_bytes:
                raise FetchBlocked("Remote page exceeded the response-size limit.")
        transfer_encoding = headers.get("transfer-encoding", "").strip().lower()
        if transfer_encoding not in {"", "chunked"}:
            raise FetchBlocked("Unsupported transfer encoding.")
        if content_length is not None and transfer_encoding:
            raise FetchBlocked("Ambiguous content length and transfer encoding are not accepted.")
        content_encoding = headers.get("content-encoding", "identity").strip().lower()
        if content_encoding not in {"", "identity"}:
            raise FetchBlocked("Compressed response bodies are not accepted.")
        _content_type_and_charset(headers)
        if response.version not in {10, 11}:
            raise FetchBlocked("Only HTTP/1.x responses are accepted.")

    def _read_limited(
        self,
        response: http.client.HTTPResponse,
        connection: _PinnedHTTPSConnection,
        deadline: float,
    ) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise FetchFailed("Web fetch exceeded its time limit while reading the response.")
            if connection.sock is not None:
                connection.sock.settimeout(min(self.socket_timeout_seconds, remaining))
            amount = min(16_384, self.max_response_bytes + 1 - total)
            try:
                chunk = response.read1(amount)
            except (OSError, http.client.HTTPException, TimeoutError) as exc:
                raise FetchFailed("Remote page could not be read within its time limit.") from exc
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > self.max_response_bytes:
                raise FetchBlocked("Remote page exceeded the response-size limit.")
        return b"".join(chunks)
