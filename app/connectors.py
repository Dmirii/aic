"""Universal, read-only connector registry for owner-approved work steps.

Every external source (web search, Yandex, Mail.ru, the central bank rate feed and
future connectors) is one `Connector` with a declared capability and actions drawn
from a fixed vocabulary. Reading actions (`search`, `list`, `read`, `rate`) belong to
read capabilities. The single write action, `send`, exists only on `channel`
connectors, which the policy gate (`external.send_message`, level 2) must allow, and
`send` never accepts a free-form recipient: only IDs on the owner's allowlist.

The work cycle talks only to this registry. Adding a connector means registering
one object; the cycle and the policy gate do not change.

Errors raised to callers carry a short code only. Credentials, mailbox
addresses, paths from the host and raw exception text never leave this module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Protocol
from xml.etree import ElementTree

from .skills import NAME_RE as SKILL_NAME_RE
from .task_files import MAX_TASK_FILE_BYTES, check_content, check_file_name
from .trusted_apps import check_app, check_args
from .reminders import check_reminder
from .web_read import check_url
from .search_provider import SearchRequest

READ_ACTIONS: frozenset[str] = frozenset({"search", "list", "read", "rate"})
SEND_ACTION = "send"
ACTIONS: frozenset[str] = READ_ACTIONS | {SEND_ACTION}
CAPABILITIES: frozenset[str] = frozenset({"web", "source", "channel"})
CBR_RATES_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
MAX_MESSAGE_CHARS = 1000
MAX_QUERY_CHARS = 200
MAX_PATH_CHARS = 300
MAX_WEB_RESULTS = 5
_CONNECTOR_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_MEMORY_KEY_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
# One grammar for message templates: {name} (plain text result) or {name[field]} (a field of a result).
_PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]{0,39})(?:\[([a-z][a-z0-9_]{0,39})\])?\}")

# Step kinds that use the registry, with the parameters each one accepts.
STEP_KINDS_WITH_PARAMS = frozenset(
    {
        "app.run",
        "web.search",
        "web.read",
        "reminder.create",
        "source.read_connector",
        "external.send_message",
        "memory.task_write",
        "connector.call",
        "file.write_task",
        "draft.write_internal",
    }
)
# A step that produces a result may name it; later steps read it as {name} or {name[field]}.
OUTPUT_KINDS = frozenset({"web.search", "web.read", "source.read_connector", "draft.write_internal", "connector.call"})
_OUTPUT_NAME_RE = re.compile(r"[a-z][a-z0-9_]{1,39}")

# Roles of connector actions. A connector declares its actions by name; the role follows from the name.
SEARCH_ROLE = "search"
READ_ROLE = "read"
SEND_ROLE = "send"


def action_role(action: str) -> str:
    """Role of a connector action: send (to the owner), search, or read. Every other name is read-only."""

    if action == "send":
        return SEND_ROLE
    if action == "search":
        return SEARCH_ROLE
    return READ_ROLE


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
        param_hints: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self.spec = ConnectorSpec(connector_id, label, capability, frozenset(handlers))
        self._handlers = dict(handlers)
        self._is_available = is_available
        # Parameters each action accepts, with a short description for the planner's prompt.
        # The registry still validates every value in check_step; a hint is never a permission.
        self.param_hints: dict[str, dict[str, str]] = {action: dict(hints) for action, hints in (param_hints or {}).items()}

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
        # Owner's trusted programs (roadmap 18): id -> absolute path. Empty means no program can run.
        self.trusted_apps: dict[str, str] = {}

    def register(self, connector: Connector) -> None:
        spec = connector.spec
        if not _CONNECTOR_ID_RE.fullmatch(spec.connector_id):
            raise ValueError("Connector id must be a short lowercase identifier.")
        if spec.capability not in CAPABILITIES:
            raise ValueError("Unknown connector capability.")
        if not spec.actions or not spec.actions <= ACTIONS:
            raise ValueError("Connector declares an action outside the vocabulary.")
        if (SEND_ACTION in spec.actions) != (spec.capability == "channel"):
            raise ValueError("Only channel connectors may send, and channels only send.")
        if spec.connector_id in self._connectors:
            raise ValueError("Connector id is already registered.")
        self._connectors[spec.connector_id] = connector

    def has(self, connector_id: str) -> bool:
        return connector_id in self._connectors

    def is_available(self, connector_id: str) -> bool:
        """Registered and currently usable. A failing check counts as unavailable."""

        connector = self._connectors.get(connector_id)
        if connector is None:
            return False
        try:
            return bool(connector.available())
        except Exception:  # noqa: BLE001
            return False

    def owner_mail_recipient(self, connector_id: str | None) -> str | None:
        """The owner's own mail address on a mail channel; None when it is not set."""

        connector = self._connectors.get(connector_id or "")
        return getattr(connector, "owner_recipient", None)

    def owner_chat_id(self, connector_id: str | None) -> int | None:
        """The single owner chat of a channel connector; None when it is not unambiguous."""

        connector = self._connectors.get(connector_id or "")
        ids = getattr(connector, "allowed_chat_ids", frozenset())
        return next(iter(ids)) if len(ids) == 1 else None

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

    def read_sources(self) -> list[dict[str, Any]]:
        """Readable sources and their actions, for the planner. Only available connectors; never a channel.

        Each row is one action the model may choose: its connector, action, role and accepted parameters.
        """

        rows: list[dict[str, Any]] = []
        for connector in self._connectors.values():
            spec = connector.spec
            if spec.capability == "channel" or not self.is_available(spec.connector_id):
                continue
            hints_by_action = getattr(connector, "param_hints", {})
            for action in sorted(spec.actions):
                role = action_role(action)
                if role == SEND_ROLE:
                    continue
                rows.append(
                    {
                        "connector_id": spec.connector_id,
                        "label": spec.label,
                        "action": action,
                        "role": role,
                        "params": dict(hints_by_action.get(action, {})),
                    }
                )
        return rows

    def source_params(self, connector_id: str, action: str) -> frozenset[str] | None:
        """Parameter names the planner may fill for a readable action; None when it is not a readable source."""

        for row in self.read_sources():
            if row["connector_id"] == connector_id and row["action"] == action:
                return frozenset(row["params"])
        return None

    def step_kind_catalog(self) -> list[dict[str, Any]]:
        """Describe every step kind for the owner's form. Validation stays in `check_step`.

        Fields are generic: the form shows only the ones that apply to the chosen action.
        `available` is a live check; `reason` explains why a kind cannot be used now.
        """

        readable = [c for c in self._connectors.values() if c.spec.capability != "channel"]
        channels = [c for c in self._connectors.values() if c.spec.capability == "channel"]
        web = [c for c in self._connectors.values() if c.spec.capability == "web"]

        def ready(group: list[Connector]) -> tuple[bool, str | None]:
            if not group:
                return False, "Нет подключённых источников."
            if not any(c.available() for c in group):
                return False, "Источник не настроен."
            return True, None

        web_ok, web_reason = ready(web)
        read_ok, read_reason = ready(readable)
        channel_ok, channel_reason = ready(channels)
        kinds: list[dict[str, Any]] = [
            {
                "kind": "web.search",
                "title": "Найти в интернете",
                "hint": "Поиск по всем подключённым поисковым источникам.",
                "available": web_ok,
                "reason": web_reason,
                "fields": [
                    {"name": "query", "label": "Что найти", "type": "text", "required": True, "max_length": MAX_QUERY_CHARS},
                    {"name": "max_results", "label": "Сколько результатов", "type": "number", "required": False,
                     "default": 5, "min": 1, "max": MAX_WEB_RESULTS},
                ],
            },
            {
                "kind": "draft.write_internal",
                "title": "Подготовить черновик",
                "hint": "Модель пишет внутренний черновик. С именем файла черновик становится текстом этого файла; скилл — инструкция для черновика.",
                "available": True,
                "reason": None,
                "fields": [
                    {"name": "skill", "label": "Скилл (необязательно)", "type": "text", "required": False, "max_length": 64},
                    {"name": "file", "label": "Файл (необязательно)", "type": "text", "required": False, "max_length": 64},
                ],
            },
            {
                "kind": "file.write_task",
                "title": "Записать файл задачи",
                "hint": "Пишет текстовый файл только в папку этой задачи в data/aic-files.",
                "available": True,
                "reason": None,
                "fields": [
                    {"name": "file_name", "label": "Имя файла", "type": "text", "required": True, "max_length": 64},
                    {"name": "content", "label": "Содержимое", "type": "text", "required": True,
                     "max_length": MAX_TASK_FILE_BYTES},
                ],
            },
            {
                "kind": "source.read_connector",
                "title": "Взять данные из источника",
                "hint": "Читает данные из разрешённого источника. Сырой ответ сохраняется на 30 дней.",
                "available": read_ok,
                "reason": read_reason,
                "fields": [
                    {"name": "connector_id", "label": "Источник", "type": "connector", "scope": "readable", "required": True},
                    {"name": "action", "label": "Что сделать", "type": "action", "required": True},
                    {"name": "query", "label": "Что искать", "type": "text", "required": True,
                     "applies_to": ["search"], "max_length": MAX_QUERY_CHARS},
                    {"name": "path", "label": "Путь", "type": "text", "required": True,
                     "applies_to": ["read"], "max_length": MAX_PATH_CHARS},
                    {"name": "currency", "label": "Код валюты (три буквы)", "type": "text", "required": True,
                     "applies_to": ["rate"], "max_length": 3},
                ],
            },
            {
                "kind": "memory.task_write",
                "title": "Сохранить значение в память задачи",
                "hint": "Сохраняет результат источника под коротким именем. Имя можно использовать в тексте сообщения.",
                "available": read_ok,
                "reason": read_reason,
                "fields": [
                    {"name": "key", "label": "Имя значения", "type": "text", "required": True, "max_length": 40,
                     "help": "Латиница, строчные буквы, цифры и подчёркивание."},
                    {"name": "connector_id", "label": "Откуда взять", "type": "connector", "scope": "readable", "required": True},
                    {"name": "action", "label": "Что сделать", "type": "action", "required": True},
                ],
            },
            {
                "kind": "external.send_message",
                "title": "Отправить владельцу в Telegram",
                "hint": "Отправляет только получателям из списка разрешённых.",
                "available": channel_ok,
                "reason": channel_reason,
                "fields": [
                    {"name": "connector_id", "label": "Канал", "type": "connector", "scope": "channel", "required": True},
                    {"name": "action", "label": "Действие", "type": "fixed", "value": SEND_ACTION, "required": True},
                    {"name": "chat_id", "label": "ID получателя", "type": "number", "required": True, "min": 1},
                    {"name": "template", "label": "Текст сообщения", "type": "text", "required": True,
                     "max_length": MAX_MESSAGE_CHARS,
                     "help": "Сохранённые значения вставляются как {имя[поле]}."},
                ],
            },
            {"kind": "draft.write_internal", "title": "Черновик текста", "hint": "Пишет внутренний черновик. Наружу ничего не отправляется.",
             "available": True, "reason": None, "fields": []},
            {"kind": "journal.write", "title": "Запись в журнал", "hint": "Добавляет запись в журнал.",
             "available": True, "reason": None, "fields": []},
            {"kind": "memory.propose", "title": "Предложить запись в память",
             "hint": "Без вашего подтверждения ничего не сохраняется.", "available": True, "reason": None, "fields": []},
            {"kind": "spend.any", "title": "Расход", "hint": "Пока не выполняется.",
             "available": False, "reason": "Пока не выполняется.", "fields": []},
            {"kind": "automation.run_recurring", "title": "Повтор по расписанию",
             "hint": "Задаётся расписанием задачи уровня 3.", "available": False,
             "reason": "Задаётся расписанием задачи уровня 3.", "fields": []},
        ]
        return kinds

    @property
    def self_send_enabled(self) -> bool:
        """Owner setting: messages to the owner's own Telegram need no per-task confirmation."""
        connector = self._connectors.get("telegram-owner")
        return bool(getattr(connector, "self_send_enabled", False))

    def check_step(self, action_kind: str, params: dict[str, Any] | None) -> dict[str, Any] | None:
        """Validate step parameters at creation time. Returns canonical params or None."""

        output = None
        if isinstance(params, dict) and "output" in params:
            params = dict(params)
            output = params.pop("output")
            if not isinstance(output, str) or not _OUTPUT_NAME_RE.fullmatch(output):
                raise ValueError("Step output name must be a short lowercase identifier.")
            if action_kind not in OUTPUT_KINDS:
                raise ValueError("This action cannot name its output.")
        canonical = self._check_step_params(action_kind, params)
        if output is not None:
            canonical = {**(canonical or {}), "output": output}
        return canonical

    def _check_step_params(self, action_kind: str, params: dict[str, Any] | None) -> dict[str, Any] | None:
        if action_kind == "connector.call":
            # One generic step: the connector's declared role decides what it does.
            if not isinstance(params, dict):
                raise ValueError("This action needs parameters.")
            role = self.action_role_for(params.get("connector_id"), params.get("action"))
            if role is None:
                raise ValueError("Unknown connector or action.")
            # The role is stored with the step: the policy reads it to decide whether a send needs approval.
            if role == SEND_ROLE:
                canonical = self._check_step_params("external.send_message", params)
            else:
                canonical = self._check_step_params("source.read_connector", params)
            return {**(canonical or {}), "role": role}
        if action_kind == "draft.write_internal" and params is None:
            return None  # a plain draft needs no parameters
        if action_kind not in STEP_KINDS_WITH_PARAMS:
            if params:
                raise ValueError("This action does not accept parameters.")
            return None
        if not isinstance(params, dict):
            raise ValueError("This action needs parameters.")
        if action_kind == "reminder.create":
            # Planning-time check: text, and a local time in the future within a year. The send is a later step.
            return check_reminder(params)
        if action_kind == "web.read":
            # One public page by address; the address is checked again when the page is fetched.
            if set(params) - {"url"}:
                raise ValueError("This action does not accept these parameters.")
            return {"url": check_url(params.get("url"))}
        if action_kind == "web.search":
            query = _text_param(params, "query", MAX_QUERY_CHARS)
            return {"query": query, "max_results": _int_param(params, "max_results", 1, MAX_WEB_RESULTS, 5)}
        if action_kind == "draft.write_internal":
            # Optional: a skill name (instruction for the draft) and a file name (the draft becomes that file's text).
            canonical: dict[str, Any] = {}
            if "skill" in params:
                skill = params["skill"]
                if not isinstance(skill, str) or not SKILL_NAME_RE.fullmatch(skill):
                    raise ValueError("Skill name must be a short lowercase identifier.")
                canonical["skill"] = skill
            if "file" in params:
                canonical["file"] = check_file_name(params["file"])
            unknown = set(params) - {"skill", "file", "output"}
            if unknown:
                raise ValueError("This action does not accept these parameters.")
            return canonical
        if action_kind == "app.run":
            # A trusted program by its short id, and plain argument tokens; never a path or a command line.
            if not isinstance(params, dict):
                raise ValueError("This action needs parameters.")
            app_id = check_app(params.get("app"), self.trusted_apps)
            return {"app": app_id, "args": check_args(params.get("args"))}
        if action_kind == "file.write_task":
            # Only a plain file name and text content; the folder is always this task's own (see app/task_files.py).
            file_name = check_file_name(params.get("file_name"))
            content = check_content(params.get("content") if isinstance(params.get("content"), str) else "")
            return {"file_name": file_name, "content": content}
        if action_kind == "memory.task_write":
            key = _text_param(params, "key", 40)
            if not _MEMORY_KEY_RE.fullmatch(key):
                raise ValueError("Memory key must be a short lowercase identifier.")
            source_id = params.get("connector_id")
            source_action = params.get("action")
            if not isinstance(source_id, str) or source_id not in self._connectors:
                raise ValueError("Memory source must be a registered connector.")
            if not isinstance(source_action, str) or source_action not in self._connectors[source_id].spec.actions:
                raise ValueError("Memory source action is not supported by the connector.")
            return {"key": key, "connector_id": source_id, "action": source_action}
        connector_id = params.get("connector_id")
        action = params.get("action")
        if not isinstance(connector_id, str) or connector_id not in self._connectors:
            raise ValueError("Unknown connector.")
        if not isinstance(action, str) or action not in self._connectors[connector_id].spec.actions:
            raise ValueError("The connector does not support this action.")
        canonical: dict[str, Any] = {"connector_id": connector_id, "action": action}
        if action == "search":
            canonical["query"] = _text_param(params, "query", MAX_QUERY_CHARS)
            canonical["max_results"] = _int_param(params, "max_results", 1, MAX_WEB_RESULTS, 5)
        elif action == "read":
            canonical["path"] = _text_param(params, "path", MAX_PATH_CHARS)
        elif action == "rate":
            currency = _text_param(params, "currency", 3).upper()
            if not re.fullmatch(r"[A-Z]{3}", currency):
                raise ValueError("Currency must be a three-letter code.")
            canonical["currency"] = currency
        elif action == SEND_ACTION and hasattr(self._connectors[connector_id], "allowed_recipients"):
            recipient = params.get("recipient")
            allowed = self._connectors[connector_id].allowed_recipients
            if not isinstance(recipient, str) or recipient.strip().lower() not in allowed:
                raise ValueError("Recipient is not on the mail allowlist.")
            subject = _text_param(params, "subject", 180)
            if "\n" in subject or "\r" in subject:
                raise ValueError("Mail subject must be one line.")
            template = _text_param(params, "template", MAX_MESSAGE_CHARS)
            if "{" in _PLACEHOLDER_RE.sub("", template) or "}" in _PLACEHOLDER_RE.sub("", template):
                raise ValueError("Message template may only use {name} or {name[field]} placeholders.")
            canonical["recipient"] = recipient.strip().lower()
            canonical["subject"] = subject
            canonical["template"] = template
            # Marks a step the policy may run without a per-letter approval: the allowlist is the owner's decision.
            canonical["allowlisted"] = True
        elif action == SEND_ACTION:
            chat_id = params.get("chat_id")
            allowed = getattr(self._connectors[connector_id], "allowed_chat_ids", frozenset())
            if isinstance(chat_id, bool) or not isinstance(chat_id, int) or chat_id not in allowed:
                raise ValueError("Recipient is not on the owner's allowlist.")
            canonical["chat_id"] = chat_id
            # Every recipient of this connector is an allowlisted owner account.
            canonical["self"] = True
            template = _text_param(params, "template", MAX_MESSAGE_CHARS)
            # Only {name} and {name[field]} placeholders are allowed; no attributes, indexes or format specs.
            if "{" in _PLACEHOLDER_RE.sub("", template) or "}" in _PLACEHOLDER_RE.sub("", template):
                raise ValueError("Message template may only use {name} or {name[field]} placeholders.")
            canonical["template"] = template
        elif "path" in params:
            canonical["path"] = _text_param(params, "path", MAX_PATH_CHARS)
        return canonical

    def action_role_for(self, connector_id: str | None, action: str | None) -> str | None:
        """Role of a registered connector action, or None when the connector or action is unknown."""

        connector = self._connectors.get(connector_id) if isinstance(connector_id, str) else None
        if connector is None or not isinstance(action, str) or action not in connector.spec.actions:
            return None
        return action_role(action)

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
        param_hints={"search": {"query": "текст поискового запроса"}},
    )


class LocalChatConnector:
    """Writes a finished task's result into the local chat session the task came from."""

    def __init__(self, write_message: Callable[[str, str], None]) -> None:
        self.spec = ConnectorSpec("local-chat", "Локальный чат", "channel", frozenset({SEND_ACTION}))
        self.allowed_chat_ids: frozenset[int] = frozenset()
        self._write = write_message

    def available(self) -> bool:
        return True

    def run(self, action: str, params: dict[str, Any]) -> Any:
        session_id, text = params.get("session_id"), params.get("text")
        if action != SEND_ACTION or not isinstance(session_id, str) or not isinstance(text, str):
            raise ValueError("Local chat needs a session and a text.")
        self._write(session_id, text)
        return {"sent": True}


class MailAllowlistConnector:
    """Sends text by Mail.ru to allowlisted recipients only (owner decision 2026-12-29).

    Sends need no approval per letter; the daily limit is enforced by the mail adapter.
    The recipient is checked again at run time, not only when the step is created.
    """

    def __init__(
        self,
        send_mail: Callable[[str, str, str], None],
        allowed_recipients: frozenset[str],
        is_configured: Callable[[], bool],
        owner_recipient: str | None = None,
    ) -> None:
        self.spec = ConnectorSpec("mailru-send", "Почта Mail.ru: отправка по списку", "channel", frozenset({SEND_ACTION}))
        self.allowed_recipients = frozenset(item.strip().lower() for item in allowed_recipients)
        # The owner's own address, when it is on the list: where a task's result goes by mail.
        self.owner_recipient = owner_recipient.strip().lower() if owner_recipient else None
        self.allowed_chat_ids: frozenset[int] = frozenset()
        self._send_mail = send_mail
        self._is_configured = is_configured

    def available(self) -> bool:
        try:
            return bool(self.allowed_recipients) and bool(self._is_configured())
        except Exception:  # noqa: BLE001
            return False

    def run(self, action: str, params: dict[str, Any]) -> Any:
        recipient = str(params.get("recipient", "")).strip().lower()
        if action != SEND_ACTION or recipient not in self.allowed_recipients:
            raise ValueError("Recipient is not allowed.")
        self._send_mail(recipient, str(params["subject"]), str(params["text"]))
        return {"sent": True}


def cbr_rates_connector(fetch_xml: Callable[[str], bytes]) -> CallableConnector:
    """Central Bank of Russia daily rates: trusted source No. 1 for currency pairs.

    `fetch_xml` receives the fixed CBR URL and returns raw bytes. The parser reads
    only the matching currency row and never follows links from the feed.
    """

    def rate(params: dict[str, Any]) -> dict[str, Any]:
        root = ElementTree.fromstring(fetch_xml(CBR_RATES_URL))
        for valute in root.iter("Valute"):
            if (valute.findtext("CharCode") or "").strip().upper() != params["currency"]:
                continue
            nominal = int(valute.findtext("Nominal") or "1")
            value = float((valute.findtext("Value") or "").replace(",", ".")) / nominal
            return {
                "currency": params["currency"],
                "rate_rub": round(value, 4),
                "date": root.get("Date", ""),
                "source": "ЦБ РФ",
            }
        raise ValueError("Currency is not in the feed.")

    return CallableConnector(
        "cbr-rates",
        "Курсы ЦБ РФ (доверенный источник)",
        "source",
        {"rate": rate},
        lambda: True,
        param_hints={"rate": {"currency": "трёхбуквенный код валюты, например USD"}},
    )


class TelegramOwnerConnector:
    """Sends text to allowlisted Telegram users only. The sender is injected for tests."""

    def __init__(
        self,
        send_text: Callable[[int, str], None],
        allowed_chat_ids: frozenset[int],
        is_configured: Callable[[], bool],
        self_send_enabled: bool = False,
    ) -> None:
        self.spec = ConnectorSpec("telegram-owner", "Telegram (только владелец)", "channel", frozenset({SEND_ACTION}))
        self.allowed_chat_ids = frozenset(allowed_chat_ids)
        self.self_send_enabled = bool(self_send_enabled)
        self._send_text = send_text
        self._is_configured = is_configured

    def available(self) -> bool:
        try:
            return bool(self.allowed_chat_ids) and bool(self._is_configured())
        except Exception:  # noqa: BLE001
            return False

    def run(self, action: str, params: dict[str, Any]) -> Any:
        if action != SEND_ACTION or params.get("chat_id") not in self.allowed_chat_ids:
            raise ValueError("Recipient is not allowed.")
        self._send_text(params["chat_id"], params["text"])
        return {"sent": True}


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
