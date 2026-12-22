from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


_ALLOWED_STATES = {"online", "offline", "disabled", "starting"}


def _rounded_timestamp(value: Any) -> str | None:
    """Return a quarter-hour timestamp; avoid publishing exact activity timing."""
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        parsed = parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None
    minute = (parsed.minute // 15) * 15
    return parsed.replace(minute=minute, second=0, microsecond=0).isoformat(timespec="minutes")


def _remote_channel_state(value: Any) -> str:
    if not isinstance(value, dict) or value.get("configured") is not True:
        return "disabled"
    if value.get("running") is not True:
        return "offline"
    last_result = value.get("last_result")
    if not isinstance(last_result, str):
        last_result = ""
    if last_result in {"connected", "checked"}:
        return "online"
    if last_result == "temporarily_unavailable":
        return "offline"
    return "starting"


def _on_demand_connector_state(value: Any) -> str:
    if not isinstance(value, dict) or value.get("configured") is not True:
        return "disabled"
    last_result = value.get("last_result")
    if last_result == "checked":
        return "online"
    if last_result == "temporarily_unavailable":
        return "offline"
    return "starting"


def ui_connector_visibility(
    remote_channels: Any,
    search: Any,
    yandex: Any,
) -> dict[str, bool]:
    """Return closed-set visibility flags for associated functional blocks.

    Connector cards are a separate channel inventory and remain visible for
    unconfigured or disabled connectors. Visibility describes configuration,
    not health: a configured adapter with an offline/error state must remain
    visible, while an unconfigured adapter's functional block stays hidden.
    Unknown or malformed entries fail closed.
    """
    if not isinstance(remote_channels, dict):
        remote_channels = {}
    if not isinstance(yandex, dict):
        yandex = {}

    def configured(value: Any) -> bool:
        return isinstance(value, dict) and value.get("configured") is True

    search_enabled = isinstance(search, dict) and search.get("enabled") is True
    return {
        "mailru": configured(remote_channels.get("mailru")),
        "telegram": configured(remote_channels.get("telegram")),
        "yandex-mail": configured(yandex.get("mail")),
        "yandex-disk": configured(yandex.get("disk")),
        "websearch": search_enabled,
    }


def public_status(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Allowlist-only snapshot for a read-only local or intentionally public panel.

    Never forward the raw status object. This projection contains only coarse
    service states and a timestamp rounded down to a 15-minute boundary; it
    excludes credentials, account identifiers, query counts, messages, tasks,
    profile/knowledge data, paths, host addresses and diagnostic details.
    """
    if not isinstance(snapshot, dict):
        snapshot = {}
    service_data = snapshot.get("service", {})
    model_data = snapshot.get("model", {})
    integrations = snapshot.get("integrations", {})
    remote_channels = snapshot.get("remote_channels", {})
    if not isinstance(service_data, dict):
        service_data = {}
    if not isinstance(model_data, dict):
        model_data = {}
    if not isinstance(integrations, dict):
        integrations = {}
    if not isinstance(remote_channels, dict):
        remote_channels = {}

    search = integrations.get("search", {})
    if not isinstance(search, dict) or search.get("enabled") is not True:
        web_search = "disabled"
    elif search.get("connection") == "online":
        web_search = "online"
    else:
        web_search = "offline"

    yandex = integrations.get("yandex", {})
    if not isinstance(yandex, dict):
        yandex = {}
    connectors = {
        "telegram": _remote_channel_state(remote_channels.get("telegram")),
        "mailru": _remote_channel_state(remote_channels.get("mailru")),
        "web_search": web_search,
        "yandex_mail": _on_demand_connector_state(yandex.get("mail")),
        "yandex_disk": _on_demand_connector_state(yandex.get("disk")),
    }
    # A defensive, closed set: a future adapter state cannot leak arbitrary text.
    connectors = {name: state if state in _ALLOWED_STATES else "offline" for name, state in connectors.items()}

    return {
        "format": "aic.public-status",
        "version": 3,
        "updated_at": _rounded_timestamp(snapshot.get("generated_at")),
        "service": "online" if service_data.get("status") == "online" else "offline",
        "model": "ready" if model_data.get("status") == "ready" else "offline",
        "connectors": connectors,
        "remote_controls": "disabled",
    }
