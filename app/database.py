from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import RLock
from typing import Any, Iterator
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from .channels import Channel
from .model_provider import validate_model_name


_SCHEMA_VERSION = 14
_FTS_TOKEN_RE = re.compile(r"[\w]+", re.UNICODE)
_CREDENTIAL_KEY_RE = re.compile(
    r"(?:password|passwd|secret|token|api[_-]?key|authorization|cookie|credential|private[_-]?key)",
    re.IGNORECASE,
)
_CREDENTIAL_VALUE_RE = re.compile(
    r"(?i)(?:\bBearer\s+[A-Za-z0-9._~+/-]{16,}=*"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,}"
    r"|ya29\.[A-Za-z0-9._-]{20,}|sk-[A-Za-z0-9_-]{20,})"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}"
    r"|https?://[^/\s:@]+:[^/\s@]+@[^\s]+)"
)
_LOCAL_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|/)")
_LOCAL_PATH_TEXT_RE = re.compile(
    r"(?i)(?:\b[A-Z]:[\\/][^\s\"'<>|]+|\\\\[^\s\\]+\\[^\s\"'<>|]+|file://(?:localhost)?[^\s\"'<>|]+|/(?:home|users|user|mnt|media|tmp|var|root|private)/[^\s\"'<>|]+)"
)
_CHECKPOINT_SECRET_KEY_RE = re.compile(
    r"(?:password|passwd|secret|token|api[_-]?key|authorization|cookie|credential|private[_-]?key|access[_-]?key)",
    re.IGNORECASE,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    channel TEXT NOT NULL CHECK (channel IN ('local', 'telegram', 'xiaozhi', 'mailru')),
    session_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel, session_id)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (channel, session_id)
        REFERENCES sessions (channel, session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ix_messages_session
    ON messages (channel, session_id, id);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    event TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('local', 'telegram', 'xiaozhi', 'mailru')),
    session_id TEXT NOT NULL,
    outcome TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_session
    ON audit_events (channel, session_id, id);

CREATE TABLE IF NOT EXISTS owner_profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    profile_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_entries (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    provenance_type TEXT NOT NULL CHECK (
        provenance_type IN ('owner_statement', 'model_inference', 'external_source')
    ),
    source_ref TEXT,
    status TEXT NOT NULL CHECK (status IN ('candidate', 'confirmed', 'stale', 'revoked')),
    confidence REAL NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
    privacy_class TEXT NOT NULL CHECK (privacy_class IN ('public', 'private', 'sensitive')),
    tags_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    verified_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_memory_status_updated
    ON memory_entries (status, updated_at DESC);

CREATE TABLE IF NOT EXISTS knowledge_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_ref TEXT,
    status TEXT NOT NULL CHECK (status IN ('candidate', 'verified', 'stale', 'revoked')),
    storage_permission TEXT NOT NULL CHECK (
        storage_permission IN ('allowed', 'temporary', 'unknown', 'not_applicable')
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    verified_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_knowledge_status_updated
    ON knowledge_entries (status, updated_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
    title,
    content,
    content='knowledge_entries',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS knowledge_ai AFTER INSERT ON knowledge_entries BEGIN
    INSERT INTO knowledge_fts(rowid, title, content)
    VALUES (new.id, new.title, new.content);
END;
CREATE TRIGGER IF NOT EXISTS knowledge_ad AFTER DELETE ON knowledge_entries BEGIN
    INSERT INTO knowledge_fts(knowledge_fts, rowid, title, content)
    VALUES ('delete', old.id, old.title, old.content);
END;
CREATE TRIGGER IF NOT EXISTS knowledge_au AFTER UPDATE ON knowledge_entries BEGIN
    INSERT INTO knowledge_fts(knowledge_fts, rowid, title, content)
    VALUES ('delete', old.id, old.title, old.content);
    INSERT INTO knowledge_fts(rowid, title, content)
    VALUES (new.id, new.title, new.content);
END;

CREATE TABLE IF NOT EXISTS journal_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    source_ref TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_journal_created
    ON journal_entries (created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS allowed_local_file_roots (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS remote_channel_state (
    channel TEXT PRIMARY KEY CHECK (channel IN ('telegram', 'mailru')),
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS remote_inbound_events (
    channel TEXT NOT NULL CHECK (channel IN ('telegram', 'mailru')),
    external_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processing', 'reply_ready', 'sent', 'failed', 'closed')),
    reply_text TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel, external_id)
);
CREATE INDEX IF NOT EXISTS ix_remote_inbound_status
    ON remote_inbound_events (channel, status, updated_at);

CREATE TABLE IF NOT EXISTS mail_outbound_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE,
    contact_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_mail_outbound_created
    ON mail_outbound_events (created_at DESC, status);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    task_type TEXT NOT NULL,
    title TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (
        status IN ('queued', 'running', 'paused', 'completed', 'failed', 'cancelled')
    ),
    checkpoint_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    error_code TEXT
);
CREATE INDEX IF NOT EXISTS ix_tasks_queue
    ON tasks (status, priority DESC, created_at);

CREATE TABLE IF NOT EXISTS gap_proposals (
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  day TEXT NOT NULL,
  goal TEXT NOT NULL,
  template_id TEXT,
  missing_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'dismissed'))
);

CREATE INDEX IF NOT EXISTS idx_gap_proposals_day ON gap_proposals (day);

CREATE TABLE IF NOT EXISTS work_items (
    id TEXT PRIMARY KEY,
    origin TEXT NOT NULL CHECK (origin IN ('global', 'aic', 'user')),
    parent_id TEXT REFERENCES work_items(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    goal TEXT NOT NULL,
    requested_level INTEGER NOT NULL CHECK (requested_level BETWEEN 1 AND 3),
    approved_level INTEGER NOT NULL DEFAULT 0 CHECK (approved_level BETWEEN 0 AND 3),
    status TEXT NOT NULL CHECK (
        status IN ('draft', 'awaiting_approval', 'active', 'paused', 'completed', 'cancelled')
    ),
    priority INTEGER NOT NULL DEFAULT 0 CHECK (priority BETWEEN 0 AND 9),
    step_budget INTEGER NOT NULL CHECK (step_budget BETWEEN 1 AND 200),
    steps_used INTEGER NOT NULL DEFAULT 0 CHECK (steps_used >= 0),
    money_budget INTEGER NOT NULL DEFAULT 0 CHECK (money_budget >= 0),
    error_code TEXT,
    schedule_time TEXT,
    last_run_date TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_work_items_status
    ON work_items (status, priority DESC, created_at);
CREATE INDEX IF NOT EXISTS ix_work_items_origin
    ON work_items (origin, status);

-- Owner's chat session bound to one task (режим 2, первый срез). Additive; one task per session.
CREATE TABLE IF NOT EXISTS session_projects (
    channel TEXT NOT NULL,
    session_id TEXT NOT NULL,
    work_item_id TEXT NOT NULL REFERENCES work_items(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel, session_id)
);

CREATE TABLE IF NOT EXISTS work_steps (
    id TEXT PRIMARY KEY,
    work_item_id TEXT NOT NULL REFERENCES work_items(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position >= 1),
    title TEXT NOT NULL,
    action_kind TEXT NOT NULL,
    params_json TEXT,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'awaiting_approval', 'held', 'authorized', 'running',
                   'done', 'failed', 'blocked', 'cancelled')
    ),
    result_text TEXT,
    executed_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    retry_after TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (work_item_id, position)
);

CREATE TABLE IF NOT EXISTS step_results (
    step_id TEXT PRIMARY KEY REFERENCES work_steps(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('ok', 'failed')),
    summary TEXT NOT NULL,
    artifact_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_memory (
    work_item_id TEXT NOT NULL REFERENCES work_items(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    artifact_id TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (work_item_id, key)
);

CREATE TABLE IF NOT EXISTS work_artifacts (
    id TEXT PRIMARY KEY,
    step_id TEXT NOT NULL REFERENCES work_steps(id) ON DELETE CASCADE,
    connector_id TEXT NOT NULL,
    action TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    byte_size INTEGER NOT NULL CHECK (byte_size >= 0),
    file_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_work_artifacts_expiry
    ON work_artifacts (expires_at) WHERE deleted_at IS NULL;

CREATE TABLE IF NOT EXISTS owner_approvals (
    id TEXT PRIMARY KEY,
    work_item_id TEXT NOT NULL REFERENCES work_items(id) ON DELETE CASCADE,
    step_id TEXT REFERENCES work_steps(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('task_scope', 'action', 'self_change_proposal')),
    requested_level INTEGER NOT NULL DEFAULT 0 CHECK (requested_level BETWEEN 0 AND 4),
    summary TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'consumed')),
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_owner_approvals_pending
    ON owner_approvals (status, created_at);
"""


def _channel_value(channel: Channel | str) -> str:
    return channel.value if isinstance(channel, Channel) else str(channel)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _json_load(value: str, fallback: Any) -> Any:
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return fallback


def _redact_export_value(value: Any, key: str | None = None) -> tuple[Any, int]:
    if key is not None and _CREDENTIAL_KEY_RE.search(key):
        return "[REDACTED]", 1
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        count = 0
        for child_key, child_value in value.items():
            sanitized, child_count = _redact_export_value(child_value, str(child_key))
            result[str(child_key)] = sanitized
            count += child_count
        return result, count
    if isinstance(value, list):
        result = []
        count = 0
        for child in value:
            sanitized, child_count = _redact_export_value(child)
            result.append(sanitized)
            count += child_count
        return result, count
    if isinstance(value, str):
        sanitized, secret_count = _CREDENTIAL_VALUE_RE.subn("[REDACTED]", value)
        sanitized, path_count = _LOCAL_PATH_TEXT_RE.subn("[LOCAL PATH REDACTED]", sanitized)
        return sanitized, secret_count + path_count
    return value, 0


def _portable_source_ref(source_ref: str | None) -> tuple[str | None, bool]:
    if not source_ref:
        return None, False
    value = source_ref.strip()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None, True
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None, True
    hostname = parsed.hostname
    hostname_lower = hostname.lower()
    if hostname_lower in {"localhost", "localhost.localdomain"} or hostname_lower.endswith((".local", ".lan", ".internal")):
        return None, True
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        return None, True
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    netloc = f"{hostname}:{port}" if port is not None else hostname
    safe = urlunsplit((parsed.scheme.lower(), netloc, parsed.path, "", ""))
    return safe, bool(parsed.username or parsed.password or parsed.query or parsed.fragment or safe != value)


def _validate_checkpoint(checkpoint: dict[str, Any]) -> str:
    if not isinstance(checkpoint, dict):
        raise ValueError("Checkpoint must be a JSON object.")
    try:
        encoded = _json_dump(checkpoint)
    except (TypeError, ValueError) as exc:
        raise ValueError("Checkpoint must contain finite JSON-compatible values only.") from exc
    if len(encoded.encode("utf-8")) > 16000:
        raise ValueError("Checkpoint exceeds the 16 KB limit.")

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if not isinstance(key, str) or len(key) > 100 or _CHECKPOINT_SECRET_KEY_RE.search(key):
                    raise ValueError("Checkpoint contains a disallowed credential-like field.")
                visit(child)
        elif isinstance(value, list):
            if len(value) > 1000:
                raise ValueError("Checkpoint list exceeds the item limit.")
            for child in value:
                visit(child)
        elif isinstance(value, str):
            if len(value) > 8000 or _CREDENTIAL_VALUE_RE.search(value) or _LOCAL_PATH_RE.match(value):
                raise ValueError("Checkpoint contains a disallowed credential-like value or local path.")
        elif value is not None and not isinstance(value, (bool, int, float)):
            raise ValueError("Checkpoint must contain JSON-compatible values only.")

    visit(checkpoint)
    return encoded



def _is_allowlisted_send(step: Any) -> bool:
    """True only for a stored mail step that the connector marked as a send to the mail allowlist."""
    try:
        params = json.loads(step["params_json"] or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(params, dict) and params.get("allowlisted") is True


def _has_external_read_before(connection: sqlite3.Connection, work_item_id: str, position: int) -> bool:
    """True when an earlier step of this task already read external text (search, source, mail read).

    Only steps that ran or were authorized count; pending, held, blocked, failed and cancelled steps
    did not read anything.
    """
    rows = connection.execute(
        """SELECT action_kind, params_json FROM work_steps
           WHERE work_item_id = ? AND position < ? AND status IN ('authorized', 'running', 'done')""",
        (work_item_id, position),
    ).fetchall()
    for row in rows:
        kind = row["action_kind"]
        if kind in ("web.search", "web.read", "source.read_connector"):
            return True
        if kind == "connector.call":
            try:
                stored = json.loads(row["params_json"] or "{}")
            except (TypeError, ValueError):
                stored = {}
            if isinstance(stored, dict) and stored.get("role") in ("read", "search"):
                return True
    return False


def _is_owner_self_send(step: Any) -> bool:
    """True only for a stored step that the connector marked as a send to the owner."""
    try:
        params = json.loads(step["params_json"] or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(params, dict) and params.get("self") is True

# Schedule days: weekdays are ISO numbers 1 (Mon) to 7 (Sun); dates are ISO YYYY-MM-DD.
# NULL weekdays means every day; NULL dates means no date restriction. Both set: both must match.
_WEEKDAY_SHORT = {1: "пн", 2: "вт", 3: "ср", 4: "чт", 5: "пт", 6: "сб", 7: "вс"}
_SCHEDULE_MAX_DATES = 60


def normalize_schedule_days(
    weekdays: list[int] | None, dates: list[str] | None
) -> tuple[str | None, str | None]:
    """Validate and store the day rule: comma lists, or None for no restriction."""

    weekday_text = None
    if weekdays is not None:
        if not weekdays:
            raise ValueError("Weekday list must not be empty.")
        for day in weekdays:
            if isinstance(day, bool) or not isinstance(day, int) or day not in _WEEKDAY_SHORT:
                raise ValueError("Weekdays are numbers from 1 (Monday) to 7 (Sunday).")
        weekday_text = ",".join(str(day) for day in sorted(set(weekdays)))
    date_text = None
    if dates is not None:
        if not dates:
            raise ValueError("Date list must not be empty.")
        if len(dates) > _SCHEDULE_MAX_DATES:
            raise ValueError(f"At most {_SCHEDULE_MAX_DATES} dates per schedule.")
        parsed = []
        for value in dates:
            if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError("Dates must be YYYY-MM-DD.")
            try:
                parsed.append(date.fromisoformat(value).isoformat())
            except ValueError:
                raise ValueError("Dates must be real calendar dates.") from None
        date_text = ",".join(sorted(set(parsed)))
    return weekday_text, date_text


def schedule_matches(weekdays: str | None, dates: str | None, local_date: str) -> bool:
    """True when a run is due on local_date under the stored day rule."""

    if dates and local_date not in dates.split(","):
        return False
    if weekdays and str(date.fromisoformat(local_date).isoweekday()) not in weekdays.split(","):
        return False
    return True


def schedule_label(item: dict[str, Any]) -> str | None:
    """Short human label for the owner, e.g. 'пн, ср, пт в 09:00'. None when nothing is scheduled."""

    time = item.get("schedule_time")
    if not time:
        return None
    weekdays, dates = item.get("schedule_weekdays"), item.get("schedule_dates")
    if dates:
        parts = []
        for value in dates.split(","):
            year, month, day = value.split("-")
            parts.append(f"{day}.{month}.{year}")
        days = "даты " + ", ".join(parts)
        if weekdays:
            days += " (" + ", ".join(_WEEKDAY_SHORT[int(d)] for d in weekdays.split(",")) + ")"
    elif weekdays:
        days = ", ".join(_WEEKDAY_SHORT[int(d)] for d in weekdays.split(","))
    else:
        days = "ежедневно"
    return f"{days} в {time}"


class SQLiteStore:
    """Local AIC state store.

    Raw chat messages, owner-approved memory, research notes, task checkpoints,
    journal summaries, and metadata-only audit events are kept in separate tables.
    This class never stores credentials or tool arguments in the audit table.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._db_lock = RLock()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10, isolation_level="DEFERRED")
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("PRAGMA secure_delete = ON")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with self._db_lock:
            connection = self._connect()
            try:
                yield connection
            finally:
                connection.close()

    @staticmethod
    def _migrate_work_steps(connection: sqlite3.Connection) -> None:
        """Additive v7 migration: v6 work_steps tables gain result columns."""

        columns = {row["name"] for row in connection.execute("PRAGMA table_info(work_steps)").fetchall()}
        if not columns:
            return
        with connection:
            if "params_json" not in columns:
                connection.execute("ALTER TABLE work_steps ADD COLUMN params_json TEXT")
            if "result_text" not in columns:
                connection.execute("ALTER TABLE work_steps ADD COLUMN result_text TEXT")
            if "executed_at" not in columns:
                connection.execute("ALTER TABLE work_steps ADD COLUMN executed_at TEXT")
        table_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'work_steps'"
        ).fetchone()
        if table_sql is not None and "'running'" not in str(table_sql["sql"]):
            SQLiteStore._rebuild_work_steps(connection)
        # v13: retry bookkeeping for source reads. Added after any rebuild so it survives it.
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(work_steps)").fetchall()}
        with connection:
            if "attempts" not in columns:
                connection.execute("ALTER TABLE work_steps ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            if "retry_after" not in columns:
                connection.execute("ALTER TABLE work_steps ADD COLUMN retry_after TEXT")

    @staticmethod
    def _rebuild_work_steps(connection: sqlite3.Connection) -> None:
        """v10: widen the step status set. Child rows are kept (foreign keys are off only here)."""

        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE work_steps_v10 (
                    id TEXT PRIMARY KEY,
                    work_item_id TEXT NOT NULL REFERENCES work_items(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL CHECK (position >= 1),
                    title TEXT NOT NULL,
                    action_kind TEXT NOT NULL,
                    params_json TEXT,
                    status TEXT NOT NULL CHECK (
                        status IN ('pending', 'awaiting_approval', 'held', 'authorized', 'running',
                                   'done', 'failed', 'blocked', 'cancelled')
                    ),
                    result_text TEXT,
                    executed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (work_item_id, position)
                )"""
            )
            connection.execute(
                """INSERT INTO work_steps_v10
                   (id, work_item_id, position, title, action_kind, params_json, status,
                    result_text, executed_at, created_at, updated_at)
                   SELECT id, work_item_id, position, title, action_kind, params_json, status,
                          result_text, executed_at, created_at, updated_at FROM work_steps"""
            )
            connection.execute("DROP TABLE work_steps")
            connection.execute("ALTER TABLE work_steps_v10 RENAME TO work_steps")
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                raise RuntimeError("Work step migration failed its foreign-key integrity check.")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.execute("PRAGMA foreign_keys = ON")

    @staticmethod
    def _migrate_work_items(connection: sqlite3.Connection) -> None:
        """Additive v9 migration: daily schedule columns on work items."""

        columns = {row["name"] for row in connection.execute("PRAGMA table_info(work_items)").fetchall()}
        if not columns:
            return
        with connection:
            if "schedule_time" not in columns:
                connection.execute("ALTER TABLE work_items ADD COLUMN schedule_time TEXT")
            if "last_run_date" not in columns:
                connection.execute("ALTER TABLE work_items ADD COLUMN last_run_date TEXT")
            if "schedule_weekdays" not in columns:
                connection.execute("ALTER TABLE work_items ADD COLUMN schedule_weekdays TEXT")
            if "schedule_dates" not in columns:
                connection.execute("ALTER TABLE work_items ADD COLUMN schedule_dates TEXT")
            if "reply_channel" not in columns:
                # Where the result goes when the goal does not name a channel: the channel the task came from.
                connection.execute("ALTER TABLE work_items ADD COLUMN reply_channel TEXT")
            if "reply_session" not in columns:
                connection.execute("ALTER TABLE work_items ADD COLUMN reply_session TEXT")
            if "money_budget" not in columns:
                connection.execute(
                    "ALTER TABLE work_items ADD COLUMN money_budget INTEGER NOT NULL DEFAULT 0 "
                    "CHECK (money_budget >= 0)"
                )
            if "execution" not in columns:
                # v14: 'steps' = planned steps from a template or the plan; 'loop' = the model proposes steps in the task loop.
                connection.execute(
                    "ALTER TABLE work_items ADD COLUMN execution TEXT NOT NULL DEFAULT 'steps' "
                    "CHECK (execution IN ('steps', 'loop'))"
                )

    @staticmethod
    def _migrate_journal_task_id(connection: sqlite3.Connection) -> None:
        """Additive migration: journal rows can name the work item (task) they belong to."""
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(journal_entries)").fetchall()}
        if not columns:
            return
        if "work_item_id" not in columns:
            with connection:
                connection.execute("ALTER TABLE journal_entries ADD COLUMN work_item_id TEXT")

    @staticmethod
    def _migrate_channel_constraints(connection: sqlite3.Connection) -> None:
        """Add the Mail.ru conversation channel without dropping old chat history."""
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'sessions'"
        ).fetchone()
        if row is None or "mailru" in str(row["sql"]).casefold():
            return

        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE sessions_v4 (
                    channel TEXT NOT NULL CHECK (channel IN ('local', 'telegram', 'xiaozhi', 'mailru')),
                    session_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (channel, session_id)
                )"""
            )
            connection.execute(
                """CREATE TABLE messages_v4 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (channel, session_id)
                        REFERENCES sessions_v4 (channel, session_id) ON DELETE CASCADE
                )"""
            )
            connection.execute(
                """CREATE TABLE audit_events_v4 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    event TEXT NOT NULL,
                    channel TEXT NOT NULL CHECK (channel IN ('local', 'telegram', 'xiaozhi', 'mailru')),
                    session_id TEXT NOT NULL,
                    outcome TEXT NOT NULL
                )"""
            )
            connection.execute(
                "INSERT INTO sessions_v4 SELECT channel, session_id, created_at, updated_at FROM sessions"
            )
            connection.execute(
                "INSERT INTO messages_v4 SELECT id, channel, session_id, role, content, created_at FROM messages"
            )
            connection.execute(
                "INSERT INTO audit_events_v4 SELECT id, created_at, event, channel, session_id, outcome FROM audit_events"
            )
            connection.execute("DROP TABLE messages")
            connection.execute("DROP TABLE audit_events")
            connection.execute("DROP TABLE sessions")
            connection.execute("ALTER TABLE sessions_v4 RENAME TO sessions")
            connection.execute("ALTER TABLE messages_v4 RENAME TO messages")
            connection.execute("ALTER TABLE audit_events_v4 RENAME TO audit_events")
            connection.execute("CREATE INDEX ix_messages_session ON messages (channel, session_id, id)")
            connection.execute("CREATE INDEX ix_audit_session ON audit_events (channel, session_id, id)")
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError("Channel migration failed its foreign-key integrity check.")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.execute("PRAGMA foreign_keys = ON")

    @staticmethod
    def _ensure_message_fts(connection: sqlite3.Connection, *, rebuild: bool) -> None:
        existed = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages_fts'"
        ).fetchone() is not None
        connection.execute(
            """CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts
               USING fts5(content, content='messages', content_rowid='id', tokenize='unicode61')"""
        )
        connection.execute(
            """CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
                   INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
               END"""
        )
        connection.execute(
            """CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN
                   INSERT INTO messages_fts(messages_fts, rowid, content)
                   VALUES ('delete', old.id, old.content);
               END"""
        )
        connection.execute(
            """CREATE TRIGGER IF NOT EXISTS messages_fts_au AFTER UPDATE ON messages BEGIN
                   INSERT INTO messages_fts(messages_fts, rowid, content)
                   VALUES ('delete', old.id, old.content);
                   INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
               END"""
        )
        if rebuild or not existed:
            connection.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            meta_exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
            ).fetchone()
            current_version = 0
            if meta_exists:
                row = connection.execute(
                    "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                ).fetchone()
                if row is not None:
                    try:
                        current_version = int(row["value"])
                    except (TypeError, ValueError) as exc:
                        raise RuntimeError("Database schema version is invalid; refusing to modify the database.") from exc
            if current_version > _SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database schema version {current_version} is newer than supported version {_SCHEMA_VERSION}."
                )

            # v0.1 had no schema version; its chat tables are preserved while the
            # new tables/indexes are added. Never silently downgrade a newer DB.
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(_SCHEMA)
            self._migrate_channel_constraints(connection)
            self._migrate_work_steps(connection)
            self._migrate_work_items(connection)
            self._migrate_journal_task_id(connection)
            self._ensure_message_fts(connection, rebuild=current_version < _SCHEMA_VERSION)
            with connection:
                connection.execute(
                    "INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(_SCHEMA_VERSION),),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO owner_profile (id, profile_json, updated_at) VALUES (1, '{}', ?)",
                    (_now(),),
                )
                # A process restart must not leave an orphaned task permanently
                # holding the single-worker slot. Its checkpoint remains intact.
                connection.execute(
                    """UPDATE tasks SET status = 'paused', error_code = 'interrupted_by_restart', updated_at = ?
                       WHERE status = 'running'""",
                    (_now(),),
                )

    # Owner-controlled primary model --------------------------------------

    def get_primary_model(self) -> str | None:
        """Read the persistent owner selection without exposing other metadata."""
        with self._connection() as connection:
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
            ).fetchone()
            if table is None:
                return None
            row = connection.execute(
                "SELECT value FROM schema_meta WHERE key = 'primary_model'"
            ).fetchone()
        if row is None:
            return None
        value = row["value"]
        if not isinstance(value, str):
            raise ValueError("Primary model metadata is invalid.")
        return value

    def set_primary_model(self, model: str) -> None:
        """Persist an owner selection and its audit entry in one transaction."""
        normalized = validate_model_name(model)
        timestamp = _now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT value FROM schema_meta WHERE key = 'primary_model'"
                ).fetchone()
                previous = row["value"] if row is not None else None
                if previous is not None and not isinstance(previous, str):
                    raise ValueError("Primary model metadata is invalid.")
                connection.execute(
                    """INSERT INTO schema_meta (key, value) VALUES ('primary_model', ?)
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                    (normalized,),
                )
                if previous != normalized:
                    previous_label = previous or "OLLAMA_MODEL"
                    summary = (
                        "Владелец через локальный веб-интерфейс изменил основную модель: "
                        f"{previous_label} → {normalized}."
                    )
                    safe_summary, _ = _redact_export_value(summary)
                    connection.execute(
                        """INSERT INTO journal_entries (event_type, summary, source_ref, created_at)
                           VALUES ('primary_model_changed', ?, NULL, ?)""",
                        (safe_summary, timestamp),
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    # Conversation history -------------------------------------------------

    def get_history(self, channel: Channel | str, session_id: str, limit: int) -> list[dict[str, str]]:
        if limit <= 0:
            return []
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT role, content FROM messages
                   WHERE channel = ? AND session_id = ?
                   ORDER BY id DESC LIMIT ?""",
                (_channel_value(channel), str(session_id), limit),
            ).fetchall()
        return [{"role": row["role"], "content": row["content"]} for row in reversed(rows)]

    def append_turn(
        self,
        channel: Channel | str,
        session_id: str,
        user_message: str,
        assistant_message: str,
    ) -> None:
        channel_value = _channel_value(channel)
        session_key = str(session_id)
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """INSERT INTO sessions (channel, session_id, created_at, updated_at)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(channel, session_id)
                       DO UPDATE SET updated_at = excluded.updated_at""",
                    (channel_value, session_key, timestamp, timestamp),
                )
                connection.executemany(
                    """INSERT INTO messages (channel, session_id, role, content, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    [
                        (channel_value, session_key, "user", user_message, timestamp),
                        (channel_value, session_key, "assistant", assistant_message, timestamp),
                    ],
                )

    def add_assistant_message(self, channel: Channel | str, session_id: str, text: str) -> None:
        """A message from AIC without a user turn: a finished task's result in the chat it came from."""
        channel_value = _channel_value(channel)
        session_key = str(session_id)
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """INSERT INTO sessions (channel, session_id, created_at, updated_at)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(channel, session_id)
                       DO UPDATE SET updated_at = excluded.updated_at""",
                    (channel_value, session_key, timestamp, timestamp),
                )
                connection.execute(
                    """INSERT INTO messages (channel, session_id, role, content, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (channel_value, session_key, "assistant", text, timestamp),
                )

    def message_count(self, channel: Channel | str, session_id: str) -> int:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM messages WHERE channel = ? AND session_id = ?",
                (_channel_value(channel), str(session_id)),
            ).fetchone()
        return int(row["count"])

    @staticmethod
    def _history_channels(channel: str | None = None) -> tuple[str, ...]:
        allowed = ("local", "telegram", "mailru")
        if channel is None:
            return allowed
        if channel not in allowed:
            raise ValueError("History channel is not available for owner search.")
        return (channel,)

    def list_history_sessions(self, *, channel: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("History session limit is invalid.")
        channels = self._history_channels(channel)
        placeholders = ",".join("?" for _ in channels)
        with self._connection() as connection:
            rows = connection.execute(
                f"""SELECT s.channel, s.session_id, s.created_at, s.updated_at,
                           COUNT(m.id) AS message_count,
                           (SELECT content FROM messages AS last
                            WHERE last.channel = s.channel AND last.session_id = s.session_id
                            ORDER BY last.id DESC LIMIT 1) AS last_message
                    FROM sessions AS s
                    LEFT JOIN messages AS m ON m.channel = s.channel AND m.session_id = s.session_id
                    WHERE s.channel IN ({placeholders})
                    GROUP BY s.channel, s.session_id, s.created_at, s.updated_at
                    HAVING COUNT(m.id) > 0
                    ORDER BY s.updated_at DESC, s.channel, s.session_id
                    LIMIT ?""",
                (*channels, limit),
            ).fetchall()
        return [
            {
                "channel": row["channel"],
                "session_id": row["session_id"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "message_count": int(row["message_count"]),
                "last_message": str(row["last_message"] or "")[:240],
            }
            for row in rows
        ]

    def list_history_messages(
        self,
        channel: str,
        session_id: str,
        *,
        before_id: int | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        channels = self._history_channels(channel)
        session_key = str(session_id)
        if not session_key or len(session_key) > 128:
            raise ValueError("History session identifier is invalid.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("History message limit is invalid.")
        if before_id is not None and (isinstance(before_id, bool) or not isinstance(before_id, int) or before_id < 1):
            raise ValueError("History pagination cursor is invalid.")
        sql = """SELECT id, role, content, created_at FROM messages
                 WHERE channel = ? AND session_id = ?"""
        params: list[Any] = [channels[0], session_key]
        if before_id is not None:
            sql += " AND id < ?"
            params.append(before_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit + 1)
        with self._connection() as connection:
            rows = connection.execute(sql, params).fetchall()
        has_more = len(rows) > limit
        selected = list(reversed(rows[:limit]))
        return {
            "messages": [
                {"id": int(row["id"]), "role": row["role"], "content": row["content"], "created_at": row["created_at"]}
                for row in selected
            ],
            "has_more": has_more,
            "before_id": int(selected[0]["id"]) if has_more and selected else None,
        }

    @staticmethod
    def _history_match_expression(query: str) -> str:
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise ValueError("History search query is invalid.")
        stop_words = {
            "and", "are", "for", "from", "have", "in", "me", "my", "of", "the", "to", "you",
            "был", "была", "были", "в", "вы", "где", "давал", "для", "если", "же", "за", "и", "из",
            "или", "мне", "мой", "моя", "мы", "на", "не", "но", "о", "об", "он", "она", "они",
            "раньше", "с", "себе", "сказал", "сказала", "со", "так", "то", "что", "это", "я", "ты",
        }
        tokens = [token.casefold() for token in _FTS_TOKEN_RE.findall(query)]
        tokens = list(dict.fromkeys(token for token in tokens if len(token) >= 2 and token not in stop_words))[:12]
        if not tokens:
            tokens = list(dict.fromkeys(token.casefold() for token in _FTS_TOKEN_RE.findall(query)))[:6]
        if not tokens:
            raise ValueError("History search query contains no searchable words.")
        return " OR ".join(f'"{token}"*' for token in tokens)

    def search_history(
        self,
        query: str,
        *,
        channel: str | None = None,
        session_id: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search only locally stored owner-visible conversation turns; never contacts a provider."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ValueError("History result limit is invalid.")
        channels = self._history_channels(channel)
        if session_id is not None and (not session_id or len(session_id) > 128):
            raise ValueError("History session identifier is invalid.")
        match = self._history_match_expression(query)
        placeholders = ",".join("?" for _ in channels)
        sql = f"""SELECT m.id, m.channel, m.session_id, m.role, m.content, m.created_at,
                           snippet(messages_fts, 0, '', '', '…', 36) AS excerpt,
                           bm25(messages_fts) AS rank
                    FROM messages_fts
                    JOIN messages AS m ON m.id = messages_fts.rowid
                    WHERE messages_fts MATCH ? AND m.channel IN ({placeholders})"""
        params: list[Any] = [match, *channels]
        if session_id is not None:
            sql += " AND m.session_id = ?"
            params.append(str(session_id))
        sql += " ORDER BY rank ASC, m.id DESC LIMIT ?"
        params.append(limit)
        with self._connection() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [
            {
                "id": int(row["id"]),
                "channel": row["channel"],
                "session_id": row["session_id"],
                "role": row["role"],
                "created_at": row["created_at"],
                "excerpt": str(row["excerpt"] or row["content"])[:1600],
                "content": str(row["content"])[:5000],
            }
            for row in rows
        ]

    @staticmethod
    def _validate_history_delete_plan(plan: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(plan, dict):
            raise ValueError("History deletion plan is invalid.")
        target = plan.get("target")
        if target == "all" and set(plan) == {"target"}:
            return {"target": "all"}
        if target == "session" and set(plan) == {"target", "channel", "session_id"}:
            channel = plan.get("channel")
            session_id = plan.get("session_id")
            if channel not in {"local", "telegram", "mailru"} or not isinstance(session_id, str) or not 1 <= len(session_id) <= 128:
                raise ValueError("History session deletion target is invalid.")
            return {"target": "session", "channel": channel, "session_id": session_id}
        if target == "messages" and set(plan) == {"target", "message_ids"}:
            values = plan.get("message_ids")
            if (
                not isinstance(values, list)
                or not 1 <= len(values) <= 500
                or any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in values)
            ):
                raise ValueError("History message deletion target is invalid.")
            return {"target": "messages", "message_ids": sorted(set(values))}
        raise ValueError("History deletion plan is invalid.")

    @staticmethod
    def _history_delete_where(plan: dict[str, Any], alias: str = "m") -> tuple[str, tuple[Any, ...]]:
        if plan["target"] == "all":
            return f"{alias}.channel IN ('local', 'telegram', 'mailru')", ()
        if plan["target"] == "session":
            return f"{alias}.channel = ? AND {alias}.session_id = ?", (plan["channel"], plan["session_id"])
        message_ids = plan["message_ids"]
        placeholders = ",".join("?" for _ in message_ids)
        return f"{alias}.channel IN ('local', 'telegram', 'mailru') AND {alias}.id IN ({placeholders})", tuple(message_ids)

    @classmethod
    def _history_remote_events_to_clear(
        cls,
        connection: sqlite3.Connection,
        plan: dict[str, Any],
    ) -> list[sqlite3.Row]:
        if not cls._table_exists(connection, "remote_inbound_events"):
            return []
        if plan["target"] == "all":
            return connection.execute(
                """SELECT channel, external_id, status, reply_text FROM remote_inbound_events
                   WHERE channel IN ('telegram', 'mailru') AND status IN ('processing', 'reply_ready')"""
            ).fetchall()
        if plan["target"] == "session":
            if plan["channel"] not in {"telegram", "mailru"}:
                return []
            return connection.execute(
                """SELECT channel, external_id, status, reply_text FROM remote_inbound_events
                   WHERE channel = ? AND session_id = ? AND status IN ('processing', 'reply_ready')""",
                (plan["channel"], plan["session_id"]),
            ).fetchall()
        message_ids = plan["message_ids"]
        placeholders = ",".join("?" for _ in message_ids)
        return connection.execute(
            f"""SELECT DISTINCT e.channel, e.external_id, e.status, e.reply_text
                FROM remote_inbound_events AS e
                JOIN messages AS m ON m.channel = e.channel AND m.session_id = e.session_id
                WHERE e.channel IN ('telegram', 'mailru') AND e.status = 'reply_ready'
                  AND e.reply_text IS NOT NULL AND m.role = 'assistant'
                  AND m.content = e.reply_text AND m.id IN ({placeholders})""",
            tuple(message_ids),
        ).fetchall()

    @classmethod
    def _history_delete_counts(cls, connection: sqlite3.Connection, plan: dict[str, Any]) -> dict[str, int]:
        where, params = cls._history_delete_where(plan)
        messages = int(connection.execute(f"SELECT COUNT(*) FROM messages AS m WHERE {where}", params).fetchone()[0])
        if plan["target"] == "all":
            sessions = int(connection.execute(
                "SELECT COUNT(*) FROM sessions WHERE channel IN ('local', 'telegram', 'mailru')"
            ).fetchone()[0])
        elif plan["target"] == "session":
            sessions = int(connection.execute(
                "SELECT COUNT(*) FROM sessions WHERE channel = ? AND session_id = ?",
                (plan["channel"], plan["session_id"]),
            ).fetchone()[0])
        else:
            sessions = int(connection.execute(
                f"SELECT COUNT(*) FROM (SELECT DISTINCT m.channel, m.session_id FROM messages AS m WHERE {where})",
                params,
            ).fetchone()[0])
        remote_events = cls._history_remote_events_to_clear(connection, plan)
        return {
            "messages": messages,
            "sessions": sessions,
            "remote_pending_events": len(remote_events),
            "remote_reply_texts": sum(1 for row in remote_events if row["reply_text"] is not None),
        }

    def preview_history_deletion(self, plan: dict[str, Any]) -> dict[str, int]:
        validated = self._validate_history_delete_plan(plan)
        with self._connection() as connection:
            counts = self._history_delete_counts(connection, validated)
        counts.update({
            "backups": 0,
            "backup_messages": 0,
            "backup_sessions": 0,
            "backup_remote_pending_events": 0,
            "backup_remote_reply_texts": 0,
            "backup_files": 0,
            "backups_unreadable": 0,
        })
        backup_pattern = f"{self.path.name}.aic-backup-*.bak"
        for backup_path in self.path.parent.glob(backup_pattern):
            if not backup_path.is_file():
                continue
            counts["backup_files"] += 1
            try:
                backup_connection = sqlite3.connect(backup_path, timeout=5)
                backup_connection.row_factory = sqlite3.Row
                try:
                    if not self._table_exists(backup_connection, "messages") or not self._table_exists(backup_connection, "sessions"):
                        counts["backups_unreadable"] += 1
                        continue
                    backup_counts = self._history_delete_counts(backup_connection, validated)
                    if (
                        backup_counts["messages"]
                        or backup_counts["sessions"]
                        or backup_counts["remote_pending_events"]
                    ):
                        counts["backups"] += 1
                        counts["backup_messages"] += backup_counts["messages"]
                        counts["backup_sessions"] += backup_counts["sessions"]
                        counts["backup_remote_pending_events"] += backup_counts["remote_pending_events"]
                        counts["backup_remote_reply_texts"] += backup_counts["remote_reply_texts"]
                finally:
                    backup_connection.close()
            except (OSError, sqlite3.DatabaseError):
                counts["backups_unreadable"] += 1
        return counts

    @classmethod
    def _apply_history_deletion_connection(cls, connection: sqlite3.Connection, plan: dict[str, Any]) -> dict[str, int]:
        where, params = cls._history_delete_where(plan)
        pending_remote_events = cls._history_remote_events_to_clear(connection, plan)
        session_rows = connection.execute(
            f"SELECT DISTINCT m.channel, m.session_id FROM messages AS m WHERE {where}", params
        ).fetchall()
        pairs = [(str(row["channel"]), str(row["session_id"])) for row in session_rows]
        message_cursor = connection.execute(f"DELETE FROM messages AS m WHERE {where}", params)
        deleted_messages = max(0, message_cursor.rowcount)
        deleted_audit = 0
        if plan["target"] == "all":
            audit_cursor = connection.execute("DELETE FROM audit_events WHERE channel IN ('local', 'telegram', 'mailru')")
            deleted_audit += max(0, audit_cursor.rowcount)
        elif plan["target"] == "session":
            audit_cursor = connection.execute(
                "DELETE FROM audit_events WHERE channel = ? AND session_id = ?",
                (plan["channel"], plan["session_id"]),
            )
            deleted_audit += max(0, audit_cursor.rowcount)

        empty_sessions = connection.execute(
            """SELECT s.channel, s.session_id FROM sessions AS s
               WHERE s.channel IN ('local', 'telegram', 'mailru')
                 AND NOT EXISTS (SELECT 1 FROM messages AS m
                                 WHERE m.channel = s.channel AND m.session_id = s.session_id)"""
        ).fetchall()
        removed_sessions = 0
        for row in empty_sessions:
            channel, session_id = str(row["channel"]), str(row["session_id"])
            if plan["target"] == "session" and (channel, session_id) != (plan["channel"], plan["session_id"]):
                continue
            if plan["target"] == "messages" and (channel, session_id) not in pairs:
                continue
            if channel not in {"local", "telegram", "mailru"}:
                continue
            audit_cursor = connection.execute(
                "DELETE FROM audit_events WHERE channel = ? AND session_id = ?", (channel, session_id)
            )
            deleted_audit += max(0, audit_cursor.rowcount)
            connection.execute("DELETE FROM sessions WHERE channel = ? AND session_id = ?", (channel, session_id))
            removed_sessions += 1

        remote_events_cancelled = 0
        remote_reply_records_cleared = 0
        timestamp = _now()
        for row in pending_remote_events:
            cursor = connection.execute(
                """UPDATE remote_inbound_events
                   SET status = 'closed', reply_text = NULL, updated_at = ?
                   WHERE channel = ? AND external_id = ? AND status IN ('processing', 'reply_ready')""",
                (timestamp, str(row["channel"]), str(row["external_id"])),
            )
            if cursor.rowcount:
                remote_events_cancelled += cursor.rowcount
                if row["reply_text"] is not None:
                    remote_reply_records_cleared += cursor.rowcount

        return {
            "messages_deleted": deleted_messages,
            "sessions_deleted": removed_sessions,
            "audit_records_deleted": deleted_audit,
            "remote_events_cancelled": remote_events_cancelled,
            "remote_reply_records_cleared": remote_reply_records_cleared,
        }

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table_name,)
        ).fetchone() is not None

    def apply_history_deletion(self, plan: dict[str, Any], *, purge_backups: bool = False) -> dict[str, Any]:
        """Delete owner-selected chat records; optional backup scrubbing is explicitly irreversible."""
        validated = self._validate_history_delete_plan(plan)
        if not isinstance(purge_backups, bool):
            raise ValueError("History backup deletion choice is invalid.")
        with self._db_lock:
            with self._connection() as connection:
                preview = self._history_delete_counts(connection, validated)
            has_deletions = any(
                preview[key] > 0
                for key in ("messages", "sessions", "remote_pending_events")
            )
            backup_id = self._create_backup_locked() if has_deletions and not purge_backups else None
            deleted: dict[str, int] = {
                "messages_deleted": 0,
                "sessions_deleted": 0,
                "audit_records_deleted": 0,
                "remote_events_cancelled": 0,
                "remote_reply_records_cleared": 0,
            }
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    deleted = self._apply_history_deletion_connection(connection, validated)
                    connection.commit()
                    if purge_backups:
                        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                        connection.execute("VACUUM")
                except Exception:
                    connection.rollback()
                    raise
            backups_scrubbed = 0
            backups_failed = 0
            if purge_backups:
                for backup_path in self.path.parent.glob(f"{self.path.name}.aic-backup-*.bak"):
                    if not backup_path.is_file():
                        continue
                    try:
                        backup_connection = sqlite3.connect(backup_path, timeout=10)
                        backup_connection.row_factory = sqlite3.Row
                        try:
                            backup_connection.execute("PRAGMA foreign_keys = ON")
                            backup_connection.execute("PRAGMA secure_delete = ON")
                            if not self._table_exists(backup_connection, "messages"):
                                raise sqlite3.DatabaseError("Backup has no supported message table.")
                            backup_connection.execute("BEGIN IMMEDIATE")
                            self._apply_history_deletion_connection(backup_connection, validated)
                            backup_connection.commit()
                            backup_connection.execute("VACUUM")
                            check = backup_connection.execute("PRAGMA quick_check").fetchone()
                            if check is None or check[0] != "ok":
                                raise sqlite3.DatabaseError("Backup integrity check failed after scrubbing.")
                            backups_scrubbed += 1
                        finally:
                            backup_connection.close()
                    except (OSError, sqlite3.DatabaseError, ValueError):
                        backups_failed += 1
            return {
                **deleted,
                "backup_id": backup_id,
                "backups_scrubbed": backups_scrubbed,
                "backups_failed": backups_failed,
                "purge_backups": purge_backups,
                "secure_physical_erasure_guaranteed": False,
            }

    # Owner profile --------------------------------------------------------

    def get_profile(self) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute("SELECT profile_json FROM owner_profile WHERE id = 1").fetchone()
        return _json_load(row["profile_json"], {}) if row else {}

    def set_profile(self, profile: dict[str, Any]) -> dict[str, Any]:
        encoded = _json_dump(profile)
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """INSERT INTO owner_profile (id, profile_json, updated_at)
                       VALUES (1, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                           profile_json = excluded.profile_json,
                           updated_at = excluded.updated_at""",
                    (encoded, _now()),
                )
        return profile

    def get_prompt_context(self, char_budget: int, query: str | None = None) -> list[dict[str, Any]]:
        """Return a bounded, redacted subset of owner-approved context for local chat."""
        if char_budget <= 0:
            return []
        context: list[dict[str, Any]] = []
        used = 2  # Account for the JSON array brackets in the configured budget.

        def add_if_fits(record: dict[str, Any]) -> bool:
            nonlocal used
            encoded = _json_dump(record)
            cost = len(encoded) + (1 if context else 0)
            if used + cost > char_budget:
                return False
            context.append(record)
            used += cost
            return True

        profile = self.get_profile()
        sanitized_profile, _ = _redact_export_value(profile)
        if sanitized_profile:
            full_record = {"type": "owner_profile", "data": sanitized_profile}
            if not add_if_fits(full_record):
                leaves: list[tuple[str, Any]] = []

                def flatten(value: Any, path: tuple[str, ...] = (), depth: int = 0) -> None:
                    if len(leaves) >= 80 or depth > 5:
                        return
                    if isinstance(value, dict):
                        for key, child in value.items():
                            flatten(child, (*path, str(key)), depth + 1)
                    elif isinstance(value, list):
                        for index, child in enumerate(value):
                            flatten(child, (*path, str(index)), depth + 1)
                    else:
                        leaves.append((".".join(path), value))

                flatten(sanitized_profile)
                for field, value in leaves:
                    if not add_if_fits({"type": "owner_profile_field", "field": field, "value": value}):
                        continue

        for item in self.list_memory("confirmed", limit=100):
            if item["privacy_class"] not in {"public", "private"}:
                continue
            record, _ = _redact_export_value(
                {
                    "type": "confirmed_memory",
                    "kind": item["kind"],
                    "content": item["content"],
                    "provenance_type": item["provenance_type"],
                    "tags": item["tags"],
                    "updated_at": item["updated_at"],
                }
            )
            add_if_fits(record)

        if query and used < char_budget:
            for item in self.search_knowledge(query, limit=10, status="verified"):
                if item["source_type"] in {"search_api", "web_api", "external_search", "primary_source"} and item["storage_permission"] != "allowed":
                    continue
                safe_ref, _ = _portable_source_ref(item["source_ref"])
                record, _ = _redact_export_value(
                    {
                        "type": "verified_knowledge",
                        "title": item["title"],
                        "content": item["content"],
                        "source_type": item["source_type"],
                        "source_ref": safe_ref,
                    }
                )
                add_if_fits(record)
        return context

    def export_portable_bundle(self, include_sensitive: bool = False) -> dict[str, Any]:
        """Export curated data only; raw chats, journals, audit data, tasks and secrets are excluded."""
        with self._connection() as connection:
            profile_row = connection.execute(
                "SELECT profile_json, updated_at FROM owner_profile WHERE id = 1"
            ).fetchone()
            memory_rows = connection.execute(
                "SELECT * FROM memory_entries ORDER BY created_at, id"
            ).fetchall()
            knowledge_rows = connection.execute(
                "SELECT * FROM knowledge_entries ORDER BY created_at, id"
            ).fetchall()

        profile = _json_load(profile_row["profile_json"], {}) if profile_row else {}
        safe_profile, redaction_count = _redact_export_value(profile)
        memory: list[dict[str, Any]] = []
        knowledge: list[dict[str, Any]] = []
        excluded_sensitive_memory = 0
        excluded_restricted_knowledge = 0
        source_refs_redacted = 0

        for row in memory_rows:
            item = self._memory_row(row)
            if item["privacy_class"] == "sensitive" and not include_sensitive:
                excluded_sensitive_memory += 1
                continue
            safe_ref, ref_was_redacted = _portable_source_ref(item["source_ref"])
            clean, count = _redact_export_value(
                {
                    "id": item["id"],
                    "kind": item["kind"],
                    "content": item["content"],
                    "provenance_type": item["provenance_type"],
                    "source_ref": safe_ref,
                    "status": item["status"],
                    "confidence": item["confidence"],
                    "privacy_class": item["privacy_class"],
                    "tags": item["tags"],
                    "created_at": item["created_at"],
                    "updated_at": item["updated_at"],
                    "verified_at": item["verified_at"],
                }
            )
            clean["source_ref_redacted"] = ref_was_redacted
            memory.append(clean)
            redaction_count += count
            source_refs_redacted += int(ref_was_redacted)

        for row in knowledge_rows:
            item = dict(row)
            is_external = item["source_type"] in {"search_api", "web_api", "external_search", "primary_source"}
            if item["storage_permission"] in {"temporary", "unknown"} or (
                is_external and item["storage_permission"] != "allowed"
            ):
                excluded_restricted_knowledge += 1
                continue
            safe_ref, ref_was_redacted = _portable_source_ref(item["source_ref"])
            clean, count = _redact_export_value(
                {
                    "id": item["id"],
                    "title": item["title"],
                    "content": item["content"],
                    "source_type": item["source_type"],
                    "source_ref": safe_ref,
                    "status": item["status"],
                    "storage_permission": item["storage_permission"],
                    "created_at": item["created_at"],
                    "updated_at": item["updated_at"],
                    "verified_at": item["verified_at"],
                }
            )
            clean["source_ref_redacted"] = ref_was_redacted
            knowledge.append(clean)
            redaction_count += count
            source_refs_redacted += int(ref_was_redacted)

        return {
            "format": "aic.portable.bundle",
            "version": 1,
            "exported_at": _now(),
            "profile": safe_profile,
            "profile_updated_at": profile_row["updated_at"] if profile_row else None,
            "memory": memory,
            "knowledge": knowledge,
            "scope": {
                "raw_chat_history": "excluded",
                "audit_events": "excluded",
                "daily_journal": "excluded",
                "task_queue": "excluded",
                "credentials": "credential store excluded; recognized credential-like fields and patterns redacted",
                "sensitive_memory_included": include_sensitive,
                "external_content_without_confirmed_storage_rights": "excluded",
            },
            "exclusions": {
                "sensitive_memory_entries": excluded_sensitive_memory,
                "restricted_knowledge_entries": excluded_restricted_knowledge,
            },
            "redactions": {
                "recognized_content_redactions": redaction_count,
                "source_references": source_refs_redacted,
            },
        }

    # Portable import/restore ----------------------------------------------

    @staticmethod
    def _merge_portable_profile(
        current: Any,
        incoming: dict[str, Any],
    ) -> tuple[Any, int, int]:
        if not isinstance(current, dict):
            return current, 1, 0
        merged = dict(current)
        conflicts = 0
        additions = 0
        for field in ("goals", "constraints"):
            incoming_values = incoming.get(field, [])
            if not incoming_values:
                continue
            existing_values = merged.get(field, [])
            if not isinstance(existing_values, list):
                conflicts += len(incoming_values)
                continue
            combined = list(existing_values)
            for value in incoming_values:
                if value not in combined:
                    combined.append(value)
                    additions += 1
            if combined != existing_values:
                merged[field] = combined
        incoming_preferences = incoming.get("preferences", {})
        if incoming_preferences:
            existing_preferences = merged.get("preferences", {})
            if not isinstance(existing_preferences, dict):
                conflicts += len(incoming_preferences)
            else:
                combined_preferences = dict(existing_preferences)
                for key, value in incoming_preferences.items():
                    if key not in combined_preferences:
                        combined_preferences[key] = value
                        additions += 1
                    elif combined_preferences[key] != value:
                        conflicts += 1
                if combined_preferences != existing_preferences:
                    merged["preferences"] = combined_preferences
        return merged, conflicts, additions

    @staticmethod
    def _memory_identity(
        kind: str,
        content: str,
        provenance_type: str,
        source_ref: str | None,
        privacy_class: str,
        tags: list[str],
    ) -> tuple[Any, ...]:
        return kind, content, provenance_type, source_ref, privacy_class, tuple(tags)

    @staticmethod
    def _knowledge_identity(
        title: str,
        content: str,
        source_type: str,
        source_ref: str | None,
        storage_permission: str,
    ) -> tuple[Any, ...]:
        return title, content, source_type, source_ref, storage_permission

    def preview_portable_import(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Count merge results without writing or echoing imported content."""
        with self._connection() as connection:
            profile_row = connection.execute("SELECT profile_json FROM owner_profile WHERE id = 1").fetchone()
            current_profile = _json_load(profile_row["profile_json"], {}) if profile_row else {}
            merged_profile, profile_conflicts, profile_additions = self._merge_portable_profile(
                current_profile, payload["profile"]
            )
            existing_memory = {
                self._memory_identity(
                    row["kind"], row["content"], row["provenance_type"], row["source_ref"],
                    row["privacy_class"], _json_load(row["tags_json"], []),
                )
                for row in connection.execute(
                    "SELECT kind, content, provenance_type, source_ref, privacy_class, tags_json FROM memory_entries"
                ).fetchall()
            }
            existing_knowledge = {
                self._knowledge_identity(
                    row["title"], row["content"], row["source_type"], row["source_ref"], row["storage_permission"]
                )
                for row in connection.execute(
                    "SELECT title, content, source_type, source_ref, storage_permission FROM knowledge_entries"
                ).fetchall()
            }
        memory_additions = 0
        for item in payload["memory"]:
            identity = self._memory_identity(
                item["kind"], item["content"], item["provenance_type"], item["source_ref"],
                item["privacy_class"], item["tags"],
            )
            if identity not in existing_memory:
                memory_additions += 1
                existing_memory.add(identity)
        knowledge_additions = 0
        for item in payload["knowledge"]:
            identity = self._knowledge_identity(
                item["title"], item["content"], item["source_type"], item["source_ref"],
                item["storage_permission"],
            )
            if identity not in existing_knowledge:
                knowledge_additions += 1
                existing_knowledge.add(identity)
        return {
            "profile_changes": merged_profile != current_profile,
            "profile_additions": profile_additions,
            "profile_conflicts": profile_conflicts,
            "memory_additions": memory_additions,
            "memory_duplicates": len(payload["memory"]) - memory_additions,
            "knowledge_additions": knowledge_additions,
            "knowledge_duplicates": len(payload["knowledge"]) - knowledge_additions,
        }

    def import_portable_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Back up first, then atomically merge curated entries as review candidates."""
        with self._db_lock:
            preview = self.preview_portable_import(payload)
            has_changes = bool(
                preview["profile_changes"] or preview["memory_additions"] or preview["knowledge_additions"]
            )
            backup_id = self._create_backup_locked() if has_changes else None
            result = self._apply_portable_payload(payload)
            result["backup_id"] = backup_id
            return result

    def _apply_portable_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        timestamp = _now()
        memory_added = 0
        memory_duplicates = 0
        knowledge_added = 0
        knowledge_duplicates = 0
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                profile_row = connection.execute(
                    "SELECT profile_json FROM owner_profile WHERE id = 1"
                ).fetchone()
                current_profile = _json_load(profile_row["profile_json"], {}) if profile_row else {}
                merged_profile, profile_conflicts, profile_additions = self._merge_portable_profile(
                    current_profile, payload["profile"]
                )
                profile_changed = merged_profile != current_profile
                if profile_changed:
                    connection.execute(
                        """INSERT INTO owner_profile (id, profile_json, updated_at) VALUES (1, ?, ?)
                           ON CONFLICT(id) DO UPDATE SET profile_json = excluded.profile_json,
                               updated_at = excluded.updated_at""",
                        (_json_dump(merged_profile), timestamp),
                    )

                memory_rows = connection.execute(
                    "SELECT kind, content, provenance_type, source_ref, privacy_class, tags_json FROM memory_entries"
                ).fetchall()
                existing_memory = {
                    self._memory_identity(
                        row["kind"], row["content"], row["provenance_type"], row["source_ref"],
                        row["privacy_class"], _json_load(row["tags_json"], []),
                    )
                    for row in memory_rows
                }
                for item in payload["memory"]:
                    identity = self._memory_identity(
                        item["kind"], item["content"], item["provenance_type"], item["source_ref"],
                        item["privacy_class"], item["tags"],
                    )
                    if identity in existing_memory:
                        memory_duplicates += 1
                        continue
                    connection.execute(
                        """INSERT INTO memory_entries
                           (id, kind, content, provenance_type, source_ref, status, confidence,
                            privacy_class, tags_json, created_at, updated_at, verified_at)
                           VALUES (?, ?, ?, ?, ?, 'candidate', ?, ?, ?, ?, ?, NULL)""",
                        (
                            str(uuid4()), item["kind"], item["content"], item["provenance_type"],
                            item["source_ref"], item["confidence"], item["privacy_class"],
                            _json_dump(item["tags"]), timestamp, timestamp,
                        ),
                    )
                    existing_memory.add(identity)
                    memory_added += 1

                knowledge_rows = connection.execute(
                    "SELECT title, content, source_type, source_ref, storage_permission FROM knowledge_entries"
                ).fetchall()
                existing_knowledge = {
                    self._knowledge_identity(
                        row["title"], row["content"], row["source_type"], row["source_ref"], row["storage_permission"]
                    )
                    for row in knowledge_rows
                }
                for item in payload["knowledge"]:
                    is_external = item["source_type"] in {"primary_source", "external_search", "search_api", "web_api"}
                    if item["storage_permission"] in {"temporary", "unknown"} or (
                        is_external and item["storage_permission"] != "allowed"
                    ):
                        raise ValueError("Restricted external content cannot be imported.")
                    identity = self._knowledge_identity(
                        item["title"], item["content"], item["source_type"], item["source_ref"],
                        item["storage_permission"],
                    )
                    if identity in existing_knowledge:
                        knowledge_duplicates += 1
                        continue
                    connection.execute(
                        """INSERT INTO knowledge_entries
                           (title, content, source_type, source_ref, status, storage_permission,
                            created_at, updated_at, verified_at)
                           VALUES (?, ?, ?, ?, 'candidate', ?, ?, ?, NULL)""",
                        (
                            item["title"], item["content"], item["source_type"], item["source_ref"],
                            item["storage_permission"], timestamp, timestamp,
                        ),
                    )
                    existing_knowledge.add(identity)
                    knowledge_added += 1

                if profile_changed or memory_added or knowledge_added:
                    connection.execute(
                        """INSERT INTO journal_entries (event_type, summary, source_ref, created_at)
                           VALUES ('portable_import_created', ?, NULL, ?)""",
                        ("Выполнено локальное слияние portable bundle; содержимое не журналируется.", timestamp),
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return {
            "profile_updated": profile_changed,
            "profile_additions": profile_additions,
            "profile_conflicts": profile_conflicts,
            "memory_added": memory_added,
            "memory_duplicates": memory_duplicates,
            "knowledge_added": knowledge_added,
            "knowledge_duplicates": knowledge_duplicates,
        }

    # Curated memory -------------------------------------------------------

    def add_memory(
        self,
        *,
        kind: str,
        content: str,
        provenance_type: str,
        source_ref: str | None,
        status: str,
        confidence: float,
        privacy_class: str,
        tags: list[str],
        verified: bool = False,
    ) -> dict[str, Any]:
        entry_id = str(uuid4())
        timestamp = _now()
        verified_at = timestamp if verified else None
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """INSERT INTO memory_entries
                       (id, kind, content, provenance_type, source_ref, status, confidence,
                        privacy_class, tags_json, created_at, updated_at, verified_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        entry_id,
                        kind,
                        content,
                        provenance_type,
                        source_ref,
                        status,
                        confidence,
                        privacy_class,
                        _json_dump(tags),
                        timestamp,
                        timestamp,
                        verified_at,
                    ),
                )
        return self.get_memory(entry_id)  # type: ignore[return-value]

    def get_memory(self, entry_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM memory_entries WHERE id = ?", (entry_id,)).fetchone()
        return self._memory_row(row) if row else None

    @staticmethod
    def _memory_row(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["tags"] = _json_load(result.pop("tags_json"), [])
        return result

    def list_memory(self, status: str | None, limit: int) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        limit = min(limit, 200)
        with self._connection() as connection:
            if status:
                rows = connection.execute(
                    "SELECT * FROM memory_entries WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM memory_entries ORDER BY updated_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [self._memory_row(row) for row in rows]

    def update_memory(self, entry_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {"kind", "content", "status", "confidence", "privacy_class", "tags", "source_ref"}
        updates = {key: value for key, value in fields.items() if key in allowed}
        current = self.get_memory(entry_id)
        if current is None:
            return None
        if not updates:
            return current
        if {"kind", "content", "source_ref"}.intersection(updates) and "status" not in updates:
            updates["status"] = "candidate"

        timestamp = _now()
        effective_status = updates.get("status", current["status"])
        verified_at = timestamp if effective_status == "confirmed" else None
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in updates.items():
            column = "tags_json" if key == "tags" else key
            assignments.append(f"{column} = ?")
            values.append(_json_dump(value) if key == "tags" else value)
        assignments.extend(["verified_at = ?", "updated_at = ?"])
        values.extend([verified_at, timestamp, entry_id])
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    f"UPDATE memory_entries SET {', '.join(assignments)} WHERE id = ?", values
                )
        return self.get_memory(entry_id) if cursor.rowcount else None

    def delete_memory(self, entry_id: str) -> bool:
        with self._connection() as connection:
            with connection:
                cursor = connection.execute("DELETE FROM memory_entries WHERE id = ?", (entry_id,))
        return cursor.rowcount > 0

    # Knowledge notes and FTS5 --------------------------------------------

    def add_knowledge(
        self,
        *,
        title: str,
        content: str,
        source_type: str,
        source_ref: str | None,
        status: str = "candidate",
        storage_permission: str = "not_applicable",
        verified: bool = False,
    ) -> dict[str, Any]:
        if source_type in {"search_api", "web_api", "external_search", "primary_source"} and storage_permission != "allowed":
            raise ValueError("External-source content cannot be persisted without confirmed storage permission.")
        timestamp = _now()
        verified_at = timestamp if verified else None
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    """INSERT INTO knowledge_entries
                       (title, content, source_type, source_ref, status, storage_permission,
                        created_at, updated_at, verified_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        title,
                        content,
                        source_type,
                        source_ref,
                        status,
                        storage_permission,
                        timestamp,
                        timestamp,
                        verified_at,
                    ),
                )
                entry_id = int(cursor.lastrowid)
        return self.get_knowledge(entry_id)  # type: ignore[return-value]

    def list_allowed_local_file_roots(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT id, path, created_at FROM allowed_local_file_roots ORDER BY created_at, id"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_allowed_local_file_root(self, root_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id, path, created_at FROM allowed_local_file_roots WHERE id = ?",
                (root_id,),
            ).fetchone()
        return dict(row) if row else None

    def add_allowed_local_file_root(self, path: str) -> dict[str, Any]:
        if not isinstance(path, str) or not path or len(path) > 4096:
            raise ValueError("Allowed local-file root is invalid.")
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                existing = connection.execute(
                    "SELECT id, path, created_at FROM allowed_local_file_roots WHERE path = ?",
                    (path,),
                ).fetchone()
                if existing is not None:
                    return dict(existing)
                root_id = uuid4().hex
                connection.execute(
                    "INSERT INTO allowed_local_file_roots (id, path, created_at) VALUES (?, ?, ?)",
                    (root_id, path, timestamp),
                )
                connection.execute(
                    """INSERT INTO journal_entries (event_type, summary, source_ref, created_at)
                       VALUES (?, ?, NULL, ?)""",
                    (
                        "local_file_root_added",
                        "Пользователь добавил выбранную папку в локальный список разрешённых корней.",
                        timestamp,
                    ),
                )
        result = self.get_allowed_local_file_root(root_id)
        if result is None:
            raise RuntimeError("Added local-file root could not be read back.")
        return result

    def delete_allowed_local_file_root(self, root_id: str) -> bool:
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    "DELETE FROM allowed_local_file_roots WHERE id = ?", (root_id,)
                )
                if cursor.rowcount:
                    connection.execute(
                        """INSERT INTO journal_entries (event_type, summary, source_ref, created_at)
                           VALUES (?, ?, NULL, ?)""",
                        (
                            "local_file_root_removed",
                            "Пользователь удалил папку из локального списка разрешённых корней.",
                            timestamp,
                        ),
                    )
        return bool(cursor.rowcount)

    def get_remote_channel_state(self, channel: str) -> dict[str, Any]:
        if channel not in {"telegram", "mailru"}:
            raise ValueError("Remote channel is not supported.")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT state_json FROM remote_channel_state WHERE channel = ?", (channel,)
            ).fetchone()
        state = _json_load(row["state_json"], {}) if row else {}
        return state if isinstance(state, dict) else {}

    def set_remote_channel_state(self, channel: str, state: dict[str, Any]) -> None:
        if channel not in {"telegram", "mailru"} or not isinstance(state, dict):
            raise ValueError("Remote channel state is invalid.")
        allowed_keys = {"offset"} if channel == "telegram" else {"uidvalidity", "last_uid"}
        if not set(state).issubset(allowed_keys) or any(
            isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in state.values()
        ):
            raise ValueError("Remote channel state contains unsupported values.")
        encoded = _json_dump(state)
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """INSERT INTO remote_channel_state (channel, state_json, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT(channel) DO UPDATE SET state_json = excluded.state_json,
                           updated_at = excluded.updated_at""",
                    (channel, encoded, timestamp),
                )

    def get_remote_inbound_event(self, channel: str, external_id: str) -> dict[str, Any] | None:
        if channel not in {"telegram", "mailru"} or not external_id or len(external_id) > 200:
            raise ValueError("Remote event identifier is invalid.")
        with self._connection() as connection:
            row = connection.execute(
                """SELECT channel, external_id, session_id, status, reply_text, created_at, updated_at
                   FROM remote_inbound_events WHERE channel = ? AND external_id = ?""",
                (channel, external_id),
            ).fetchone()
        return dict(row) if row else None

    def begin_remote_inbound_event(self, channel: str, external_id: str, session_id: str) -> dict[str, Any]:
        if (
            channel not in {"telegram", "mailru"}
            or not isinstance(external_id, str)
            or not external_id
            or len(external_id) > 200
            or not isinstance(session_id, str)
            or not session_id
            or len(session_id) > 100
        ):
            raise ValueError("Remote inbound event is invalid.")
        timestamp = _now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """INSERT OR IGNORE INTO remote_inbound_events
                   (channel, external_id, session_id, status, reply_text, created_at, updated_at)
                   VALUES (?, ?, ?, 'processing', NULL, ?, ?)""",
                (channel, external_id, session_id, timestamp, timestamp),
            )
            row = connection.execute(
                """SELECT channel, external_id, session_id, status, reply_text, created_at, updated_at
                   FROM remote_inbound_events WHERE channel = ? AND external_id = ?""",
                (channel, external_id),
            ).fetchone()
            if row is None or row["session_id"] != session_id:
                connection.rollback()
                raise ValueError("Remote inbound event conflicts with an existing session.")
            if row["status"] == "failed":
                connection.execute(
                    """UPDATE remote_inbound_events
                       SET status = 'processing', reply_text = NULL, updated_at = ?
                       WHERE channel = ? AND external_id = ? AND status = 'failed'""",
                    (timestamp, channel, external_id),
                )
                row = connection.execute(
                    """SELECT channel, external_id, session_id, status, reply_text, created_at, updated_at
                       FROM remote_inbound_events WHERE channel = ? AND external_id = ?""",
                    (channel, external_id),
                ).fetchone()
            connection.commit()
        if row is None:
            raise RuntimeError("Remote inbound event could not be registered.")
        return dict(row)

    def save_remote_inbound_reply(
        self,
        channel: str,
        external_id: str,
        user_message: str,
        reply_text: str,
    ) -> None:
        if (
            channel not in {"telegram", "mailru"}
            or not isinstance(external_id, str)
            or not external_id
            or not isinstance(user_message, str)
            or not user_message
            or len(user_message) > 20000
            or not isinstance(reply_text, str)
            or not reply_text
            or len(reply_text) > 20000
        ):
            raise ValueError("Remote reply is invalid.")
        timestamp = _now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                event = connection.execute(
                    """SELECT session_id FROM remote_inbound_events
                       WHERE channel = ? AND external_id = ? AND status = 'processing'""",
                    (channel, external_id),
                ).fetchone()
                if event is None:
                    raise ValueError("Remote inbound event is not waiting for a reply.")
                session_id = str(event["session_id"])
                connection.execute(
                    """INSERT INTO sessions (channel, session_id, created_at, updated_at)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(channel, session_id)
                       DO UPDATE SET updated_at = excluded.updated_at""",
                    (channel, session_id, timestamp, timestamp),
                )
                connection.executemany(
                    """INSERT INTO messages (channel, session_id, role, content, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    [
                        (channel, session_id, "user", user_message, timestamp),
                        (channel, session_id, "assistant", reply_text, timestamp),
                    ],
                )
                connection.execute(
                    """INSERT INTO audit_events (created_at, event, channel, session_id, outcome)
                       VALUES (?, 'chat_completed', ?, ?, 'ok')""",
                    (timestamp, channel, session_id),
                )
                cursor = connection.execute(
                    """UPDATE remote_inbound_events
                       SET status = 'reply_ready', reply_text = ?, updated_at = ?
                       WHERE channel = ? AND external_id = ? AND status = 'processing'""",
                    (reply_text, timestamp, channel, external_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Remote inbound event is not waiting for a reply.")
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def fail_remote_inbound_event(self, channel: str, external_id: str) -> None:
        if channel not in {"telegram", "mailru"}:
            raise ValueError("Remote channel is not supported.")
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """UPDATE remote_inbound_events SET status = 'failed', reply_text = NULL, updated_at = ?
                       WHERE channel = ? AND external_id = ? AND status = 'processing'""",
                    (_now(), channel, external_id),
                )

    def mark_remote_inbound_sent(self, channel: str, external_id: str) -> None:
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    """UPDATE remote_inbound_events
                       SET status = 'sent', reply_text = NULL, updated_at = ?
                       WHERE channel = ? AND external_id = ? AND status = 'reply_ready'""",
                    (_now(), channel, external_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Remote inbound event is not ready to be marked sent.")

    def mark_remote_inbound_command_sent(self, channel: str, external_id: str) -> None:
        """Finish a channel command (for example mail `/goal`): the reply went out, no chat history is kept."""

        if channel not in {"telegram", "mailru"}:
            raise ValueError("Remote channel is not supported.")
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    """UPDATE remote_inbound_events
                       SET status = 'sent', reply_text = NULL, updated_at = ?
                       WHERE channel = ? AND external_id = ? AND status = 'processing'""",
                    (_now(), channel, external_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Remote inbound event is not waiting for a command reply.")

    def close_remote_inbound_event(self, channel: str, external_id: str) -> None:
        if channel not in {"telegram", "mailru"}:
            raise ValueError("Remote channel is not supported.")
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """UPDATE remote_inbound_events
                       SET status = 'closed', reply_text = NULL, updated_at = ?
                       WHERE channel = ? AND external_id = ? AND status = 'reply_ready'""",
                    (_now(), channel, external_id),
                )

    def reserve_mail_outbound(self, request_id: str, contact_hash: str, max_per_day: int) -> int | None:
        if (
            not isinstance(request_id, str)
            or not request_id
            or len(request_id) > 100
            or not isinstance(contact_hash, str)
            or len(contact_hash) != 16
            or any(character not in "0123456789abcdef" for character in contact_hash)
            or isinstance(max_per_day, bool)
            or not isinstance(max_per_day, int)
            or not 1 <= max_per_day <= 20
        ):
            raise ValueError("Mail send reservation is invalid.")
        timestamp = datetime.now(timezone.utc)
        cutoff = (timestamp - timedelta(hours=24)).isoformat(timespec="seconds")
        now_text = timestamp.isoformat(timespec="seconds")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT id, status FROM mail_outbound_events WHERE request_id = ?", (request_id,)
            ).fetchone()
            if existing is not None:
                connection.rollback()
                return None
            sent_count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM mail_outbound_events WHERE created_at >= ?",
                    (cutoff,),
                ).fetchone()[0]
            )
            if sent_count >= max_per_day:
                connection.rollback()
                return None
            cursor = connection.execute(
                """INSERT INTO mail_outbound_events
                   (request_id, contact_hash, status, created_at, updated_at)
                   VALUES (?, ?, 'pending', ?, ?)""",
                (request_id, contact_hash, now_text, now_text),
            )
            connection.commit()
            return int(cursor.lastrowid)

    def complete_mail_outbound(self, event_id: int, *, success: bool) -> None:
        status = "sent" if success else "failed"
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    """UPDATE mail_outbound_events SET status = ?, updated_at = ?
                       WHERE id = ? AND status = 'pending'""",
                    (status, _now(), event_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Mail send event is not pending.")

    def add_local_file_candidates(self, chunks: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
        """Persist one confirmed local-file import atomically as unverified chunks.

        Local-file content remains non-exportable by default because its storage
        permission is recorded as unknown. Candidate notes are never promoted to
        verified knowledge or memory by this method.
        """
        if not isinstance(chunks, list) or not chunks or len(chunks) > 200:
            raise ValueError("Local-file import chunk count is invalid.")
        validated: list[tuple[str, str, str]] = []
        for chunk in chunks:
            if not isinstance(chunk, tuple) or len(chunk) != 3:
                raise ValueError("Local-file import chunk is invalid.")
            title, content, source_ref = chunk
            if (
                not isinstance(title, str)
                or not title
                or len(title) > 200
                or not isinstance(content, str)
                or not content
                or len(content) > 12_000
                or not isinstance(source_ref, str)
                or not source_ref
                or len(source_ref) > 600
                or source_ref.startswith(("/", "\\"))
                or ":" in source_ref
                or any(part in {"", ".", ".."} for part in source_ref.replace("\\", "/").split("/"))
            ):
                raise ValueError("Local-file import chunk is invalid.")
            validated.append((title, content, source_ref))

        timestamp = _now()
        saved: list[dict[str, Any]] = []
        with self._connection() as connection:
            with connection:
                for title, content, source_ref in validated:
                    cursor = connection.execute(
                        """INSERT INTO knowledge_entries
                           (title, content, source_type, source_ref, status, storage_permission,
                            created_at, updated_at, verified_at)
                           VALUES (?, ?, 'local_file', ?, 'candidate', 'unknown', ?, ?, NULL)""",
                        (title, content, source_ref, timestamp, timestamp),
                    )
                    row = connection.execute(
                        "SELECT * FROM knowledge_entries WHERE id = ?", (int(cursor.lastrowid),)
                    ).fetchone()
                    if row is None:
                        raise RuntimeError("Inserted local-file candidate could not be read back.")
                    saved.append(dict(row))
                connection.execute(
                    """INSERT INTO journal_entries (event_type, summary, source_ref, created_at)
                       VALUES (?, ?, NULL, ?)""",
                    (
                        "local_file_candidates_imported",
                        f"Сохранено кандидатных фрагментов из разрешённой локальной папки: {len(validated)}.",
                        timestamp,
                    ),
                )
        return saved

    def get_knowledge(self, entry_id: int) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM knowledge_entries WHERE id = ?", (entry_id,)).fetchone()
        return dict(row) if row else None

    def list_knowledge(self, status: str | None, limit: int) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        limit = min(limit, 200)
        with self._connection() as connection:
            if status:
                rows = connection.execute(
                    "SELECT * FROM knowledge_entries WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM knowledge_entries ORDER BY updated_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(row) for row in rows]

    def update_knowledge(self, entry_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {"title", "content", "source_ref", "status", "storage_permission"}
        updates = {key: value for key, value in fields.items() if key in allowed}
        current = self.get_knowledge(entry_id)
        if current is None:
            return None
        if not updates:
            return current
        if {"title", "content", "source_ref"}.intersection(updates) and "status" not in updates:
            updates["status"] = "candidate"

        effective_source_type = current["source_type"]
        effective_permission = updates.get("storage_permission", current["storage_permission"])
        if effective_source_type in {"search_api", "web_api", "external_search", "primary_source"} and effective_permission != "allowed":
            raise ValueError("External-source content cannot be retained without confirmed storage permission.")

        timestamp = _now()
        effective_status = updates.get("status", current["status"])
        verified_at = timestamp if effective_status == "verified" else None
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in updates.items():
            assignments.append(f"{key} = ?")
            values.append(value)
        assignments.extend(["verified_at = ?", "updated_at = ?"])
        values.extend([verified_at, timestamp, entry_id])
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    f"UPDATE knowledge_entries SET {', '.join(assignments)} WHERE id = ?", values
                )
        return self.get_knowledge(entry_id) if cursor.rowcount else None

    def search_knowledge(
        self,
        query: str,
        limit: int = 20,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        limit = min(limit, 100)
        tokens = _FTS_TOKEN_RE.findall(query)[:12]
        if not tokens:
            return []
        expression = " AND ".join(f'"{token}"' for token in tokens)
        with self._connection() as connection:
            if status:
                rows = connection.execute(
                    """SELECT k.*, bm25(knowledge_fts) AS rank
                       FROM knowledge_fts
                       JOIN knowledge_entries AS k ON k.id = knowledge_fts.rowid
                       WHERE knowledge_fts MATCH ? AND k.status = ?
                       ORDER BY rank ASC, k.updated_at DESC
                       LIMIT ?""",
                    (expression, status, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    """SELECT k.*, bm25(knowledge_fts) AS rank
                       FROM knowledge_fts
                       JOIN knowledge_entries AS k ON k.id = knowledge_fts.rowid
                       WHERE knowledge_fts MATCH ?
                       ORDER BY rank ASC, k.updated_at DESC
                       LIMIT ?""",
                    (expression, limit),
                ).fetchall()
        return [dict(row) for row in rows]

    def delete_knowledge(self, entry_id: int) -> bool:
        with self._connection() as connection:
            with connection:
                cursor = connection.execute("DELETE FROM knowledge_entries WHERE id = ?", (entry_id,))
        return cursor.rowcount > 0

    # Daily journal --------------------------------------------------------

    def add_journal_entry(
        self,
        event_type: str,
        summary: str,
        source_ref: str | None = None,
        work_item_id: str | None = None,
    ) -> dict[str, Any]:
        safe_event, _ = _redact_export_value(event_type[:50])
        safe_summary, _ = _redact_export_value(summary[:2000])
        safe_ref, _ = _portable_source_ref(source_ref)
        safe_item = work_item_id[:64] if work_item_id else None
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    """INSERT INTO journal_entries (event_type, summary, source_ref, created_at, work_item_id)
                       VALUES (?, ?, ?, ?, ?)""",
                    (safe_event, safe_summary, safe_ref, timestamp, safe_item),
                )
                entry_id = int(cursor.lastrowid)
        return self.get_journal_entry(entry_id)  # type: ignore[return-value]

    def get_journal_entry(self, entry_id: int) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM journal_entries WHERE id = ?", (entry_id,)).fetchone()
        return dict(row) if row else None

    def list_journal(self, limit: int = 100) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        limit = min(limit, 200)
        with self._connection() as connection:
            # The main task's title is read from the task table; the journal itself keeps only the id.
            rows = connection.execute(
                """SELECT j.*, w.title AS work_item_title
                   FROM journal_entries j LEFT JOIN work_items w ON w.id = j.work_item_id
                   ORDER BY j.created_at DESC, j.id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    # Checkpointable task queue --------------------------------------------

    def create_task(self, task_type: str, title: str, priority: int = 0) -> dict[str, Any]:
        task_id = str(uuid4())
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """INSERT INTO tasks
                       (id, task_type, title, priority, status, checkpoint_json, created_at, updated_at)
                       VALUES (?, ?, ?, ?, 'queued', '{}', ?, ?)""",
                    (task_id, task_type, title, priority, timestamp, timestamp),
                )
        return self.get_task(task_id)  # type: ignore[return-value]

    @staticmethod
    def _task_row(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["checkpoint"] = _json_load(result.pop("checkpoint_json"), {})
        return result

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._task_row(row) if row else None

    def list_tasks(self, status: str | None, limit: int = 100) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        limit = min(limit, 200)
        with self._connection() as connection:
            if status:
                rows = connection.execute(
                    "SELECT * FROM tasks WHERE status = ? ORDER BY priority DESC, created_at LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM tasks ORDER BY priority DESC, created_at LIMIT ?", (limit,)
                ).fetchall()
        return [self._task_row(row) for row in rows]

    def claim_next_task(self, allowed_types: set[str] | None = None) -> dict[str, Any] | None:
        """Atomically claim one queued task, optionally from an explicit handler allowlist."""
        if allowed_types is not None and not allowed_types:
            return None
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM tasks WHERE status = 'running' LIMIT 1").fetchone():
                connection.commit()
                return None
            if allowed_types is None:
                row = connection.execute(
                    "SELECT id FROM tasks WHERE status = 'queued' ORDER BY priority DESC, created_at, id LIMIT 1"
                ).fetchone()
            else:
                placeholders = ",".join("?" for _ in allowed_types)
                row = connection.execute(
                    f"SELECT id FROM tasks WHERE status = 'queued' AND task_type IN ({placeholders}) "
                    "ORDER BY priority DESC, created_at, id LIMIT 1",
                    tuple(sorted(allowed_types)),
                ).fetchone()
            if row is None:
                connection.commit()
                return None
            task_id = row["id"]
            timestamp = _now()
            connection.execute(
                "UPDATE tasks SET status = 'running', started_at = COALESCE(started_at, ?), updated_at = ?, error_code = NULL WHERE id = ?",
                (timestamp, timestamp, task_id),
            )
            claimed = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            connection.commit()
        return self._task_row(claimed) if claimed else None

    def save_checkpoint(self, task_id: str, checkpoint: dict[str, Any]) -> dict[str, Any] | None:
        encoded = _validate_checkpoint(checkpoint)
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    "UPDATE tasks SET checkpoint_json = ?, updated_at = ? WHERE id = ? AND status IN ('running', 'paused')",
                    (encoded, _now(), task_id),
                )
        return self.get_task(task_id) if cursor.rowcount else None

    def finish_task_step(
        self,
        task_id: str,
        checkpoint: dict[str, Any],
        *,
        complete: bool,
    ) -> dict[str, Any] | None:
        """Atomically save a checkpoint and release a completed/deferred task."""
        encoded = _validate_checkpoint(checkpoint)
        timestamp = _now()
        target = "completed" if complete else "queued"
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = connection.execute(
                    """UPDATE tasks SET checkpoint_json = ?, status = ?, updated_at = ?,
                            error_code = NULL,
                            completed_at = CASE WHEN ? = 'completed' THEN ? ELSE completed_at END
                       WHERE id = ? AND status = 'running'""",
                    (encoded, target, timestamp, target, timestamp, task_id),
                )
                if cursor.rowcount != 1:
                    connection.rollback()
                    return None
                if complete:
                    connection.execute(
                        """INSERT INTO journal_entries (event_type, summary, source_ref, created_at)
                           VALUES ('background_task_completed', ?, NULL, ?)""",
                        ("Завершена локальная фоновая задача.", timestamp),
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return self.get_task(task_id)

    def fail_task_step(self, task_id: str) -> dict[str, Any] | None:
        """Mark a failed registered step with a fixed, non-sensitive code and journal note."""
        timestamp = _now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = connection.execute(
                    """UPDATE tasks SET status = 'failed', error_code = 'background_step_failed',
                            updated_at = ?, completed_at = ?
                       WHERE id = ? AND status = 'running'""",
                    (timestamp, timestamp, task_id),
                )
                if cursor.rowcount != 1:
                    connection.rollback()
                    return None
                connection.execute(
                    """INSERT INTO journal_entries (event_type, summary, source_ref, created_at)
                       VALUES ('background_task_failed', ?, NULL, ?)""",
                    ("Локальная фоновая задача остановлена с безопасной ошибкой.", timestamp),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return self.get_task(task_id)

    def set_task_status(
        self,
        task_id: str,
        action: str,
        *,
        error_code: str | None = None,
    ) -> dict[str, Any] | None:
        transitions = {
            "pause": ("queued", "running", "paused"),
            "resume": ("paused", "queued"),
            "defer": ("running", "queued"),
            "complete": ("running", "completed"),
            "fail": ("running", "failed"),
            "cancel": ("queued", "paused", "cancelled"),
        }
        if action not in transitions:
            raise ValueError("Unsupported task transition.")
        if action == "fail":
            error_code = error_code or "task_failed"
            if not re.fullmatch(r"[a-z0-9_]{1,64}", error_code):
                raise ValueError("Task error code must be a short, non-sensitive identifier.")
        elif error_code is not None:
            raise ValueError("An error code is only valid for a failed task.")
        allowed_from = transitions[action][:-1]
        target = transitions[action][-1]
        placeholders = ",".join("?" for _ in allowed_from)
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    f"""UPDATE tasks SET status = ?, updated_at = ?,
                            error_code = CASE
                                WHEN ? = 'queued' THEN NULL
                                WHEN ? = 'failed' THEN ?
                                ELSE error_code
                            END,
                            completed_at = CASE WHEN ? IN ('completed', 'failed', 'cancelled') THEN ? ELSE completed_at END
                        WHERE id = ? AND status IN ({placeholders})""",
                    (target, timestamp, target, target, error_code, target, timestamp, task_id, *allowed_from),
                )
        return self.get_task(task_id) if cursor.rowcount else None

    def create_gap_proposal(
        self,
        goal: str,
        template_id: str | None,
        missing: list[str],
        *,
        limit: int,
        local_date: str,
    ) -> dict[str, Any] | None:
        """Record a proposal for a missing block. Returns None once the day's limit is used up."""

        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise ValueError("Proposal limit must be 1-50.")
        goal = self._bounded_text(goal, self._WORK_GOAL_MAX, "Goal")
        items = [str(entry)[:200] for entry in missing][:10]
        proposal_id = str(uuid4())
        timestamp = _now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                count = connection.execute(
                    "SELECT COUNT(*) FROM gap_proposals WHERE day = ?", (local_date,)
                ).fetchone()[0]
                if count >= limit:
                    connection.rollback()
                    return None
                connection.execute(
                    """INSERT INTO gap_proposals (id, created_at, day, goal, template_id, missing_json, status)
                       VALUES (?, ?, ?, ?, ?, ?, 'open')""",
                    (proposal_id, timestamp, local_date, goal, template_id,
                     json.dumps(items, ensure_ascii=False)),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return {"id": proposal_id, "day": local_date, "goal": goal, "template_id": template_id, "missing": items}

    # Unified work registry (global / aic / user) ----------------------------
    # Rows here are planning and approval state only. Creating a step never
    # executes it; `authorize_step` is the single policy gate.

    _WORK_TITLE_MAX = 120
    _WORK_GOAL_MAX = 1000
    _WORK_SUMMARY_MAX = 300
    _WORK_BUDGET_MAX = 200
    _WORK_MONEY_MAX = 1_000_000  # owner-set money limit for a task, in whole currency units
    _WORK_ORIGINS = ("global", "aic", "user")
    _WORK_MAX_ACTIVE_SELF = 3  # capacity limit for AIC- and user-originated active items
    _WORK_STANDING_MAX_LEVEL = 2  # AIC/user items up to this level run inside approved core scope

    @staticmethod
    def _bounded_text(value: str, limit: int, field: str) -> str:
        text = (value or "").strip()
        if not text or len(text) > limit:
            raise ValueError(f"{field} must be 1-{limit} characters.")
        return text

    def root_work_item_id(self, item_id: str | None) -> str | None:
        """Id of the main task above a (sub)task; the item itself when it has no parent."""
        if not item_id:
            return None
        with self._connection() as connection:
            row = connection.execute(
                """WITH RECURSIVE up(id, parent_id, depth) AS (
                       SELECT id, parent_id, 0 FROM work_items WHERE id = ?
                       UNION ALL
                       SELECT w.id, w.parent_id, up.depth + 1 FROM work_items w JOIN up ON w.id = up.parent_id
                       WHERE up.depth < 20
                   )
                   SELECT id FROM up WHERE parent_id IS NULL ORDER BY depth DESC LIMIT 1""",
                (item_id,),
            ).fetchone()
        return row["id"] if row else item_id

    def create_work_item(
        self,
        title: str,
        goal: str,
        *,
        origin: str,
        requested_level: int,
        step_budget: int,
        parent_id: str | None = None,
        priority: int = 0,
        money_budget: int = 0,
        owner_approval_required: bool = False,
        reply_channel: str | None = None,
        reply_session: str | None = None,
        execution: str = "steps",
    ) -> dict[str, Any]:
        if execution not in ("steps", "loop"):
            raise ValueError("Unknown execution mode.")
        if origin not in self._WORK_ORIGINS:
            raise ValueError("Unknown work origin.")
        if reply_channel not in (None, "chat", "telegram", "mailru"):
            raise ValueError("Unknown reply channel.")
        if reply_session is not None and (not isinstance(reply_session, str) or not 1 <= len(reply_session) <= 128):
            raise ValueError("Reply session is invalid.")
        if requested_level not in (1, 2, 3):
            raise ValueError("Requested level must be 1, 2 or 3.")
        if not isinstance(step_budget, int) or not 1 <= step_budget <= self._WORK_BUDGET_MAX:
            raise ValueError(f"Step budget must be 1-{self._WORK_BUDGET_MAX}.")
        if not isinstance(priority, int) or not 0 <= priority <= 9:
            raise ValueError("Priority must be 0-9.")
        if not isinstance(money_budget, int) or not 0 <= money_budget <= self._WORK_MONEY_MAX:
            raise ValueError(f"Money budget must be 0-{self._WORK_MONEY_MAX}.")
        title = self._bounded_text(title, self._WORK_TITLE_MAX, "Title")
        goal = self._bounded_text(goal, self._WORK_GOAL_MAX, "Goal")
        # AIC and user items within the core scope are decided by AIC itself;
        # global family goals and anything above the core level need the owner.
        standing = (
            not owner_approval_required
            and origin in ("aic", "user")
            and requested_level <= self._WORK_STANDING_MAX_LEVEL
        )
        status = "active" if standing else "draft"
        approved_level = requested_level if standing else 0
        item_id = str(uuid4())
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                if standing and origin == "aic":
                    active = connection.execute(
                        "SELECT COUNT(*) FROM work_items WHERE origin IN ('aic','user') AND status = 'active'"
                    ).fetchone()[0]
                    if active >= self._WORK_MAX_ACTIVE_SELF:
                        raise ValueError("Active self-originated work capacity is full.")
                if parent_id is not None and connection.execute(
                    "SELECT 1 FROM work_items WHERE id = ?", (parent_id,)
                ).fetchone() is None:
                    raise ValueError("Parent work item does not exist.")
                connection.execute(
                    """INSERT INTO work_items
                       (id, origin, parent_id, title, goal, requested_level, approved_level, status,
                        priority, step_budget, steps_used, money_budget, created_at, updated_at, reply_channel,
                        reply_session, execution)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)""",
                    (item_id, origin, parent_id, title, goal, requested_level, approved_level, status,
                     priority, step_budget, money_budget, timestamp, timestamp, reply_channel, reply_session, execution),
                )
        return self.get_work_item(item_id)  # type: ignore[return-value]

    def add_work_step(
        self, work_item_id: str, title: str, action_kind: str, params_json: str | None = None
    ) -> dict[str, Any] | None:
        from .task_policy import is_known_action

        if not is_known_action(action_kind):
            raise ValueError("Unknown action kind.")
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                item = connection.execute(
                    "SELECT status FROM work_items WHERE id = ?", (work_item_id,)
                ).fetchone()
                if item is None:
                    return None
                if item["status"] not in ("draft", "active"):
                    raise ValueError("Steps can only be added to a draft or active work item.")
                position = connection.execute(
                    "SELECT COALESCE(MAX(position), 0) + 1 FROM work_steps WHERE work_item_id = ?",
                    (work_item_id,),
                ).fetchone()[0]
                connection.execute(
                    """INSERT INTO work_steps
                       (id, work_item_id, position, title, action_kind, status, params_json, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                    (str(uuid4()), work_item_id, position,
                     self._bounded_text(title, self._WORK_TITLE_MAX, "Step title"),
                     action_kind, params_json, timestamp, timestamp),
                )
        return self.get_work_item(work_item_id)

    def request_work_item_scope(self, work_item_id: str) -> dict[str, Any] | None:
        """Ask the owner to approve the whole scope of a draft item."""

        timestamp = _now()
        with self._connection() as connection:
            with connection:
                item = connection.execute("SELECT * FROM work_items WHERE id = ?", (work_item_id,)).fetchone()
                if item is None:
                    return None
                if item["status"] != "draft":
                    raise ValueError("Only a draft work item can request scope approval.")
                count = connection.execute(
                    "SELECT COUNT(*) FROM work_steps WHERE work_item_id = ?", (work_item_id,)
                ).fetchone()[0]
                # A loop item plans its steps while it runs, so it may be approved without any step.
                if count == 0 and item["execution"] != "loop":
                    raise ValueError("A work item needs at least one step before approval.")
                connection.execute(
                    "UPDATE work_items SET status = 'awaiting_approval', updated_at = ? WHERE id = ?",
                    (timestamp, work_item_id),
                )
                summary = f"Одобрить задачу «{item['title']}» до уровня {item['requested_level']}"
                connection.execute(
                    """INSERT INTO owner_approvals
                       (id, work_item_id, step_id, kind, requested_level, summary, status, created_at)
                       VALUES (?, ?, NULL, 'task_scope', ?, ?, 'pending', ?)""",
                    (str(uuid4()), work_item_id, item["requested_level"],
                     summary[: self._WORK_SUMMARY_MAX], timestamp),
                )
        return self.get_work_item(work_item_id)

    def decide_owner_approval(self, approval_id: str, approve: bool) -> dict[str, Any] | None:
        timestamp = _now()
        new_status = "approved" if approve else "rejected"
        with self._connection() as connection:
            with connection:
                approval = connection.execute(
                    "SELECT * FROM owner_approvals WHERE id = ? AND status = 'pending'", (approval_id,)
                ).fetchone()
                if approval is None:
                    return None
                connection.execute(
                    "UPDATE owner_approvals SET status = ?, decided_at = ? WHERE id = ?",
                    (new_status, timestamp, approval_id),
                )
                if approval["kind"] == "task_scope":
                    if approve:
                        connection.execute(
                            """UPDATE work_items SET status = 'active', approved_level = requested_level,
                                   updated_at = ? WHERE id = ? AND status = 'awaiting_approval'""",
                            (timestamp, approval["work_item_id"]),
                        )
                    else:
                        # Rejected plans are cancelled, not kept as drafts (owner decision 2026-12-29).
                        connection.execute(
                            """UPDATE work_items SET status = 'cancelled', approved_level = 0,
                                   error_code = 'rejected_by_owner', completed_at = ?, updated_at = ?
                               WHERE id = ? AND status = 'awaiting_approval'""",
                            (timestamp, timestamp, approval["work_item_id"]),
                        )
                        connection.execute(
                            """UPDATE work_steps SET status = 'cancelled', updated_at = ?
                               WHERE work_item_id = ? AND status NOT IN ('done', 'cancelled')""",
                            (timestamp, approval["work_item_id"]),
                        )
        return {"id": approval_id, "status": new_status}

    def bind_session_project(self, channel: str, session_id: str, work_item_id: str) -> None:
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """INSERT INTO session_projects (channel, session_id, work_item_id, created_at)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(channel, session_id) DO UPDATE SET work_item_id = excluded.work_item_id""",
                    (channel, session_id, work_item_id, _now()),
                )

    def session_project_id(self, channel: str, session_id: str) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT work_item_id FROM session_projects WHERE channel = ? AND session_id = ?",
                (channel, session_id),
            ).fetchone()
        return row["work_item_id"] if row else None

    def set_work_item_status(self, work_item_id: str, action: str) -> dict[str, Any] | None:
        transitions = {
            "pause": (("active",), "paused"),
            "resume": (("paused",), "active"),
            "complete": (("active",), "completed"),
            "cancel": (("draft", "awaiting_approval", "active", "paused"), "cancelled"),
        }
        if action not in transitions:
            raise ValueError("Unsupported work item transition.")
        allowed_from, target = transitions[action]
        placeholders = ",".join("?" for _ in allowed_from)
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                if action == "resume":
                    # A task paused after exhausted source retries gets a fresh series of retries.
                    connection.execute(
                        """UPDATE work_steps SET attempts = 0, updated_at = ?
                           WHERE work_item_id = ? AND status = 'authorized' AND attempts > 0
                             AND EXISTS (SELECT 1 FROM work_items WHERE id = ? AND error_code = 'source_unavailable')""",
                        (timestamp, work_item_id, work_item_id),
                    )
                cursor = connection.execute(
                    f"""UPDATE work_items SET status = ?, updated_at = ?,
                            completed_at = CASE WHEN ? IN ('completed', 'cancelled') THEN ? ELSE completed_at END,
                            error_code = CASE WHEN ? = 'active' THEN NULL ELSE error_code END
                        WHERE id = ? AND status IN ({placeholders})""",
                    (target, timestamp, target, timestamp, target, work_item_id, *allowed_from),
                )
                if cursor.rowcount and target == "cancelled":
                    connection.execute(
                        """UPDATE owner_approvals SET status = 'rejected', decided_at = ?
                           WHERE work_item_id = ? AND status = 'pending'""",
                        (timestamp, work_item_id),
                    )
                    connection.execute(
                        """UPDATE work_steps SET status = 'cancelled', updated_at = ?
                           WHERE work_item_id = ? AND status NOT IN ('done', 'cancelled')""",
                        (timestamp, work_item_id),
                    )
        return self.get_work_item(work_item_id) if cursor.rowcount else None

    def retry_failed_step(self, work_item_id: str) -> bool:
        """Put the first failed step of an active task back in the queue. Steps before it are already done."""

        timestamp = _now()
        with self._connection() as connection:
            with connection:
                row = connection.execute(
                    """SELECT s.id FROM work_steps s JOIN work_items i ON i.id = s.work_item_id
                       WHERE s.work_item_id = ? AND s.status = 'failed' AND i.status = 'active'
                       ORDER BY s.position LIMIT 1""",
                    (work_item_id,),
                ).fetchone()
                if row is None:
                    return False
                connection.execute(
                    "UPDATE work_steps SET status = 'pending', attempts = 0, retry_after = NULL, updated_at = ? WHERE id = ?",
                    (timestamp, row["id"]),
                )
                return True

    def delete_work_item(self, work_item_id: str) -> list[str] | None:
        """Permanently delete a task with its subtasks, steps, results and approvals.

        Returns the artifact file names to remove from disk, or None when the task is missing.
        Raises ValueError while the task or any of its subtasks is running.
        """
        tree = """WITH RECURSIVE tree(id) AS (
                       SELECT id FROM work_items WHERE id = ?
                       UNION ALL
                       SELECT w.id FROM work_items w JOIN tree t ON w.parent_id = t.id)"""
        with self._connection() as connection:
            with connection:
                exists = connection.execute("SELECT 1 FROM work_items WHERE id = ?", (work_item_id,)).fetchone()
                if exists is None:
                    return None
                running = connection.execute(
                    f"{tree} SELECT 1 FROM work_items WHERE status = 'active' AND id IN (SELECT id FROM tree) LIMIT 1",
                    (work_item_id,),
                ).fetchone()
                if running is not None:
                    raise ValueError("Сначала остановите задачу: нажмите «Пауза» или «Остановить всё».")
                files = [
                    row[0]
                    for row in connection.execute(
                        f"""{tree} SELECT a.file_name FROM work_artifacts a
                            JOIN work_steps s ON s.id = a.step_id
                            WHERE s.work_item_id IN (SELECT id FROM tree)""",
                        (work_item_id,),
                    ).fetchall()
                ]
                connection.execute("DELETE FROM work_items WHERE id = ?", (work_item_id,))
        return files

    def authorize_step(
        self, work_item_id: str, step_id: str, self_send_enabled: bool = False
    ) -> dict[str, Any] | None:
        """Single policy gate for one planned step. Executes nothing.

        The read and the write run under one write lock, so two ticks can never
        authorize (and count) the same step twice.
        """

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                result = self._authorize_step_locked(
                    connection, work_item_id, step_id, self_send_enabled
                )
                connection.commit()
                return result
            except Exception:
                connection.rollback()
                raise

    def _authorize_step_locked(
        self,
        connection: sqlite3.Connection,
        work_item_id: str,
        step_id: str,
        self_send_enabled: bool = False,
    ) -> dict[str, Any] | None:
        from .task_policy import Decision, decide

        timestamp = _now()
        item = connection.execute("SELECT * FROM work_items WHERE id = ?", (work_item_id,)).fetchone()
        step = connection.execute(
            "SELECT * FROM work_steps WHERE id = ? AND work_item_id = ?", (step_id, work_item_id)
        ).fetchone()
        if item is None or step is None:
            return None
        if item["status"] != "active":
            return {"decision": Decision.DENY.value, "reason": "item_not_active"}
        if step["status"] not in ("pending", "awaiting_approval"):
            return {"decision": Decision.DENY.value, "reason": "step_not_pending"}
        if item["steps_used"] >= item["step_budget"]:
            connection.execute(
                """UPDATE work_items SET status = 'paused', error_code = 'budget_exhausted',
                       updated_at = ? WHERE id = ?""",
                (timestamp, work_item_id),
            )
            return {"decision": Decision.DENY.value, "reason": "budget_exhausted"}

        approved = connection.execute(
            """SELECT id FROM owner_approvals
               WHERE step_id = ? AND kind = 'action' AND status = 'approved' LIMIT 1""",
            (step_id,),
        ).fetchone()
        owner_self_send = bool(self_send_enabled) and _is_owner_self_send(step)
        step_role = None
        if step["action_kind"] == "connector.call":
            try:
                stored = json.loads(step["params_json"] or "{}")
                step_role = stored.get("role") if isinstance(stored, dict) else None
            except (TypeError, ValueError):
                step_role = None
        decision = decide(
            step["action_kind"],
            item["approved_level"],
            approved is not None,
            owner_self_send=owner_self_send,
            role=step_role,
            allowlisted_send=_is_allowlisted_send(step),
            read_external=_has_external_read_before(connection, work_item_id, step["position"]),
        )
        reason = "outside_policy"
        # Spending needs an owner-set money budget for the task; the default is 0.
        if decision is Decision.ALLOW and step["action_kind"] == "spend.any" and item["money_budget"] <= 0:
            decision = Decision.DENY
            reason = "money_budget_required"

        if decision is Decision.ALLOW:
            if approved is not None:
                connection.execute(
                    "UPDATE owner_approvals SET status = 'consumed' WHERE id = ?", (approved["id"],)
                )
            connection.execute(
                "UPDATE work_items SET steps_used = steps_used + 1, updated_at = ? WHERE id = ?",
                (timestamp, work_item_id),
            )
            connection.execute(
                """UPDATE work_steps SET status = 'authorized', updated_at = ?
                   WHERE id = ? AND status IN ('pending', 'awaiting_approval')""",
                (timestamp, step_id),
            )
            return {"decision": decision.value}

        if decision is Decision.DENY:
            connection.execute(
                "UPDATE work_steps SET status = 'blocked', updated_at = ? WHERE id = ?",
                (timestamp, step_id),
            )
            return {"decision": decision.value, "reason": reason}

        if decision is Decision.OWNER_APPROVAL and item["approved_level"] <= 0:
            return {"decision": decision.value, "reason": "task_scope_required"}

        kind = "action" if decision is Decision.OWNER_APPROVAL else "self_change_proposal"
        existing = connection.execute(
            """SELECT id FROM owner_approvals
               WHERE step_id = ? AND kind = ? AND status = 'pending' LIMIT 1""",
            (step_id, kind),
        ).fetchone()
        approval_id = existing["id"] if existing else str(uuid4())
        if existing is None:
            connection.execute(
                """INSERT INTO owner_approvals
                   (id, work_item_id, step_id, kind, requested_level, summary, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (approval_id, work_item_id, step_id, kind, item["approved_level"],
                 step["title"][: self._WORK_SUMMARY_MAX], timestamp),
            )
        if kind == "action":
            connection.execute(
                "UPDATE work_steps SET status = 'awaiting_approval', updated_at = ? WHERE id = ?",
                (timestamp, step_id),
            )
        else:
            # Self-change proposals wait for the owner; they are never picked up again by the cycle.
            connection.execute(
                "UPDATE work_steps SET status = 'held', updated_at = ? WHERE id = ?",
                (timestamp, step_id),
            )
        return {"decision": decision.value, "approval_id": approval_id}

    # Work cycle state ------------------------------------------------------

    _WORK_CYCLE_KEY = "work_cycle_enabled"

    def work_cycle_enabled(self) -> bool:
        """On by default (owner decision 2026-12-31). An explicit stop (`/stop`, kill switch) stores "0" and sticks."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT value FROM schema_meta WHERE key = ?", (self._WORK_CYCLE_KEY,)
            ).fetchone()
        return True if row is None else row["value"] == "1"

    def set_work_cycle_enabled(self, enabled: bool) -> bool:
        with self._connection() as connection:
            with connection:
                connection.execute(
                    "INSERT INTO schema_meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (self._WORK_CYCLE_KEY, "1" if enabled else "0"),
                )
        return enabled

    def kill_switch(self) -> dict[str, int]:
        """Disable the work cycle and pause every active work item."""

        timestamp = _now()
        self.set_work_cycle_enabled(False)
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    """UPDATE work_items SET status = 'paused', error_code = 'kill_switch', updated_at = ?
                       WHERE status = 'active'""",
                    (timestamp,),
                )
                connection.execute(
                    """UPDATE owner_approvals SET status = 'rejected', decided_at = ?
                       WHERE status = 'pending' AND kind = 'task_scope'""",
                    (timestamp,),
                )
        return {"paused_items": cursor.rowcount}

    def next_pending_step(
        self,
        allowed_kinds: frozenset[str] | set[str],
        skip_step_ids: set[str],
        local_date: str | None = None,
        work_item_id: str | None = None,
        after_failed: bool = False,
    ) -> dict[str, Any] | None:
        """Next step the cycle may act on: pending, already authorized, or approved by the owner.

        With `work_item_id` only that task's steps are considered (used by the in-task loop).
        """

        kinds = sorted(allowed_kinds)
        if not kinds:
            return None
        kind_marks = ",".join("?" for _ in kinds)
        skip = sorted(skip_step_ids)
        skip_marks = ",".join("?" for _ in skip) or "''"
        item_clause = ""
        item_args: tuple[str, ...] = ()
        # The in-task loop (after_failed) lets the model try another step after a failed one; each loop step
        # is a separate proposal, not a continuation of the failed step's output.
        earlier_ok = "'done', 'failed'" if after_failed else "'done'"
        if work_item_id is not None:
            item_clause = "AND s.work_item_id = ?"
            item_args = (work_item_id,)
        # A scheduled item runs its steps only during its daily run (started on its day).
        schedule_clause = ""
        schedule_args: tuple[str, ...] = ()
        if local_date is not None:
            schedule_clause = "AND (i.schedule_time IS NULL OR i.last_run_date = ?)"
            schedule_args = (local_date,)
        with self._connection() as connection:
            row = connection.execute(
                f"""SELECT s.id AS step_id, s.work_item_id, s.position, s.title AS step_title,
                           s.action_kind, s.status AS step_status, s.params_json,
                           i.title AS item_title, i.goal, i.origin, i.priority
                    FROM work_steps s JOIN work_items i ON i.id = s.work_item_id
                    WHERE i.status = 'active'
                      AND (s.status IN ('pending', 'authorized')
                           OR (s.status = 'awaiting_approval' AND EXISTS (
                               SELECT 1 FROM owner_approvals a
                               WHERE a.step_id = s.id AND a.kind = 'action' AND a.status = 'approved')))
                      AND (s.action_kind IN ({kind_marks}) OR s.action_kind LIKE 'self.%')
                      AND s.id NOT IN ({skip_marks})
                      AND (s.retry_after IS NULL OR s.retry_after <= ?)
                      -- Steps of a task run in order: a step waits until every earlier step is done.
                      -- Without this a second tick could write a file before its draft exists (2026-12-29).
                      AND NOT EXISTS (
                          SELECT 1 FROM work_steps p
                          WHERE p.work_item_id = s.work_item_id AND p.position < s.position AND p.status NOT IN ({earlier_ok})
                      )
                      {schedule_clause}
                      {item_clause}
                    ORDER BY i.priority DESC, i.created_at, s.position LIMIT 1""",
                (*kinds, *skip, _now(), *schedule_args, *item_args),
            ).fetchone()
        return dict(row) if row else None

    def claim_step(self, step_id: str) -> bool:
        """Move an authorized step to running. Only one caller can win this."""

        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    "UPDATE work_steps SET status = 'running', updated_at = ? WHERE id = ? AND status = 'authorized'",
                    (_now(), step_id),
                )
        return cursor.rowcount == 1

    def release_step(self, step_id: str) -> None:
        """Give a running step back to authorized (deferred for interactive work). It keeps its one step budget."""

        with self._connection() as connection:
            with connection:
                connection.execute(
                    "UPDATE work_steps SET status = 'authorized', updated_at = ? WHERE id = ? AND status = 'running'",
                    (_now(), step_id),
                )

    def complete_step(self, step_id: str, summary: str) -> None:
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                connection.execute(
                    "UPDATE work_steps SET status = 'done', updated_at = ? WHERE id = ? AND status = 'running'",
                    (timestamp, step_id),
                )
                connection.execute(
                    """INSERT OR IGNORE INTO step_results (step_id, status, summary, artifact_id, created_at)
                       VALUES (?, 'ok', ?, NULL, ?)""",
                    (step_id, summary[:500], timestamp),
                )

    def hold_step_for_retry(self, step_id: str, retry_delays_seconds: tuple[int, ...]) -> dict[str, Any]:
        """After a failed source read: schedule the next attempt, or pause the task for the owner.

        Each retry waits its own delay. When every retry is used up, the step is held (not failed)
        and the task is paused with `source_unavailable`; resuming it gives the step a fresh series.
        """

        timestamp = _now()
        now = datetime.now(timezone.utc)
        with self._connection() as connection:
            with connection:
                row = connection.execute(
                    "SELECT attempts, work_item_id FROM work_steps WHERE id = ? AND status = 'running'",
                    (step_id,),
                ).fetchone()
                if row is None:
                    return {"action": "none"}
                attempts = int(row["attempts"])
                work_item_id = row["work_item_id"]
                if attempts < len(retry_delays_seconds):
                    retry_after = (now + timedelta(seconds=retry_delays_seconds[attempts])).isoformat(timespec="seconds")
                    connection.execute(
                        "UPDATE work_steps SET status = 'authorized', attempts = ?, retry_after = ?, updated_at = ? WHERE id = ?",
                        (attempts + 1, retry_after, timestamp, step_id),
                    )
                    return {
                        "action": "retry",
                        "work_item_id": work_item_id,
                        "attempt": attempts + 1,
                        "of": len(retry_delays_seconds),
                        "delay_seconds": retry_delays_seconds[attempts],
                    }
                connection.execute(
                    "UPDATE work_steps SET status = 'authorized', retry_after = NULL, updated_at = ? WHERE id = ?",
                    (timestamp, step_id),
                )
                paused = connection.execute(
                    """UPDATE work_items SET status = 'paused', error_code = 'source_unavailable', updated_at = ?
                       WHERE id = ? AND status = 'active'""",
                    (timestamp, work_item_id),
                ).rowcount
                return {"action": "paused" if paused else "held", "work_item_id": work_item_id}

    def step_failure_code(self, step_id: str) -> str | None:
        """The fixed failure code of a failed step (never provider text), or None."""

        with self._connection() as connection:
            row = connection.execute(
                "SELECT summary FROM step_results WHERE step_id = ? AND status = 'failed'",
                (step_id,),
            ).fetchone()
        return row["summary"] if row else None

    def fail_step(self, step_id: str, summary: str) -> None:
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                connection.execute(
                    "UPDATE work_steps SET status = 'failed', updated_at = ? WHERE id = ? AND status IN ('running', 'authorized')",
                    (timestamp, step_id),
                )
                connection.execute(
                    """INSERT OR IGNORE INTO step_results (step_id, status, summary, artifact_id, created_at)
                       VALUES (?, 'failed', ?, NULL, ?)""",
                    (step_id, summary[:500], timestamp),
                )

    def complete_item_if_done(self, work_item_id: str) -> bool:
        """A one-off step task with every step done becomes completed. Scheduled tasks keep running daily.

        Loop-mode tasks are closed only by the model's goal check (the loop), never by their steps alone.
        """

        timestamp = _now()
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    """UPDATE work_items SET status = 'completed', completed_at = ?, updated_at = ?
                       WHERE id = ? AND status = 'active' AND schedule_time IS NULL
                         AND execution = 'steps'
                         AND EXISTS (SELECT 1 FROM work_steps WHERE work_item_id = ?)
                         AND NOT EXISTS (SELECT 1 FROM work_steps WHERE work_item_id = ? AND status <> 'done')""",
                    (timestamp, timestamp, work_item_id, work_item_id, work_item_id),
                )
        return cursor.rowcount == 1

    def complete_item_goal_met(self, work_item_id: str) -> bool:
        """The model confirmed the goal: a one-off task closes even if an earlier failed step was replaced.

        Failed steps stay in the record. Steps that still wait (approval, held, running) keep the task open.
        """

        timestamp = _now()
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    """UPDATE work_items SET status = 'completed', completed_at = ?, updated_at = ?
                       WHERE id = ? AND status = 'active' AND schedule_time IS NULL
                         AND EXISTS (SELECT 1 FROM work_steps WHERE work_item_id = ? AND status = 'done')
                         AND NOT EXISTS (
                             SELECT 1 FROM work_steps WHERE work_item_id = ? AND status NOT IN ('done', 'failed')
                         )""",
                    (timestamp, timestamp, work_item_id, work_item_id, work_item_id),
                )
        return cursor.rowcount == 1

    def open_step_count(self, work_item_id: str) -> int:
        """Steps that are not finished yet (waiting, held, authorized or running)."""
        with self._connection() as connection:
            return int(connection.execute(
                "SELECT COUNT(*) FROM work_steps WHERE work_item_id = ? AND status NOT IN ('done', 'failed', 'cancelled')",
                (work_item_id,),
            ).fetchone()[0])

    def list_loop_items_to_run(self, work_item_id: str | None = None) -> list[dict[str, Any]]:
        """Active loop-mode tasks (owner-approved), oldest first. Optionally one item only."""

        clause = "AND id = ?" if work_item_id else ""
        args: tuple[Any, ...] = (work_item_id,) if work_item_id else ()
        with self._connection() as connection:
            rows = connection.execute(
                f"""SELECT id, title, goal, reply_channel, reply_session FROM work_items
                    WHERE status = 'active' AND execution = 'loop' {clause}
                    ORDER BY created_at""",
                args,
            ).fetchall()
        return [dict(row) for row in rows]

    def prior_step_results(self, work_item_id: str, position: int, limit: int = 5) -> list[dict[str, Any]]:
        """Results of finished earlier steps of the same task, oldest first."""

        with self._connection() as connection:
            rows = connection.execute(
                """SELECT title, result_text FROM work_steps
                   WHERE work_item_id = ? AND position < ? AND status = 'done' AND result_text IS NOT NULL
                   ORDER BY position DESC LIMIT ?""",
                (work_item_id, position, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def recover_interrupted_work(self) -> int:
        """At server start: steps left running by a stopped process are failed, never re-run.

        Their task is paused so the owner decides what happens next.
        Returns the number of recovered steps.
        """

        timestamp = _now()
        with self._connection() as connection:
            with connection:
                rows = connection.execute(
                    "SELECT id, work_item_id FROM work_steps WHERE status = 'running'"
                ).fetchall()
                for row in rows:
                    connection.execute(
                        "UPDATE work_steps SET status = 'failed', updated_at = ? WHERE id = ?",
                        (timestamp, row["id"]),
                    )
                    connection.execute(
                        """INSERT OR IGNORE INTO step_results (step_id, status, summary, artifact_id, created_at)
                           VALUES (?, 'failed', 'interrupted_by_restart', NULL, ?)""",
                        (row["id"], timestamp),
                    )
                for item_id in {row["work_item_id"] for row in rows}:
                    connection.execute(
                        """UPDATE work_items SET status = 'paused', error_code = 'interrupted_by_restart',
                               updated_at = ? WHERE id = ? AND status = 'active'""",
                        (timestamp, item_id),
                    )
        return len(rows)

    def record_step_result(self, step_id: str, result_text: str) -> None:
        timestamp = _now()
        with self._connection() as connection:
            with connection:
                connection.execute(
                    "UPDATE work_steps SET result_text = ?, executed_at = ?, updated_at = ? WHERE id = ?",
                    (result_text[:4000], timestamp, timestamp, step_id),
                )

    # Daily schedule and task memory --------------------------------------

    def set_work_schedule(
        self,
        work_item_id: str,
        schedule_time: str | None,
        weekdays: list[int] | None = None,
        dates: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Set or clear a start time with an optional day rule. The caller checks the policy level first."""

        if schedule_time is not None and not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", schedule_time):
            raise ValueError("Schedule time must be HH:MM.")
        if schedule_time is None and (weekdays is not None or dates is not None):
            raise ValueError("A day rule needs a start time.")
        weekday_text, date_text = normalize_schedule_days(weekdays, dates)
        with self._connection() as connection:
            with connection:
                cursor = connection.execute(
                    """UPDATE work_items SET schedule_time = ?, schedule_weekdays = ?, schedule_dates = ?,
                           updated_at = ? WHERE id = ?""",
                    (schedule_time, weekday_text, date_text, _now(), work_item_id),
                )
                if cursor.rowcount == 0:
                    return None
        return self.get_work_item(work_item_id)

    def due_daily_items(self, local_hhmm: str, local_date: str) -> list[dict[str, Any]]:
        """Items whose daily run is due today. Owner pauses are never restarted."""

        with self._connection() as connection:
            rows = connection.execute(
                """SELECT id, schedule_weekdays, schedule_dates FROM work_items
                   WHERE schedule_time IS NOT NULL AND schedule_time <= ?
                     AND (last_run_date IS NULL OR last_run_date <> ?)
                     AND (status = 'active' OR (status = 'paused' AND error_code = 'budget_exhausted'))
                   ORDER BY schedule_time, created_at""",
                (local_hhmm, local_date),
            ).fetchall()
        return [
            {"id": row["id"]}
            for row in rows
            if schedule_matches(row["schedule_weekdays"], row["schedule_dates"], local_date)
        ]

    def start_daily_run(self, work_item_id: str, local_date: str) -> None:
        """Start one daily run: reset the step budget and make every step pending again."""

        timestamp = _now()
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """UPDATE work_items SET status = 'active', error_code = NULL, steps_used = 0,
                           last_run_date = ?, updated_at = ? WHERE id = ?""",
                    (local_date, timestamp, work_item_id),
                )
                connection.execute(
                    """UPDATE work_steps SET status = 'pending', updated_at = ?
                       WHERE work_item_id = ? AND status IN ('pending', 'authorized', 'blocked', 'done', 'failed', 'held')""",
                    (timestamp, work_item_id),
                )
        self.add_journal_entry("work_daily_run", f"Ежедневный запуск: {local_date}")

    def upsert_task_memory(self, work_item_id: str, key: str, value_json: str, artifact_id: str | None) -> None:
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """INSERT INTO task_memory (work_item_id, key, value_json, artifact_id, updated_at)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(work_item_id, key) DO UPDATE SET
                           value_json = excluded.value_json, artifact_id = excluded.artifact_id,
                           updated_at = excluded.updated_at""",
                    (work_item_id, key, value_json, artifact_id, _now()),
                )

    def get_task_memory(self, work_item_id: str) -> dict[str, dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT key, value_json, artifact_id, updated_at FROM task_memory WHERE work_item_id = ?",
                (work_item_id,),
            ).fetchall()
        return {
            row["key"]: {"value": json.loads(row["value_json"]), "artifact_id": row["artifact_id"], "updated_at": row["updated_at"]}
            for row in rows
        }

    def latest_artifact(self, work_item_id: str, connector_id: str, action: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """SELECT a.id, a.file_name FROM work_artifacts a JOIN work_steps s ON s.id = a.step_id
                   WHERE s.work_item_id = ? AND a.connector_id = ? AND a.action = ? AND a.deleted_at IS NULL
                   ORDER BY a.created_at DESC LIMIT 1""",
                (work_item_id, connector_id, action),
            ).fetchone()
        return dict(row) if row else None

    def get_step_result(self, step_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM step_results WHERE step_id = ?", (step_id,)).fetchone()
        return dict(row) if row else None

    def record_step_outcome(
        self, step_id: str, *, status: str, summary: str, artifact_id: str | None
    ) -> None:
        """Store one outcome per step. A second write for the same step is ignored."""

        if status not in ("ok", "failed"):
            raise ValueError("Unknown step outcome status.")
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """INSERT OR IGNORE INTO step_results (step_id, status, summary, artifact_id, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (step_id, status, summary[:500], artifact_id, _now()),
                )

    def add_work_artifact(
        self,
        *,
        artifact_id: str,
        step_id: str,
        connector_id: str,
        action: str,
        content_sha256: str,
        byte_size: int,
        file_name: str,
        created_at: str,
        expires_at: str,
    ) -> None:
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """INSERT INTO work_artifacts
                       (id, step_id, connector_id, action, content_sha256, byte_size, file_name,
                        created_at, expires_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (artifact_id, step_id, connector_id, action, content_sha256, byte_size, file_name,
                     created_at, expires_at),
                )

    def list_expired_work_artifacts(self, now: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT id, file_name FROM work_artifacts
                   WHERE deleted_at IS NULL AND expires_at <= ? ORDER BY expires_at LIMIT 500""",
                (now,),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_work_artifact_deleted(self, artifact_id: str, now: str) -> None:
        with self._connection() as connection:
            with connection:
                connection.execute(
                    "UPDATE work_artifacts SET deleted_at = ? WHERE id = ?", (now, artifact_id)
                )

    def block_step(self, step_id: str) -> None:
        with self._connection() as connection:
            with connection:
                connection.execute(
                    "UPDATE work_steps SET status = 'blocked', updated_at = ? WHERE id = ?",
                    (_now(), step_id),
                )

    @staticmethod
    def _step_view(row: sqlite3.Row) -> dict[str, Any]:
        from .task_policy import EXECUTABLE_KINDS, SELF_CHANGE_KINDS

        view = dict(row)
        if view["action_kind"] in EXECUTABLE_KINDS:
            view["handler"] = "internal"
        elif view["action_kind"] in SELF_CHANGE_KINDS:
            view["handler"] = "proposal_only"
        else:
            view["handler"] = "none"
        return view

    def get_work_item(self, work_item_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            item = connection.execute("SELECT * FROM work_items WHERE id = ?", (work_item_id,)).fetchone()
            if item is None:
                return None
            steps = connection.execute(
                "SELECT * FROM work_steps WHERE work_item_id = ? ORDER BY position", (work_item_id,)
            ).fetchall()
            approvals = connection.execute(
                """SELECT id, step_id, kind, requested_level, summary, status, created_at
                   FROM owner_approvals WHERE work_item_id = ? AND status = 'pending'
                   ORDER BY created_at""",
                (work_item_id,),
            ).fetchall()
        result = dict(item)
        result["schedule_label"] = schedule_label(result)
        result["steps"] = [self._step_view(row) for row in steps]
        result["pending_approvals"] = [dict(row) for row in approvals]
        return result

    def list_work_items(
        self, *, origin: str | None = None, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        clauses, params = [], []
        if origin:
            clauses.append("origin = ?")
            params.append(origin)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connection() as connection:
            rows = connection.execute(
                f"SELECT * FROM work_items {where} ORDER BY priority DESC, created_at DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [{**dict(row), "schedule_label": schedule_label(dict(row))} for row in rows]


    # Metadata-only audit ---------------------------------------------------

    def record_event(
        self,
        event: str,
        channel: Channel | str,
        session_id: str,
        outcome: str,
    ) -> None:
        """Write metadata only; message bodies, tool arguments and credentials are not audit fields."""
        with self._connection() as connection:
            with connection:
                connection.execute(
                    """INSERT INTO audit_events (created_at, event, channel, session_id, outcome)
                       VALUES (?, ?, ?, ?, ?)""",
                    (_now(), event, _channel_value(channel), str(session_id), outcome),
                )

    def count_outcome_events_since(self, event: str, channel: Channel | str, outcome: str, since: str) -> int:
        """Count metadata-only audit events since an ISO timestamp (used for daily limits)."""
        with self._connection() as connection:
            row = connection.execute(
                """SELECT COUNT(*) FROM audit_events
                   WHERE event = ? AND channel = ? AND outcome = ? AND created_at >= ?""",
                (event, _channel_value(channel), outcome, since),
            ).fetchone()
        return int(row[0]) if row else 0

    def audit_events(self, channel: Channel | str, session_id: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT created_at, event, channel, session_id, outcome FROM audit_events
                   WHERE channel = ? AND session_id = ? ORDER BY id""",
                (_channel_value(channel), str(session_id)),
            ).fetchall()
        return [dict(row) for row in rows]

    def reserve_daily_event(
        self,
        event: str,
        channel: Channel | str,
        session_id: str,
        *,
        window_start_utc: str,
        limit: int,
    ) -> tuple[bool, int]:
        """Atomically reserve a metadata-only daily action without storing its arguments."""
        if not event or len(event) > 50 or not isinstance(limit, int) or limit < 1:
            raise ValueError("A bounded event name and positive limit are required.")
        channel_value = _channel_value(channel)
        if channel_value not in {item.value for item in Channel}:
            raise ValueError("Unknown audit channel.")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                count = int(
                    connection.execute(
                        """SELECT COUNT(*) FROM audit_events
                           WHERE event = ? AND channel = ? AND created_at >= ?""",
                        (event, channel_value, window_start_utc),
                    ).fetchone()[0]
                )
                if count >= limit:
                    connection.rollback()
                    return False, count
                connection.execute(
                    """INSERT INTO audit_events (created_at, event, channel, session_id, outcome)
                       VALUES (?, ?, ?, ?, ?)""",
                    (_now(), event, channel_value, str(session_id), "reserved"),
                )
                connection.commit()
                return True, count + 1
            except Exception:
                connection.rollback()
                raise

    def count_events_since(self, event: str, channel: Channel | str, window_start_utc: str) -> int:
        """Count metadata-only events since a system-clock-derived UTC boundary."""
        with self._connection() as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS count FROM audit_events
                   WHERE event = ? AND channel = ? AND created_at >= ?""",
                (event, _channel_value(channel), window_start_utc),
            ).fetchone()
        return int(row["count"])

    def status_summary(self) -> dict[str, Any]:
        """Return coarse counts only; never return task titles, messages or memory text."""
        with self._connection() as connection:
            task_rows = connection.execute("SELECT status, COUNT(*) AS count FROM tasks GROUP BY status").fetchall()
            memory_rows = connection.execute("SELECT status, COUNT(*) AS count FROM memory_entries GROUP BY status").fetchall()
            knowledge_rows = connection.execute("SELECT status, COUNT(*) AS count FROM knowledge_entries GROUP BY status").fetchall()
            schema_row = connection.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
            sessions_count = int(connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
            messages_count = int(connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
            journal_count = int(connection.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0])
        task_counts = {status: 0 for status in ("queued", "running", "paused", "completed", "failed", "cancelled")}
        memory_counts = {status: 0 for status in ("candidate", "confirmed", "stale", "revoked")}
        knowledge_counts = {status: 0 for status in ("candidate", "verified", "stale", "revoked")}
        for row in task_rows:
            task_counts[row["status"]] = int(row["count"])
        for row in memory_rows:
            memory_counts[row["status"]] = int(row["count"])
        for row in knowledge_rows:
            knowledge_counts[row["status"]] = int(row["count"])
        return {
            "schema_version": int(schema_row["value"]) if schema_row else 0,
            "sessions": sessions_count,
            "messages": messages_count,
            "journal_entries": journal_count,
            "tasks": task_counts,
            "memory": memory_counts,
            "knowledge": knowledge_counts,
        }

    def rebuild_knowledge_index(self) -> int:
        """Rebuild local FTS5 postings without reading content outside SQLite."""
        with self._connection() as connection:
            with connection:
                connection.execute("INSERT INTO knowledge_fts(knowledge_fts) VALUES ('rebuild')")
            row = connection.execute("SELECT COUNT(*) AS count FROM knowledge_entries").fetchone()
        return int(row["count"])

    # Backups and rollback --------------------------------------------------

    def _backup_path(self, backup_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{32}", backup_id):
            raise ValueError("Invalid backup identifier.")
        return self.path.with_name(f"{self.path.name}.aic-backup-{backup_id}.bak")

    def _create_backup_locked(self) -> str:
        backup_id = uuid4().hex
        backup_path = self._backup_path(backup_id)
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        source = self._connect()
        destination = sqlite3.connect(backup_path, timeout=10)
        try:
            source.backup(destination)
            check = destination.execute("PRAGMA quick_check").fetchone()
            destination.commit()
            if check is None or check[0] != "ok":
                raise RuntimeError("SQLite backup integrity check failed.")
        except Exception as exc:
            try:
                backup_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise RuntimeError("Could not create a verified pre-operation backup.") from exc
        finally:
            destination.close()
            source.close()
        try:
            os.chmod(backup_path, 0o600)
        except OSError:
            pass
        return backup_id

    def create_backup(self) -> str:
        """Create a private SQLite online-backup snapshot and return its opaque id."""
        with self._db_lock:
            return self._create_backup_locked()

    def _verify_backup(self, backup_path: Path) -> None:
        if not backup_path.is_file():
            raise FileNotFoundError("Backup snapshot was not found.")
        connection = sqlite3.connect(backup_path, timeout=10)
        try:
            check = connection.execute("PRAGMA quick_check").fetchone()
            if check is None or check[0] != "ok":
                raise ValueError("Backup snapshot failed its integrity check.")
            meta = connection.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            if meta is None or not 1 <= int(meta[0]) <= _SCHEMA_VERSION:
                raise ValueError("Backup snapshot schema is not supported by this build.")
        except (sqlite3.DatabaseError, TypeError, ValueError) as exc:
            raise ValueError("Backup snapshot is invalid or unsupported.") from exc
        finally:
            connection.close()

    def _restore_backup_locked(self, backup_path: Path) -> None:
        self._verify_backup(backup_path)
        source = sqlite3.connect(backup_path, timeout=10)
        destination = self._connect()
        try:
            source.backup(destination)
            destination.commit()
            check = destination.execute("PRAGMA quick_check").fetchone()
            if check is None or check[0] != "ok":
                raise RuntimeError("Restored database failed its integrity check.")
        finally:
            destination.close()
            source.close()

    def rollback_to_backup(self, backup_id: str) -> str:
        """Restore a prior snapshot, preserving a second snapshot for undoing the rollback."""
        with self._db_lock:
            backup_path = self._backup_path(backup_id)
            self._verify_backup(backup_path)
            recovery_id = self._create_backup_locked()
            recovery_path = self._backup_path(recovery_id)
            try:
                self._restore_backup_locked(backup_path)
                # Older snapshots are accepted only when they can be migrated
                # safely to the current schema after restoration.
                self.initialize()
            except Exception as exc:
                try:
                    self._restore_backup_locked(recovery_path)
                    self.initialize()
                except Exception as recovery_error:
                    raise RuntimeError("Rollback failed and automatic recovery also failed.") from recovery_error
                raise RuntimeError("Rollback failed; the pre-rollback database was restored.") from exc
            return recovery_id

    # Owner-controlled retention ------------------------------------------

    @staticmethod
    def _retention_cutoffs(plan: dict[str, int | None]) -> dict[str, str | None]:
        now = datetime.now(timezone.utc)
        cutoffs: dict[str, str | None] = {}
        for field in ("chat_days", "journal_days", "audit_days", "terminal_task_days"):
            days = plan.get(field)
            if days is None:
                cutoffs[field] = None
                continue
            if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 3650:
                raise ValueError("Retention windows must be whole days between 1 and 3650.")
            cutoffs[field] = (now - timedelta(days=days)).isoformat(timespec="seconds")
        if not any(cutoffs.values()):
            raise ValueError("Choose at least one retention category.")
        return cutoffs

    @classmethod
    def _retention_remote_events_to_clear(
        cls,
        connection: sqlite3.Connection,
        chat_cutoff: str | None,
    ) -> list[sqlite3.Row]:
        if not chat_cutoff or not cls._table_exists(connection, "remote_inbound_events"):
            return []
        return connection.execute(
            """SELECT channel, external_id, status, reply_text FROM remote_inbound_events AS e
               WHERE status IN ('processing', 'reply_ready')
                 AND (updated_at < ? OR (
                      status = 'reply_ready' AND reply_text IS NOT NULL AND EXISTS (
                          SELECT 1 FROM messages AS m
                          WHERE m.channel = e.channel AND m.session_id = e.session_id
                            AND m.role = 'assistant' AND m.content = e.reply_text AND m.created_at < ?
                      )
                 ))""",
            (chat_cutoff, chat_cutoff),
        ).fetchall()

    @classmethod
    def _retention_counts(cls, connection: sqlite3.Connection, cutoffs: dict[str, str | None]) -> dict[str, int]:
        counts = {
            "chat_messages": 0,
            "empty_sessions": 0,
            "remote_pending_events": 0,
            "remote_reply_texts": 0,
            "journal_entries": 0,
            "audit_events": 0,
            "terminal_tasks": 0,
        }
        chat_cutoff = cutoffs["chat_days"]
        if chat_cutoff:
            counts["chat_messages"] = int(
                connection.execute("SELECT COUNT(*) FROM messages WHERE created_at < ?", (chat_cutoff,)).fetchone()[0]
            )
            counts["empty_sessions"] = int(
                connection.execute(
                    """SELECT COUNT(*) FROM sessions AS s
                       WHERE s.updated_at < ? AND NOT EXISTS (
                           SELECT 1 FROM messages AS m
                           WHERE m.channel = s.channel AND m.session_id = s.session_id
                             AND m.created_at >= ?
                       )""",
                    (chat_cutoff, chat_cutoff),
                ).fetchone()[0]
            )
            remote_events = cls._retention_remote_events_to_clear(connection, chat_cutoff)
            counts["remote_pending_events"] = len(remote_events)
            counts["remote_reply_texts"] = sum(1 for row in remote_events if row["reply_text"] is not None)
        journal_cutoff = cutoffs["journal_days"]
        if journal_cutoff:
            counts["journal_entries"] = int(
                connection.execute(
                    "SELECT COUNT(*) FROM journal_entries WHERE created_at < ?", (journal_cutoff,)
                ).fetchone()[0]
            )
        audit_cutoff = cutoffs["audit_days"]
        if audit_cutoff:
            counts["audit_events"] = int(
                connection.execute(
                    "SELECT COUNT(*) FROM audit_events WHERE created_at < ?", (audit_cutoff,)
                ).fetchone()[0]
            )
        task_cutoff = cutoffs["terminal_task_days"]
        if task_cutoff:
            counts["terminal_tasks"] = int(
                connection.execute(
                    """SELECT COUNT(*) FROM tasks
                       WHERE status IN ('completed', 'failed', 'cancelled')
                         AND COALESCE(completed_at, updated_at) < ?""",
                    (task_cutoff,),
                ).fetchone()[0]
            )
        return counts

    def preview_retention(self, plan: dict[str, int | None]) -> dict[str, int]:
        cutoffs = self._retention_cutoffs(plan)
        with self._connection() as connection:
            return self._retention_counts(connection, cutoffs)

    def apply_retention(self, plan: dict[str, int | None]) -> dict[str, Any]:
        """Apply only a previously previewed owner plan, with a snapshot before deletion."""
        cutoffs = self._retention_cutoffs(plan)
        with self._db_lock:
            with self._connection() as connection:
                preview_counts = self._retention_counts(connection, cutoffs)
            has_deletions = any(preview_counts.values())
            backup_id = self._create_backup_locked() if has_deletions else None
            deleted = {key: 0 for key in preview_counts}
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    chat_cutoff = cutoffs["chat_days"]
                    if chat_cutoff:
                        pending_remote_events = self._retention_remote_events_to_clear(connection, chat_cutoff)
                        cursor = connection.execute("DELETE FROM messages WHERE created_at < ?", (chat_cutoff,))
                        deleted["chat_messages"] = cursor.rowcount
                        cursor = connection.execute(
                            """DELETE FROM sessions AS s
                               WHERE s.updated_at < ? AND NOT EXISTS (
                                   SELECT 1 FROM messages AS m
                                   WHERE m.channel = s.channel AND m.session_id = s.session_id
                               )""",
                            (chat_cutoff,),
                        )
                        deleted["empty_sessions"] = cursor.rowcount
                        deleted["remote_pending_events"] = 0
                        deleted["remote_reply_texts"] = 0
                        timestamp = _now()
                        for row in pending_remote_events:
                            cursor = connection.execute(
                                """UPDATE remote_inbound_events
                                   SET status = 'closed', reply_text = NULL, updated_at = ?
                                   WHERE channel = ? AND external_id = ?
                                     AND status IN ('processing', 'reply_ready')""",
                                (timestamp, str(row["channel"]), str(row["external_id"])),
                            )
                            if cursor.rowcount:
                                deleted["remote_pending_events"] += cursor.rowcount
                                if row["reply_text"] is not None:
                                    deleted["remote_reply_texts"] += cursor.rowcount
                    journal_cutoff = cutoffs["journal_days"]
                    if journal_cutoff:
                        cursor = connection.execute(
                            "DELETE FROM journal_entries WHERE created_at < ?", (journal_cutoff,)
                        )
                        deleted["journal_entries"] = cursor.rowcount
                    audit_cutoff = cutoffs["audit_days"]
                    if audit_cutoff:
                        cursor = connection.execute(
                            "DELETE FROM audit_events WHERE created_at < ?", (audit_cutoff,)
                        )
                        deleted["audit_events"] = cursor.rowcount
                    task_cutoff = cutoffs["terminal_task_days"]
                    if task_cutoff:
                        cursor = connection.execute(
                            """DELETE FROM tasks
                               WHERE status IN ('completed', 'failed', 'cancelled')
                                 AND COALESCE(completed_at, updated_at) < ?""",
                            (task_cutoff,),
                        )
                        deleted["terminal_tasks"] = cursor.rowcount
                    if any(deleted.values()):
                        connection.execute(
                            """INSERT INTO journal_entries (event_type, summary, source_ref, created_at)
                               VALUES ('retention_applied', ?, NULL, ?)""",
                            ("Выполнена подтверждённая очистка локальных данных по сроку хранения.", _now()),
                        )
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
            return {"deleted": deleted, "backup_id": backup_id}
