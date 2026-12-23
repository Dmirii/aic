"""Universal, read-only connector registry for owner-approved work steps.

Every external source (web search, Yandex, Mail.ru and future connectors) is one
`Connector` with a declared capability and actions drawn from a fixed read-only
vocabulary: `search`, `list`, `read`. There is no write vocabulary, so a connector
cannot declare sending or publishing. Those need their own policy decision.

The work cycle talks only to this registry. Adding a connector means registering
one object; the cycle and the policy gate do not change.

Errors raised to callers carry a short code only. Credentials, mailbox
addresses, paths from the host and raw exception text never leave this module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from .search_provider import SearchRequest

ACTIONS: frozenset[str] = frozenset({"search", "list", "read"})
CAPABILITIES: frozenset[str] = frozenset({"web", "source"})
MAX_QUERY_CHARS = 200
MAX_PATH_CHARS = 300
MAX_WEB_RESULTS = 5
_CONNECTOR_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")

# Step kinds that use the registry, with the parameters each one accepts.
STEP_KINDS_WITH_PARAMS = frozenset({"web.search", "source.read_connector"})


class ConnectorUnavailable(RuntimeError):
    """Safe failure: `code` is a fixed identifier, never a message from a provider."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ConnectorSpec:
    connector_id: str
    label: str
    capability: str  # "web" for public search, "source" for owner-approved sources
    actions: frozenset[str]


class Connector(Protocol):
    spec: ConnectorSpec

    def available(self) -> bool: ...

    def run(self, action: str, params: dict[str, Any]) -> Any: ...


class CallableConnector:
    """Adapter that exposes existing readers as connectors through plain callables.

    New connectors can be added without a new class: pass the handlers for the
    actions they support and a cheap availability check.
    """

    def __init__(
        self,
        connector_id: str,
        label: str,
        capability: str,
        handlers: dict[str, Callable[[dict[str, Any]], Any]],
        is_available: Callable[[], bool],
    ) -> None:
        self.spec = ConnectorSpec(connector_id, label, capability, frozenset(handlers))
        self._handlers = dict(handlers)
        self._is_available = is_available

    def available(self) -> bool:
        try:
            return bool(self._is_available())
        except Exception:  # noqa: BLE001 - an availability probe must never break the cycle
            return False

    def run(self, action: str, params: dict[str, Any]) -> Any:
        return self._handlers[action](params)


class ConnectorRegistry:
    def __init__(self) -> None:
        self._connectors: dict[str, Connector] = {}

    def register(self, connector: Connector) -> None:
        spec = connector.spec
        if not _CONNECTOR_ID_RE.fullmatch(spec.connector_id):
            raise ValueError("Connector id must be a short lowercase identifier.")
        if spec.capability not in CAPABILITIES:
            raise ValueError("Unknown connector capability.")
        if not spec.actions or not spec.actions <= ACTIONS:
            raise ValueError("Connector declares an action outside the read-only vocabulary.")
        if spec.connector_id in self._connectors:
            raise ValueError("Connector id is already registered.")
        self._connectors[spec.connector_id] = connector

    def has(self, connector_id: str) -> bool:
        return connector_id in self._connectors

    def describe(self) -> list[dict[str, Any]]:
        """Owner-facing status. Availability is a live check; no secrets or hosts are shown."""

        rows = []
        for connector in self._connectors.values():
            spec = connector.spec
            rows.append(
                {
                    "connector_id": spec.connector_id,
                    "label": spec.label,
                    "capability": spec.capability,
                    "actions": sorted(spec.actions),
                    "available": connector.available(),
                }
            )
        return sorted(rows, key=lambda row: row["connector_id"])

    def check_step(self, action_kind: str, params: dict[str, Any] | None) -> dict[str, Any] | None:
        """Validate step parameters at creation time. Returns canonical params or None."""

        if action_kind not in STEP_KINDS_WITH_PARAMS:
            if params:
                raise ValueError("This action does not accept parameters.")
            return None
        if not isinstance(params, dict):
            raise ValueError("This action needs parameters.")
        if action_kind == "web.search":
            query = _text_param(params, "query", MAX_QUERY_CHARS)
            return {"query": query, "max_results": _int_param(params, "max_results", 1, MAX_WEB_RESULTS, 5)}
        connector_id = params.get("connector_id")
        action = params.get("action")
        if not isinstance(connector_id, str) or connector_id not in self._connectors:
            raise ValueError("Unknown connector.")
        if not isinstance(action, str) or action not in self._connectors[connector_id].spec.actions:
            raise ValueError("The connector does not support this action.")
        canonical: dict[str, Any] = {"connector_id": connector_id, "action": action}
        if action == "search":
            canonical["query"] = _text_param(params, "query", MAX_QUERY_CHARS)
        elif action == "read":
            canonical["path"] = _text_param(params, "path", MAX_PATH_CHARS)
        elif "path" in params:
            canonical["path"] = _text_param(params, "path", MAX_PATH_CHARS)
        return canonical

    def run(self, connector_id: str, action: str, params: dict[str, Any]) -> Any:
        connector = self._connectors.get(connector_id)
        if connector is None or action not in connector.spec.actions:
            raise ConnectorUnavailable("connector_not_registered")
        if not connector.available():
            raise ConnectorUnavailable("connector_unavailable")
        try:
            return connector.run(action, params)
        except ConnectorUnavailable:
            raise
        except Exception:  # noqa: BLE001 - provider errors stay out of the journal and the owner view
            raise ConnectorUnavailable("connector_failed") from None

    def run_web_search(self, query: str, max_results: int) -> dict[str, Any]:
        """Fan out one public search to every available web connector.

        Returns per-connector status and tagged items. Fails only if no connector answered.
        """

        web = [c for c in self._connectors.values() if c.spec.capability == "web"]
        if not web:
            raise ConnectorUnavailable("no_web_connector")
        statuses: dict[str, str] = {}
        items: list[dict[str, Any]] = []
        for connector in web:
            connector_id = connector.spec.connector_id
            try:
                payload = self.run(connector_id, "search", {"query": query, "max_results": max_results})
            except ConnectorUnavailable as exc:
                statuses[connector_id] = exc.code
                continue
            statuses[connector_id] = "ok"
            for item in _as_items(payload):
                items.append({**item, "connector_id": connector_id})
        if not any(status == "ok" for status in statuses.values()):
            raise ConnectorUnavailable("web_search_failed")
        return {"connectors": statuses, "items": items[: MAX_WEB_RESULTS * max(1, len(web))]}


def search_provider_connector(provider: Any) -> CallableConnector:
    """Wrap a SearchProvider (for example SearXNG) as a web connector."""

    def search(params: dict[str, Any]) -> list[dict[str, Any]]:
        response = provider.search(SearchRequest(query=params["query"], max_results=params["max_results"]))
        return [
            {"title": result.title, "url": result.url, "snippet": result.snippet, "published_at": result.published_at}
            for result in response.results
        ]

    return CallableConnector(
        str(provider.provider_id),
        "Веб-поиск (SearXNG)",
        "web",
        {"search": search},
        lambda: bool(provider.is_available()),
    )


def _as_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def _text_param(params: dict[str, Any], key: str, limit: int) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Parameter '{key}' is required.")
    value = value.strip()
    if len(value) > limit or "\x00" in value:
        raise ValueError(f"Parameter '{key}' is too long or invalid.")
    return value


def _int_param(params: dict[str, Any], key: str, low: int, high: int, default: int) -> int:
    value = params.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"Parameter '{key}' is out of range.")
    return value
