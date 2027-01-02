"""Read one public web page for a task step (roadmap stage 2: a tool the loop can propose).

The page is external text: it is returned as data and never as instructions. Safety rules, in code:
- only http and https, no user name or password in the address, short addresses only;
- every address the name resolves to must be public (no loopback, private, link-local or reserved);
- redirects are followed only when each target passes the same checks, up to a fixed count;
- text and HTML only, a size limit, a timeout; scripts and styles are dropped.
"""

from __future__ import annotations

import ipaddress
import socket
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

MAX_URL_CHARS = 500
MAX_BYTES = 1_000_000
MAX_TEXT_CHARS = 4000
TIMEOUT_SECONDS = 10.0
MAX_REDIRECTS = 3
ALLOWED_TYPES = frozenset({"text/html", "text/plain"})
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template"})


class WebReadError(RuntimeError):
    """A fixed code only; provider or network text never reaches the owner or the journal."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def check_url(value: Any) -> str:
    """Syntax check, done when the step is planned. Raises ValueError for a bad address."""

    if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_URL_CHARS or "\x00" in value:
        raise ValueError("Address must be a short http or https link.")
    address = value.strip()
    parts = urlsplit(address)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("Address must be a short http or https link.")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Address must not contain a user name or password.")
    return address


def _public_address(host: str) -> None:
    """Refuse the page when any address of the host is not public."""

    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        raise WebReadError("page_unreachable") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        mapped = getattr(ip, "ipv4_mapped", None)
        if (mapped or ip).is_global is False:
            raise WebReadError("address_not_public")


class _PageText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._parts: list[str] = []
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list) -> None:  # noqa: ARG002
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skip:
            self._parts.append(data)

    def text(self) -> str:
        return " ".join(" ".join(self._parts).split())


def _extract(body: str, content_type: str) -> tuple[str, str]:
    if content_type == "text/plain":
        return "", " ".join(body.split())
    parser = _PageText()
    parser.feed(body)
    parser.close()
    return " ".join(parser.title.split())[:200], parser.text()


def fetch_public_page(url: str, transport: httpx.BaseTransport | None = None) -> dict[str, str]:
    """Return {url, title, text} for one public page. Raises WebReadError with a fixed code."""

    try:
        current = check_url(url)
    except ValueError:
        raise WebReadError("bad_address") from None
    for _ in range(MAX_REDIRECTS + 1):
        _public_address(urlsplit(current).hostname or "")
        try:
            with httpx.Client(
                timeout=TIMEOUT_SECONDS, follow_redirects=False, transport=transport,
                headers={"User-Agent": "AIC-read/1"},
            ) as client:
                with client.stream("GET", current) as response:
                    if response.is_redirect:
                        target = response.headers.get("location", "")
                        try:
                            current = check_url(urljoin(current, target))
                        except ValueError:
                            raise WebReadError("page_redirect_refused") from None
                        continue
                    if response.status_code >= 400:
                        raise WebReadError("page_http_error")
                    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    if content_type not in ALLOWED_TYPES:
                        raise WebReadError("page_type_refused")
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_BYTES:
                            raise WebReadError("page_too_large")
                    text_body = bytes(body).decode(response.encoding or "utf-8", errors="replace")
        except httpx.HTTPError:
            raise WebReadError("page_unreachable") from None
        title, text = _extract(text_body, content_type)
        return {"url": current, "title": title, "text": text[:MAX_TEXT_CHARS]}
    raise WebReadError("too_many_redirects")
