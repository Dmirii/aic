from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import ipaddress
import json
import re
from threading import Lock
from time import monotonic
from typing import Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx


StoragePermission = Literal["allowed", "temporary", "unknown", "not_applicable"]
_LANGUAGE_TAG_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True, slots=True)
class SearchRequest:
    """Validated provider-neutral public-search request."""

    query: str
    max_results: int = 5
    language: str | None = None

    def __post_init__(self) -> None:
        query = self.query.strip()
        if not query:
            raise ValueError("Search query must not be blank.")
        if len(query) > 500:
            raise ValueError("Search query exceeds the 500-character limit.")
        if not 1 <= self.max_results <= 20:
            raise ValueError("max_results must be between 1 and 20.")
        if self.language is not None and (len(self.language) > 35 or not _LANGUAGE_TAG_RE.fullmatch(self.language)):
            raise ValueError("language must be a short BCP-47 language tag.")
        object.__setattr__(self, "query", query)


@dataclass(frozen=True, slots=True)
class SearchResult:
    title: str
    url: str
    snippet: str
    published_at: str | None = None


@dataclass(frozen=True, slots=True)
class SearchResponse:
    provider_id: str
    retrieved_at: datetime = field(default_factory=_utc_now)
    results: tuple[SearchResult, ...] = ()
    storage_permission: StoragePermission = "unknown"
    billing_units: float | None = None


@dataclass(frozen=True, slots=True)
class ImageResult:
    """One public image candidate: a direct https image URL plus its source page."""

    title: str
    page_url: str
    image_url: str


def _is_public_https_url(value: object, *, maximum: int = 2048) -> bool:
    if not isinstance(value, str) or not value or len(value) > maximum or any(c.isspace() for c in value):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    host = parts.hostname
    if parts.scheme != "https" or not host or host in {"localhost"} or host.endswith(".local"):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return False  # IP literals are never accepted for remote images


@runtime_checkable
class SearchProvider(Protocol):
    """Replaceable search boundary; implementing it does not activate live search."""

    provider_id: str

    def search(self, request: SearchRequest) -> SearchResponse: ...

    def close(self) -> None: ...


class SearchUnavailable(RuntimeError):
    """Raised while no live search provider has been explicitly selected."""


class DisabledSearchProvider:
    """Safe default. No DNS lookup, network request, or provider account is used."""

    provider_id = "disabled"

    def search(self, request: SearchRequest) -> SearchResponse:
        del request
        raise SearchUnavailable("Live search is disabled; no SearchProvider has been selected.")

    def close(self) -> None:
        return None


class SearXNGSearchProvider:
    """Loopback-only SearXNG JSON search adapter.

    The adapter talks to an owner-run local instance only. It uses POST so the
    query is not placed in this local HTTP request's URL, refuses redirects and
    ambient proxies, and bounds the response before JSON decoding. SearXNG may
    then forward the query to its separately configured upstream engines.
    """

    provider_id = "searxng"
    _MAX_RESPONSE_BYTES = 1_000_000
    _HEALTH_TTL_SECONDS = 10.0

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8888",
        *,
        timeout_seconds: float = 8.0,
        transport: httpx.BaseTransport | None = None,
        safesearch: int = 0,
    ) -> None:
        if isinstance(safesearch, bool) or safesearch not in (0, 1, 2):
            raise ValueError("safesearch must be 0, 1 or 2.")
        self._safesearch = str(safesearch)
        self._base_url = _validate_loopback_http_url(base_url)
        if not 1 <= timeout_seconds <= 30:
            raise ValueError("timeout_seconds must be between 1 and 30.")
        self._client = httpx.Client(
            base_url=self._base_url,
            timeout=httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 3.0)),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            headers={"User-Agent": "AIC-Local-Research/0.1"},
        )
        self._health_lock = Lock()
        self._health_checked_at = 0.0
        self._health_available = False
        self._closed = False

    def search(self, request: SearchRequest) -> SearchResponse:
        if not isinstance(request, SearchRequest):
            raise TypeError("A validated SearchRequest is required.")
        if self._closed:
            raise SearchUnavailable("The local search provider is closed.")
        form: dict[str, str] = {
            "q": request.query,
            "format": "json",
            "pageno": "1",
            "safesearch": self._safesearch,
        }
        if request.language:
            form["language"] = request.language
        try:
            with self._client.stream(
                "POST",
                "/search",
                data=form,
                headers={"Accept": "application/json"},
            ) as response:
                if response.status_code != 200:
                    raise SearchUnavailable("The local SearXNG service did not return a successful search response.")
                media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if media_type != "application/json":
                    raise SearchUnavailable("The local SearXNG service did not return JSON results.")
                body = bytearray()
                for chunk in response.iter_bytes():
                    if len(body) + len(chunk) > self._MAX_RESPONSE_BYTES:
                        raise SearchUnavailable("The local SearXNG response exceeded its size limit.")
                    body.extend(chunk)
        except SearchUnavailable:
            raise
        except (httpx.HTTPError, OSError):
            raise SearchUnavailable("The local SearXNG service could not be reached.") from None

        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise SearchUnavailable("The local SearXNG service returned invalid JSON.") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise SearchUnavailable("The local SearXNG response did not contain a result list.")
        raw_results = payload["results"]
        if len(raw_results) > 1000:
            raise SearchUnavailable("The local SearXNG service returned an unbounded result list.")

        results: list[SearchResult] = []
        for item in raw_results[: request.max_results]:
            if not isinstance(item, dict):
                continue
            title = item.get("title")
            url = item.get("url")
            snippet = item.get("content", item.get("snippet", ""))
            published = item.get("publishedDate", item.get("published_at"))
            if (
                not isinstance(title, str)
                or not isinstance(url, str)
                or not url
                or len(url) > 2048
                or not isinstance(snippet, str)
                or (published is not None and not isinstance(published, str))
            ):
                continue
            results.append(
                SearchResult(
                    title=title[:500],
                    url=url,
                    snippet=snippet[:2000],
                    published_at=published[:100] if isinstance(published, str) else None,
                )
            )

        return SearchResponse(
            provider_id=self.provider_id,
            retrieved_at=datetime.now(timezone.utc),
            results=tuple(results),
            storage_permission="unknown",
            billing_units=None,
        )

    def search_images(self, query: str, max_results: int = 5) -> tuple[ImageResult, ...]:
        """Image candidates from the local SearXNG images category. Only https image URLs are kept."""
        request = SearchRequest(query=query, max_results=max_results)
        if self._closed:
            raise SearchUnavailable("The local search provider is closed.")
        form: dict[str, str] = {
            "q": request.query,
            "format": "json",
            "categories": "images",
            "pageno": "1",
            "safesearch": self._safesearch,
        }
        try:
            with self._client.stream(
                "POST",
                "/search",
                data=form,
                headers={"Accept": "application/json"},
            ) as response:
                if response.status_code != 200:
                    raise SearchUnavailable("The local SearXNG service did not return a successful search response.")
                media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if media_type != "application/json":
                    raise SearchUnavailable("The local SearXNG service did not return JSON results.")
                body = bytearray()
                for chunk in response.iter_bytes():
                    if len(body) + len(chunk) > self._MAX_RESPONSE_BYTES:
                        raise SearchUnavailable("The local SearXNG response exceeded its size limit.")
                    body.extend(chunk)
        except SearchUnavailable:
            raise
        except (httpx.HTTPError, OSError):
            raise SearchUnavailable("The local SearXNG service could not be reached.") from None
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise SearchUnavailable("The local SearXNG service returned invalid JSON.") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise SearchUnavailable("The local SearXNG response did not contain a result list.")
        raw_results = payload["results"]
        if len(raw_results) > 1000:
            raise SearchUnavailable("The local SearXNG service returned an unbounded result list.")

        images: list[ImageResult] = []
        seen: set[str] = set()
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            image_url = item.get("img_src")
            page_url = item.get("url")
            title = item.get("title")
            if not _is_public_https_url(image_url) or not _is_public_https_url(page_url):
                continue
            if not isinstance(title, str) or image_url in seen:
                continue
            seen.add(image_url)
            images.append(ImageResult(title=title[:200], page_url=page_url, image_url=image_url))
            if len(images) >= request.max_results:
                break
        if not images and payload.get("unresponsive_engines"):
            # Engines failed instead of answering with no matches: report unavailable, not empty.
            raise SearchUnavailable("The local SearXNG engines did not respond to the image search.")
        return tuple(images)

    def is_available(self, *, force: bool = False) -> bool:
        """Check only the local instance root, with a short cache for dashboard polling."""
        if self._closed:
            return False
        with self._health_lock:
            now = monotonic()
            if not force and now - self._health_checked_at < self._HEALTH_TTL_SECONDS:
                return self._health_available
            self._health_checked_at = now
            try:
                with self._client.stream("GET", "/", timeout=2.0) as response:
                    self._health_available = response.status_code == 200
            except (httpx.HTTPError, OSError):
                self._health_available = False
            return self._health_available

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._client.close()


def _validate_loopback_http_url(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 300:
        raise ValueError("SearXNG base URL must be a bounded loopback HTTP URL.")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
        address = ipaddress.ip_address(hostname or "")
    except ValueError as exc:
        raise ValueError("SearXNG base URL must contain a literal loopback IP address and valid port.") from exc
    if (
        parsed.scheme != "http"
        or not address.is_loopback
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError("SearXNG base URL must be plain HTTP on a literal loopback IP, without credentials or path.")
    return f"http://{address.compressed}:{port or 80}"
