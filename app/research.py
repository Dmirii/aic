from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import ipaddress
import math
import re
from typing import Literal, Protocol, cast
from urllib.parse import quote, urlsplit, urlunsplit

from .search_provider import (
    SearchProvider,
    SearchRequest,
    SearchResponse,
    SearchResult,
    SearchUnavailable,
    StoragePermission,
)
from .web_fetch import FetchBlocked, FetchFailed, FetchedPage


FetchStatus = Literal["fetched", "blocked", "failed", "not_fetched"]
FetchErrorCode = Literal[
    "fetch_blocked",
    "fetch_failed",
    "invalid_fetcher_response",
    "invalid_search_result_url",
]

_VALID_STORAGE_PERMISSIONS = {"allowed", "temporary", "unknown", "not_applicable"}
_ALLOWED_CONTENT_TYPES = {"text/html", "application/xhtml+xml", "text/plain"}
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home", ".home.arpa", ".lan")
_BLOCKED_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "metadata",
    "metadata.google",
    "metadata.google.internal",
    "metadata.azure.com",
    "metadata.azure.internal",
}
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_SPACE_RE = re.compile(r"\s+")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
_BAD_PERCENT_ESCAPE_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_CREDENTIAL_VALUE_RE = re.compile(
    r"(?i)(?:\bBearer\s+[A-Za-z0-9._~+/-]{16,}=*"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,}"
    r"|ya29\.[A-Za-z0-9._-]{20,}|sk-[A-Za-z0-9_-]{20,})"
    r"|\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|passwd|secret|authorization|private[_-]?key)\s*[:=]\s*\S+"
    r"|https?://[^/\s:@]+:[^/\s@]+@)"
)
_LOCAL_PATH_RE = re.compile(
    r"(?i)(?:\b[A-Z]:[\\/][^\s\"'<>|]+|\\\\[^\s\\]+\\[^\s\"'<>|]+"
    r"|/(?:home|users|user|private|root|mnt)/[^\s\"'<>|]+|file://[^\s\"'<>|]*)"
)
_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_PHONE_RE = re.compile(r"(?<!\w)(?:\+\d{1,3}[ .()-]*)?(?:\(\d{2,4}\)|\d{3,4})[ .()-]*\d{3}[ .()-]*\d{4}(?!\w)")


class ResearchQueryBlocked(ValueError):
    """A public-search query appears to contain a secret or private identifier."""


class ResearchContractError(RuntimeError):
    """An injected provider/fetcher did not respect the bounded data contract."""


class PageFetcher(Protocol):
    """Narrow injection boundary for safe page fetching; no general HTTP client."""

    def fetch(self, url: str) -> FetchedPage: ...


class SourceStoragePolicy(Protocol):
    """Explicit local policy for reviewed storage rights of a fetched source."""

    def permission_for(self, source_url: str) -> StoragePermission: ...


class UnknownSourceStoragePolicy:
    """Conservative default: source storage rights have not been reviewed."""

    def permission_for(self, source_url: str) -> StoragePermission:
        del source_url
        return "unknown"


@dataclass(frozen=True, slots=True)
class ResearchEvidence:
    """Ephemeral citation/evidence from an untrusted search result and page."""

    result_number: int
    search_title: str
    search_snippet: str
    search_reported_published_at: str | None
    source_url: str | None
    source_host: str | None
    source_url_redacted: bool
    page_title: str | None
    page_text: str | None
    page_content_type: str | None
    fetched_at: str | None
    content_sha256: str | None
    bytes_received: int | None
    redirects: int | None
    fetch_status: FetchStatus
    fetch_error_code: FetchErrorCode | None
    search_storage_permission: StoragePermission
    source_storage_permission: StoragePermission
    trust: Literal["untrusted_external"] = "untrusted_external"

    @property
    def search_metadata_may_be_stored(self) -> bool:
        """Search-result metadata may be retained only when provider rights say allowed."""
        return self.search_storage_permission == "allowed"

    @property
    def fetched_projection_may_be_stored(self) -> bool:
        """Fetched text may be retained only when the primary source was reviewed as allowed."""
        return self.fetch_status == "fetched" and self.source_storage_permission == "allowed"

    @property
    def complete_evidence_may_be_stored(self) -> bool:
        """Conservative permission for retaining the combined search-and-page record."""
        return self.search_metadata_may_be_stored and self.fetched_projection_may_be_stored


@dataclass(frozen=True, slots=True)
class ResearchRun:
    """Bounded, non-persistent result of one injected search/fetch workflow."""

    provider_id: str
    search_retrieved_at: str
    search_storage_permission: StoragePermission
    billing_units: float | None
    requested_results: int
    results_received: int
    sources: tuple[ResearchEvidence, ...]
    results_truncated: bool
    persistent_write_performed: Literal[False] = False
    trust: Literal["untrusted_external"] = "untrusted_external"


class WebResearchWorkflow:
    """Compose a SearchProvider with a narrow safe fetcher, without persistence.

    Both dependencies must be supplied explicitly. The workflow has no API, task
    runner, database, or default live provider; its outputs are ephemeral evidence.
    A source-rights policy defaults to unknown and is consulted only for a safe,
    query-free citation URL returned by the fetcher.
    """

    def __init__(
        self,
        search_provider: SearchProvider,
        fetcher: PageFetcher,
        *,
        source_storage_policy: SourceStoragePolicy | None = None,
        max_sources: int = 5,
    ) -> None:
        if not isinstance(search_provider, SearchProvider):
            raise TypeError("search_provider must implement the SearchProvider protocol.")
        provider_id = getattr(search_provider, "provider_id", None)
        if not isinstance(provider_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", provider_id):
            raise ValueError("search_provider must declare a bounded provider_id.")
        if not callable(getattr(fetcher, "fetch", None)):
            raise TypeError("fetcher must provide a fetch(url) method.")
        if not 1 <= max_sources <= 20:
            raise ValueError("max_sources must be between 1 and 20.")
        self.search_provider = search_provider
        self.fetcher = fetcher
        self.source_storage_policy = (
            source_storage_policy if source_storage_policy is not None else UnknownSourceStoragePolicy()
        )
        self.max_sources = max_sources

    def run(self, request: SearchRequest) -> ResearchRun:
        """Search and fetch a bounded number of public pages, marking every output untrusted."""
        if not isinstance(request, SearchRequest):
            raise ResearchQueryBlocked("A validated public-search request is required.")
        validate_public_query(request.query)
        effective_limit = request.max_results
        bounded_request = SearchRequest(
            query=request.query,
            max_results=effective_limit,
            language=request.language,
        )
        try:
            response = self.search_provider.search(bounded_request)
        except SearchUnavailable:
            raise
        except Exception:
            raise ResearchContractError("Search provider request failed.") from None
        if not isinstance(response, SearchResponse):
            raise ResearchContractError("Search provider returned an invalid response envelope.")
        expected_provider_id = getattr(self.search_provider, "provider_id", None)
        if (
            not isinstance(response.provider_id, str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", response.provider_id)
            or response.provider_id != expected_provider_id
        ):
            raise ResearchContractError("Search provider returned an invalid provider identifier.")
        retrieved_at = _normalize_datetime(response.retrieved_at)
        if retrieved_at is None:
            raise ResearchContractError("Search provider returned an invalid retrieval timestamp.")
        billing_units = response.billing_units
        if billing_units is not None:
            if isinstance(billing_units, bool) or not isinstance(billing_units, (int, float)):
                raise ResearchContractError("Search provider returned invalid billing metadata.")
            try:
                billing_units = float(billing_units)
            except (OverflowError, ValueError) as exc:
                raise ResearchContractError("Search provider returned invalid billing metadata.") from exc
            if not math.isfinite(billing_units) or billing_units < 0:
                raise ResearchContractError("Search provider returned invalid billing metadata.")
        if not isinstance(response.results, (tuple, list)) or len(response.results) > 1000:
            raise ResearchContractError("Search provider returned an unbounded result collection.")

        search_permission = _normalize_permission(response.storage_permission)
        selected_results = response.results[:effective_limit]
        evidence = tuple(
            self._process_result(
                result,
                result_number=index + 1,
                provider_permission=search_permission,
                fetch_page=index < self.max_sources,
            )
            for index, result in enumerate(selected_results)
        )
        return ResearchRun(
            provider_id=response.provider_id,
            search_retrieved_at=retrieved_at,
            search_storage_permission=search_permission,
            billing_units=billing_units,
            requested_results=effective_limit,
            results_received=len(response.results),
            sources=evidence,
            results_truncated=len(response.results) > len(selected_results),
        )

    def _process_result(
        self,
        result: SearchResult,
        *,
        result_number: int,
        provider_permission: StoragePermission,
        fetch_page: bool,
    ) -> ResearchEvidence:
        if not isinstance(result, SearchResult):
            raise ResearchContractError("Search provider returned an invalid result record.")
        title = _sanitize_external_text(result.title, max_chars=500)
        snippet = _sanitize_external_text(result.snippet, max_chars=2000)
        published_at = _sanitize_external_text(result.published_at, max_chars=100) or None
        if not isinstance(result.url, str) or not result.url or len(result.url) > 2048:
            return self._failed_evidence(
                result_number,
                title,
                snippet,
                published_at,
                provider_permission,
                fetch_status="blocked",
                error_code="invalid_search_result_url",
                source_url_redacted=True,
            )

        display_url, source_host = _safe_search_result_url(result.url)
        if display_url is None or source_host is None:
            return self._failed_evidence(
                result_number,
                title,
                snippet,
                published_at,
                provider_permission,
                fetch_status="blocked",
                error_code="invalid_search_result_url",
                source_url_redacted=True,
            )
        query_omitted = display_url != result.url
        if not fetch_page:
            return ResearchEvidence(
                result_number=result_number,
                search_title=title,
                search_snippet=snippet,
                search_reported_published_at=published_at,
                source_url=display_url,
                source_host=source_host,
                source_url_redacted=query_omitted,
                page_title=None,
                page_text=None,
                page_content_type=None,
                fetched_at=None,
                content_sha256=None,
                bytes_received=None,
                redirects=None,
                fetch_status="not_fetched",
                fetch_error_code=None,
                search_storage_permission=provider_permission,
                source_storage_permission="unknown",
            )
        try:
            page = self.fetcher.fetch(result.url)
        except FetchBlocked:
            return self._failed_evidence(
                result_number,
                title,
                snippet,
                published_at,
                provider_permission,
                fetch_status="blocked",
                error_code="fetch_blocked",
                source_url_redacted=query_omitted,
                source_url=display_url,
                source_host=source_host,
            )
        except FetchFailed:
            return self._failed_evidence(
                result_number,
                title,
                snippet,
                published_at,
                provider_permission,
                fetch_status="failed",
                error_code="fetch_failed",
                source_url_redacted=query_omitted,
                source_url=display_url,
                source_host=source_host,
            )
        except Exception:
            return self._failed_evidence(
                result_number,
                title,
                snippet,
                published_at,
                provider_permission,
                fetch_status="failed",
                error_code="fetch_failed",
                source_url_redacted=query_omitted,
                source_url=display_url,
                source_host=source_host,
            )
        if not isinstance(page, FetchedPage):
            return self._failed_evidence(
                result_number,
                title,
                snippet,
                published_at,
                provider_permission,
                fetch_status="failed",
                error_code="invalid_fetcher_response",
                source_url_redacted=query_omitted,
                source_url=display_url,
                source_host=source_host,
            )

        safe_url, source_host = _safe_citation_url(page.url)
        page_text = _sanitize_external_text(page.text, max_chars=20_000)
        page_title = _sanitize_external_text(page.title, max_chars=250)
        fetched_at = _normalize_iso_timestamp(page.fetched_at)
        if (
            safe_url is None
            or fetched_at is None
            or not isinstance(page.content_type, str)
            or page.content_type not in _ALLOWED_CONTENT_TYPES
            or not page_text
            or not isinstance(page.content_sha256, str)
            or not re.fullmatch(r"[a-f0-9]{64}", page.content_sha256)
            or isinstance(page.bytes_received, bool)
            or not isinstance(page.bytes_received, int)
            or not 0 <= page.bytes_received <= 2_000_000
            or isinstance(page.redirects, bool)
            or not isinstance(page.redirects, int)
            or not 0 <= page.redirects <= 5
        ):
            return self._failed_evidence(
                result_number,
                title,
                snippet,
                published_at,
                provider_permission,
                fetch_status="failed",
                error_code="invalid_fetcher_response",
                source_url_redacted=True,
                source_url=display_url,
                source_host=source_host,
            )

        try:
            source_permission = _normalize_permission(
                self.source_storage_policy.permission_for(safe_url)
            )
        except Exception:
            source_permission = "unknown"
        return ResearchEvidence(
            result_number=result_number,
            search_title=title,
            search_snippet=snippet,
            search_reported_published_at=published_at,
            source_url=safe_url,
            source_host=source_host,
            source_url_redacted=query_omitted or _url_requires_redaction(page.url),
            page_title=page_title,
            page_text=page_text,
            page_content_type=page.content_type,
            fetched_at=fetched_at,
            content_sha256=page.content_sha256,
            bytes_received=page.bytes_received,
            redirects=page.redirects,
            fetch_status="fetched",
            fetch_error_code=None,
            search_storage_permission=provider_permission,
            source_storage_permission=source_permission,
        )

    @staticmethod
    def _failed_evidence(
        result_number: int,
        title: str,
        snippet: str,
        published_at: str | None,
        provider_permission: StoragePermission,
        *,
        fetch_status: FetchStatus,
        error_code: FetchErrorCode,
        source_url_redacted: bool,
        source_url: str | None = None,
        source_host: str | None = None,
    ) -> ResearchEvidence:
        return ResearchEvidence(
            result_number=result_number,
            search_title=title,
            search_snippet=snippet,
            search_reported_published_at=published_at,
            source_url=source_url,
            source_host=source_host,
            source_url_redacted=source_url_redacted,
            page_title=None,
            page_text=None,
            page_content_type=None,
            fetched_at=None,
            content_sha256=None,
            bytes_received=None,
            redirects=None,
            fetch_status=fetch_status,
            fetch_error_code=error_code,
            search_storage_permission=provider_permission,
            source_storage_permission="unknown",
        )


def validate_public_query(query: str) -> None:
    """Reject high-confidence private or credential-like content before any network call."""
    if not query or len(query) > 500 or _CONTROL_CHARS_RE.search(query):
        raise ResearchQueryBlocked("Search query is not suitable for public web search.")
    if any(
        pattern.search(query)
        for pattern in (_CREDENTIAL_VALUE_RE, _LOCAL_PATH_RE, _EMAIL_RE, _PHONE_RE)
    ):
        raise ResearchQueryBlocked(
            "Search query appears to contain a credential, local path, email address, or phone number; remove it before searching."
        )


def _sanitize_external_text(value: object, *, max_chars: int) -> str:
    if not isinstance(value, str):
        return ""
    # Bound work on provider/fetcher output before normalization and redaction.
    text = _CONTROL_CHARS_RE.sub(" ", value[: max_chars * 8])
    text = _SPACE_RE.sub(" ", text).strip()
    text = _CREDENTIAL_VALUE_RE.sub("[REDACTED]", text)
    text = _LOCAL_PATH_RE.sub("[LOCAL PATH REDACTED]", text)
    text = _EMAIL_RE.sub("[EMAIL REDACTED]", text)
    text = _PHONE_RE.sub("[PHONE REDACTED]", text)
    return text[:max_chars].strip()


def _normalize_permission(value: object) -> StoragePermission:
    if isinstance(value, str) and value in _VALID_STORAGE_PERMISSIONS:
        return cast(StoragePermission, value)
    return "unknown"


def _normalize_datetime(value: object) -> str | None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _normalize_iso_timestamp(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 80:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _url_requires_redaction(value: object) -> bool:
    safe_url, _host = _safe_citation_url(value)
    return safe_url is None or safe_url != value


def _safe_search_result_url(value: object) -> tuple[str | None, str | None]:
    """Return an HTTPS citation with query/fragment removed, never echoing them."""
    if not isinstance(value, str) or not value or len(value) > 2048 or _CONTROL_CHARS_RE.search(value):
        return None, None
    try:
        parsed = urlsplit(value)
        # Accessing port rejects malformed or out-of-range ports before rebuilding.
        _ = parsed.port
    except ValueError:
        return None, None
    stripped = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return _safe_citation_url(stripped)


def _safe_citation_url(value: object) -> tuple[str | None, str | None]:
    """Accept only a query-free HTTPS citation from the fetcher; never echo credentials."""
    if not isinstance(value, str) or not value or len(value) > 2048 or _CONTROL_CHARS_RE.search(value):
        return None, None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None, None
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "#" in value
        or port not in {None, 443}
        or _BAD_PERCENT_ESCAPE_RE.search(parsed.path)
    ):
        return None, None

    raw_hostname = parsed.hostname
    if raw_hostname.endswith("."):
        raw_hostname = raw_hostname[:-1]
    if not raw_hostname or raw_hostname.endswith("."):
        return None, None
    try:
        hostname = raw_hostname.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None, None
    if hostname.endswith("."):
        hostname = hostname[:-1]
    if (
        not hostname
        or hostname.endswith(".")
        or "%" in hostname
        or hostname in _BLOCKED_HOSTS
        or hostname.endswith(_BLOCKED_HOST_SUFFIXES)
    ):
        return None, None

    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address is not None:
        if not _is_public_ip(address):
            return None, None
    else:
        labels = hostname.split(".")
        if len(hostname) > 253 or any(
            len(label) > 63 or not _HOST_LABEL_RE.fullmatch(label) for label in labels
        ):
            return None, None

    try:
        path = quote(parsed.path or "/", safe="/:@!$&'()*+,;=-._~%")
    except UnicodeError:
        return None, None
    host_header = f"[{hostname}]" if ":" in hostname else hostname
    safe_url = urlunsplit(("https", host_header, path, "", ""))
    if len(safe_url) > 2048:
        return None, None
    return safe_url, hostname


def _is_public_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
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
