from __future__ import annotations

from dataclasses import dataclass, field
import ipaddress
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from .email_utils import normalize_mailbox_address
from .trusted_apps import parse_trusted_apps


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _positive_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.getenv(name)
    try:
        value = default if raw is None else int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _boolean(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true"}:
        return True
    if normalized in {"0", "false"}:
        return False
    raise ValueError(f"{name} must be true or false")


def _explicitly_disabled(name: str) -> bool:
    """True only when the flag line exists and states off (false/0 or an emptied value)."""
    raw = os.getenv(name)
    return raw is not None and raw.strip().lower() in {"", "0", "false"}


def _database_path() -> Path:
    raw = Path(os.getenv("ASSISTANT_DB_PATH", str(PROJECT_ROOT / "data" / "assistant.sqlite3"))).expanduser()
    if not raw.is_absolute():
        raw = PROJECT_ROOT / raw
    return raw.resolve()


def _comma_separated(name: str) -> tuple[str, ...]:
    raw = os.getenv(name, "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _mailbox_addresses(name: str) -> frozenset[str]:
    values = _comma_separated(name)
    normalized: set[str] = set()
    for value in values:
        try:
            normalized.add(normalize_mailbox_address(value))
        except ValueError as exc:
            raise ValueError(f"{name} contains an invalid email address") from exc
    return frozenset(normalized)


def _telegram_user_ids(name: str) -> frozenset[int]:
    values = _comma_separated(name)
    if any(re.fullmatch(r"[0-9]+", value) is None for value in values):
        raise ValueError(f"{name} must contain comma-separated integer user IDs")
    try:
        identifiers = frozenset(int(value) for value in values)
    except ValueError as exc:
        raise ValueError(f"{name} must contain comma-separated integer user IDs") from exc
    if any(value <= 0 or value >= 2**63 for value in identifiers):
        raise ValueError(f"{name} must contain positive signed 64-bit user IDs")
    return identifiers


def _safesearch_level() -> int:
    raw = os.getenv("AIC_SEARXNG_SAFESEARCH", "0").strip()
    if raw not in {"0", "1", "2"}:
        raise ValueError("AIC_SEARXNG_SAFESEARCH must be 0, 1 or 2")
    return int(raw)


def _loopback_http_url(name: str, default: str) -> str:
    value = os.getenv(name, default).strip()
    if not value or len(value) > 300:
        raise ValueError(f"{name} must be a bounded local HTTP URL")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
        address = ipaddress.ip_address(hostname or "")
    except ValueError as exc:
        raise ValueError(f"{name} must contain a literal loopback IP address and valid port") from exc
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
        raise ValueError(f"{name} must be plain HTTP on a literal loopback IP, without credentials or path")
    host = f"[{address.compressed}]" if address.version == 6 else address.compressed
    return f"http://{host}:{port or 80}"


@dataclass(frozen=True)
class Settings:
    ollama_base_url: str
    model: str
    num_ctx: int
    num_predict: int
    keep_alive: str
    request_timeout_seconds: int
    max_input_chars: int
    history_messages: int
    history_char_budget: int
    memory_context_char_budget: int
    database_path: Path
    local_files_root: Path = PROJECT_ROOT / "data" / "aic-files"
    host: str = "127.0.0.1"
    port: int = 8000
    telegram_bot_token: str | None = field(default=None, repr=False)
    telegram_allowed_user_ids: frozenset[int] = field(default_factory=frozenset, repr=False)
    telegram_owner_user_ids: frozenset[int] = field(default_factory=frozenset, repr=False)
    mailru_commands_enabled: bool = False
    mailru_authserv_id: str = "mx.mail.ru"
    mailru_address: str | None = field(default=None, repr=False)
    mailru_app_password: str | None = field(default=None, repr=False)
    mailru_allowed_senders: frozenset[str] = field(default_factory=frozenset, repr=False)
    mailru_allowed_recipients: frozenset[str] = field(default_factory=frozenset, repr=False)
    mailru_owner_addresses: frozenset[str] = field(default_factory=frozenset, repr=False)
    yandex_mail_enabled: bool = False
    yandex_mail_address: str | None = field(default=None, repr=False)
    yandex_mail_app_password: str | None = field(default=None, repr=False)
    yandex_mail_imap_host: str = "imap.ya.ru"
    yandex_disk_enabled: bool = False
    yandex_disk_login: str | None = field(default=None, repr=False)
    yandex_disk_app_password: str | None = field(default=None, repr=False)
    mailru_max_automated_emails_per_day: int = 10
    remote_max_messages_per_minute: int = 6
    telegram_voice_replies_enabled: bool = False
    telegram_startup_notice_enabled: bool = False
    telegram_self_send_enabled: bool = True
    tts_engine: str = "sapi"
    piper_binary: str = "piper"
    piper_voice: str | None = None
    telegram_web_search_enabled: bool = False
    search_provider_id: str = "disabled"
    assistant_name: str = "Айк"
    image_daily_limit: int = 5
    image_per_command: int = 3
    gap_proposal_daily_limit: int = 5
    searxng_base_url: str = "http://127.0.0.1:8888"
    searxng_safesearch: int = 0  # SearXNG safesearch: 0 off, 1 moderate, 2 strict
    chat_agent_enabled: bool = True  # AIC_CHAT_AGENT_ENABLED: each local chat turn may run the in-task loop
    trusted_apps: dict = field(default_factory=dict)  # AIC_TRUSTED_APPS: id -> absolute program path (roadmap 18)
    search_max_results: int = 10
    research_max_pages: int = 5
    search_max_requests_per_day: int = 25
    search_timeout_seconds: int = 8
    work_cycle_interval_seconds: int = 60

    @classmethod
    def from_env(cls) -> "Settings":
        base_url = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
        try:
            parsed = urlsplit(base_url)
            loopback_address = ipaddress.ip_address(parsed.hostname or "")
            _ = parsed.port  # Force validation of malformed/out-of-range ports.
        except ValueError as exc:
            raise ValueError("OLLAMA_BASE_URL must use a literal loopback IP address and a valid port") from exc
        if (
            parsed.scheme != "http"
            or not loopback_address.is_loopback
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("OLLAMA_BASE_URL must be a plain HTTP loopback URL, such as http://127.0.0.1:11434")

        model = os.getenv("OLLAMA_MODEL", "qwen3.5:9b").strip()
        if not model:
            raise ValueError("OLLAMA_MODEL must not be empty")

        keep_alive = os.getenv("OLLAMA_KEEP_ALIVE", "5m").strip()
        if not keep_alive:
            raise ValueError("OLLAMA_KEEP_ALIVE must not be empty")

        telegram_bot_token = os.getenv("AIC_TELEGRAM_BOT_TOKEN", "").strip() or None
        telegram_allowed_user_ids = _telegram_user_ids("AIC_TELEGRAM_ALLOWED_USER_IDS")
        if telegram_bot_token and re.fullmatch(r"[0-9]{6,15}:[A-Za-z0-9_-]{20,}", telegram_bot_token) is None:
            raise ValueError("AIC_TELEGRAM_BOT_TOKEN has an invalid format")
        telegram_owner_user_ids = _telegram_user_ids("AIC_TELEGRAM_OWNER_USER_IDS")
        if telegram_owner_user_ids and not telegram_owner_user_ids <= telegram_allowed_user_ids:
            raise ValueError("AIC_TELEGRAM_OWNER_USER_IDS must be a subset of AIC_TELEGRAM_ALLOWED_USER_IDS")
        if len(telegram_allowed_user_ids) > 1 and not telegram_owner_user_ids:
            raise ValueError("AIC_TELEGRAM_OWNER_USER_IDS is required when more than one user is allowed")
        if not telegram_owner_user_ids:
            telegram_owner_user_ids = telegram_allowed_user_ids  # one allowed user is the owner
        if bool(telegram_bot_token) != bool(telegram_allowed_user_ids):
            raise ValueError("AIC_TELEGRAM_BOT_TOKEN and AIC_TELEGRAM_ALLOWED_USER_IDS must be configured together")
        telegram_voice_replies_enabled = _boolean("AIC_TELEGRAM_VOICE_REPLIES_ENABLED", False)
        if telegram_voice_replies_enabled and not telegram_bot_token:
            raise ValueError("AIC_TELEGRAM_VOICE_REPLIES_ENABLED requires a configured Telegram bot and user allowlist")
        telegram_self_send_enabled = _boolean("AIC_TELEGRAM_SELF_SEND_ENABLED", True)
        telegram_startup_notice_enabled = _boolean("AIC_TELEGRAM_STARTUP_NOTICE", False)
        if telegram_startup_notice_enabled and not telegram_bot_token:
            raise ValueError("AIC_TELEGRAM_STARTUP_NOTICE requires a configured Telegram bot and user allowlist")
        tts_engine = os.getenv("AIC_TTS_ENGINE", "sapi").strip().lower() or "sapi"
        if tts_engine not in {"sapi", "piper"}:
            raise ValueError("AIC_TTS_ENGINE must be \"sapi\" or \"piper\"")
        piper_binary = os.getenv("AIC_PIPER_BIN", "").strip() or "piper"
        piper_voice = os.getenv("AIC_PIPER_VOICE", "").strip() or None
        if tts_engine == "piper" and not piper_voice:
            raise ValueError("AIC_TTS_ENGINE=piper requires AIC_PIPER_VOICE with a local Piper voice model path")
        telegram_web_search_enabled = _boolean("AIC_TELEGRAM_WEB_SEARCH_ENABLED", False)

        mail_addresses = _mailbox_addresses("AIC_MAILRU_ADDRESS")
        if len(mail_addresses) > 1:
            raise ValueError("AIC_MAILRU_ADDRESS must contain exactly one mailbox address")
        mailru_address = next(iter(mail_addresses), None)
        mailru_app_password = os.getenv("AIC_MAILRU_APP_PASSWORD", "").strip() or None
        if mailru_app_password and (
            len(mailru_app_password) > 256 or any(ord(character) < 33 for character in mailru_app_password)
        ):
            raise ValueError("AIC_MAILRU_APP_PASSWORD contains unsupported characters")
        mailru_allowed_senders = _mailbox_addresses("AIC_MAILRU_ALLOWED_SENDERS")
        mailru_owner_addresses = _mailbox_addresses("AIC_MAILRU_OWNER_ADDRESSES")
        if not mailru_owner_addresses <= mailru_allowed_senders:
            raise ValueError("AIC_MAILRU_OWNER_ADDRESSES must be a subset of AIC_MAILRU_ALLOWED_SENDERS")
        mailru_allowed_recipients = _mailbox_addresses("AIC_MAILRU_ALLOWED_RECIPIENTS")
        mail_fields_present = any((mailru_address, mailru_app_password, mailru_allowed_senders, mailru_allowed_recipients))
        if mail_fields_present and not all(
            (mailru_address, mailru_app_password, mailru_allowed_senders, mailru_allowed_recipients)
        ):
            raise ValueError(
                "AIC_MAILRU_ADDRESS, AIC_MAILRU_APP_PASSWORD, AIC_MAILRU_ALLOWED_SENDERS and "
                "AIC_MAILRU_ALLOWED_RECIPIENTS must all be configured together"
            )
        if mailru_address and (mailru_address in mailru_allowed_senders or mailru_address in mailru_allowed_recipients):
            raise ValueError("The AIC mailbox address must not be included in its own contact allowlists")

        yandex_mail_enabled = _boolean("AIC_YANDEX_MAIL_ENABLED", False)
        yandex_mail_addresses = _mailbox_addresses("AIC_YANDEX_MAIL_ADDRESS")
        if len(yandex_mail_addresses) > 1:
            raise ValueError("AIC_YANDEX_MAIL_ADDRESS must contain exactly one mailbox address")
        yandex_mail_address = next(iter(yandex_mail_addresses), None)
        yandex_mail_app_password = os.getenv("AIC_YANDEX_MAIL_APP_PASSWORD", "").strip() or None
        if yandex_mail_app_password and (
            len(yandex_mail_app_password) > 256
            or any(ord(character) < 33 or ord(character) == 127 for character in yandex_mail_app_password)
        ):
            raise ValueError("AIC_YANDEX_MAIL_APP_PASSWORD contains unsupported characters")
        yandex_mail_imap_host = os.getenv("AIC_YANDEX_MAIL_IMAP_HOST", "imap.ya.ru").strip().casefold()
        if yandex_mail_imap_host not in {"imap.ya.ru", "imap.yandex.ru"}:
            raise ValueError("AIC_YANDEX_MAIL_IMAP_HOST must be imap.ya.ru or imap.yandex.ru")
        yandex_mail_fields_present = any((yandex_mail_enabled, yandex_mail_address, yandex_mail_app_password))
        if (
            yandex_mail_fields_present
            and not all((yandex_mail_enabled, yandex_mail_address, yandex_mail_app_password))
            and not _explicitly_disabled("AIC_YANDEX_MAIL_ENABLED")
        ):
            raise ValueError(
                "AIC_YANDEX_MAIL_ENABLED=true, AIC_YANDEX_MAIL_ADDRESS and "
                "AIC_YANDEX_MAIL_APP_PASSWORD must be configured together"
            )

        yandex_disk_enabled = _boolean("AIC_YANDEX_DISK_ENABLED", False)
        yandex_disk_login = os.getenv("AIC_YANDEX_DISK_LOGIN", "").strip() or None
        yandex_disk_app_password = os.getenv("AIC_YANDEX_DISK_APP_PASSWORD", "").strip() or None
        if yandex_disk_login and (
            len(yandex_disk_login) > 256
            or any(ord(character) < 33 or ord(character) == 127 for character in yandex_disk_login)
            or any(character in yandex_disk_login for character in "/\\?#")
        ):
            raise ValueError("AIC_YANDEX_DISK_LOGIN contains unsupported characters")
        if yandex_disk_app_password and (
            len(yandex_disk_app_password) > 256
            or any(ord(character) < 33 or ord(character) == 127 for character in yandex_disk_app_password)
        ):
            raise ValueError("AIC_YANDEX_DISK_APP_PASSWORD contains unsupported characters")
        yandex_disk_fields_present = any((yandex_disk_enabled, yandex_disk_login, yandex_disk_app_password))
        if (
            yandex_disk_fields_present
            and not all((yandex_disk_enabled, yandex_disk_login, yandex_disk_app_password))
            and not _explicitly_disabled("AIC_YANDEX_DISK_ENABLED")
        ):
            raise ValueError(
                "AIC_YANDEX_DISK_ENABLED=true, AIC_YANDEX_DISK_LOGIN and "
                "AIC_YANDEX_DISK_APP_PASSWORD must be configured together"
            )

        search_provider_id = os.getenv("AIC_SEARCH_PROVIDER", "disabled").strip().lower() or "disabled"
        assistant_name = os.getenv("AIC_ASSISTANT_NAME", "Айк").strip() or "Айк"
        if re.fullmatch(r"[^\W_][\w .\-]{0,39}", assistant_name) is None:
            raise ValueError("AIC_ASSISTANT_NAME must be 1-40 characters: letters, digits, spaces, dot or dash.")
        if search_provider_id not in {"disabled", "searxng"}:
            raise ValueError("AIC_SEARCH_PROVIDER must be disabled or searxng")
        searxng_base_url = _loopback_http_url("AIC_SEARXNG_BASE_URL", "http://127.0.0.1:8888")

        return cls(
            ollama_base_url=base_url,
            model=model,
            num_ctx=_positive_int("OLLAMA_NUM_CTX", 4096, minimum=1024, maximum=65536),
            num_predict=_positive_int("OLLAMA_NUM_PREDICT", 512, minimum=1, maximum=4096),
            keep_alive=keep_alive,
            request_timeout_seconds=_positive_int("OLLAMA_TIMEOUT_SECONDS", 180, minimum=10, maximum=900),
            max_input_chars=_positive_int("ASSISTANT_MAX_INPUT_CHARS", 4000, minimum=100, maximum=20000),
            history_messages=_positive_int("ASSISTANT_HISTORY_MESSAGES", 8, minimum=0, maximum=24),
            history_char_budget=_positive_int("ASSISTANT_HISTORY_CHAR_BUDGET", 8000, minimum=0, maximum=50000),
            memory_context_char_budget=_positive_int("ASSISTANT_MEMORY_CONTEXT_CHAR_BUDGET", 2500, minimum=0, maximum=20000),
            database_path=_database_path(),
            local_files_root=PROJECT_ROOT / "data" / "aic-files",
            telegram_bot_token=telegram_bot_token,
            telegram_allowed_user_ids=telegram_allowed_user_ids,
            telegram_owner_user_ids=telegram_owner_user_ids,
            mailru_commands_enabled=_boolean("AIC_MAILRU_COMMANDS_ENABLED", False),
            mailru_authserv_id=os.getenv("AIC_MAILRU_AUTHSERV_ID", "mx.mail.ru").strip().lower() or "mx.mail.ru",
            mailru_address=mailru_address,
            mailru_app_password=mailru_app_password,
            mailru_allowed_senders=mailru_allowed_senders,
            mailru_owner_addresses=mailru_owner_addresses,
            mailru_allowed_recipients=mailru_allowed_recipients,
            yandex_mail_enabled=yandex_mail_enabled,
            yandex_mail_address=yandex_mail_address,
            yandex_mail_app_password=yandex_mail_app_password,
            yandex_mail_imap_host=yandex_mail_imap_host,
            yandex_disk_enabled=yandex_disk_enabled,
            yandex_disk_login=yandex_disk_login,
            yandex_disk_app_password=yandex_disk_app_password,
            mailru_max_automated_emails_per_day=_positive_int(
                "AIC_MAILRU_MAX_AUTOMATED_EMAILS_PER_DAY", 10, minimum=1, maximum=20
            ),
            remote_max_messages_per_minute=_positive_int(
                "AIC_REMOTE_MAX_MESSAGES_PER_MINUTE", 6, minimum=1, maximum=60
            ),
            telegram_voice_replies_enabled=telegram_voice_replies_enabled,
            telegram_startup_notice_enabled=telegram_startup_notice_enabled,
            telegram_self_send_enabled=telegram_self_send_enabled,
            tts_engine=tts_engine,
            piper_binary=piper_binary,
            piper_voice=piper_voice,
            telegram_web_search_enabled=telegram_web_search_enabled,
            search_provider_id=search_provider_id,
            assistant_name=assistant_name,
            image_daily_limit=_positive_int("AIC_IMAGE_DAILY_LIMIT", 5, minimum=1, maximum=50),
            image_per_command=_positive_int("AIC_IMAGE_PER_COMMAND", 3, minimum=1, maximum=5),
            gap_proposal_daily_limit=_positive_int("AIC_GAP_PROPOSAL_DAILY_LIMIT", 5, minimum=1, maximum=50),
            searxng_base_url=searxng_base_url,
            searxng_safesearch=_safesearch_level(),
            chat_agent_enabled=_boolean("AIC_CHAT_AGENT_ENABLED", True),
            trusted_apps=parse_trusted_apps(os.getenv("AIC_TRUSTED_APPS")),
            search_max_results=_positive_int("AIC_SEARCH_MAX_RESULTS", 10, minimum=1, maximum=20),
            research_max_pages=_positive_int("AIC_SEARCH_MAX_PAGES", 5, minimum=1, maximum=20),
            search_max_requests_per_day=_positive_int(
                "AIC_SEARCH_MAX_REQUESTS_PER_DAY", 25, minimum=1, maximum=1000
            ),
            search_timeout_seconds=_positive_int("AIC_SEARCH_TIMEOUT_SECONDS", 8, minimum=1, maximum=30),
            work_cycle_interval_seconds=_positive_int("AIC_WORK_CYCLE_INTERVAL_SECONDS", 60, minimum=5, maximum=3600),
        )
