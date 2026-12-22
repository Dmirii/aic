from __future__ import annotations

import asyncio
from email import policy
from email.parser import BytesParser
import imaplib
import json
from pathlib import PurePosixPath
import re
import ssl
from typing import Any, Callable
from urllib.parse import quote, unquote, urlsplit
import xml.etree.ElementTree as ET

import httpx

from .email_utils import normalize_mailbox_address
from .local_files import (
    ALLOWED_EXTENSIONS,
    LocalFileError,
    _CONTROL_RE,
    _redact_inline,
    _redact_json,
    _sanitize_csv,
)
from .mailru_adapter import (
    MailTextPart,
    UnsafeMailMessage,
    _MAX_BODY_BYTES,
    _MAX_HEADER_BYTES,
    _MAX_TEXT_PARTS,
    _bodystructure_marks_attachment,
    _clean_body,
    _clean_header,
    _parse_bodystructure,
    _plain_text_sections,
)
from .settings import Settings


YANDEX_IMAP_HOSTS = frozenset({"imap.ya.ru", "imap.yandex.ru"})
YANDEX_IMAP_PORT = 993
YANDEX_WEBDAV_URL = "https://webdav.yandex.ru"
YANDEX_WEBDAV_HOST = "webdav.yandex.ru"

_MAX_MAIL_CANDIDATES = 50
_MAX_MAIL_RESULTS = 5
_MAX_MAIL_QUERY_CHARS = 160
_MAX_MAIL_UID_RESPONSE_BYTES = 128 * 1024
_MAX_DISK_LIST_ITEMS = 100
_MAX_DISK_XML_BYTES = 512 * 1024
_MAX_DISK_FILE_BYTES = 1_048_576
_MAX_DISK_DOWNLOAD_BYTES = 16 * 1_048_576
_MAX_DISK_CONTEXT_CHARS = 12_000
_DISK_ALLOWED_CONTENT_TYPES = frozenset(
    {
        "application/json",
        "application/octet-stream",
        "text/csv",
        "text/markdown",
        "text/plain",
    }
)
_DAV = "{DAV:}"
_DAV_PROPFIND_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:"><d:prop>'
    "<d:resourcetype/><d:getcontentlength/><d:getlastmodified/><d:getcontenttype/>"
    "</d:prop></d:propfind>"
).encode("utf-8")
_MAIL_HEADER_FIELDS = (
    "FROM SUBJECT DATE MESSAGE-ID CONTENT-TYPE CONTENT-DISPOSITION CONTENT-TRANSFER-ENCODING"
)

_ERROR_MESSAGES = {
    "mail_not_configured": "Коннектор Яндекс Почты выключен или не настроен. Секреты вводятся только локально в .env.",
    "mail_auth_rejected": (
        "Яндекс Почта отклонила IMAP-вход. Проверьте локально пароль приложения типа «Почта» "
        "и разрешение IMAP в настройках аккаунта Яндекса для AIC."
    ),
    "mail_inbox_unavailable": "Не удалось открыть INBOX Яндекс Почты в режиме только для чтения; письма не изменялись.",
    "mail_metadata_unavailable": "IMAP-проверка Яндекс Почты не завершилась; содержимое писем не загружалось.",
    "mail_unavailable": "Яндекс Почта временно недоступна. Подробности соединения и секреты скрыты.",
    "mail_query_invalid": "Запрос к Яндекс Почте пустой или слишком длинный.",
    "mail_no_results": "В ограниченном окне недавних писем подходящих результатов не найдено.",
    "disk_not_configured": "Коннектор Яндекс Диска выключен или не настроен. Секреты вводятся только локально в .env.",
    "disk_auth_rejected": "Яндекс Диск отклонил WebDAV-вход. Проверьте логин и пароль приложения типа «Файлы WebDAV».",
    "disk_forbidden": (
        "Яндекс Диск запретил WebDAV-доступ. Проверьте тариф Яндекс 360 и пароль приложения "
        "типа «Файлы WebDAV» аккаунта Яндекса для AIC."
    ),
    "disk_payment_required": (
        "Яндекс Диск требует подписку Яндекс 360 для WebDAV (HTTP 402). "
        "Проверьте статус подписки аккаунта Яндекса для AIC: она отсутствует, истекла или не оплачена."
    ),
    "disk_not_found": "Указанный путь на Яндекс Диске не найден.",
    "disk_unsupported_type": "AIC читает с Яндекс Диска только текстовые TXT, MD, CSV и JSON-файлы.",
    "disk_file_too_large": "Файл превышает безопасный лимит чтения AIC и не был передан модели.",
    "disk_path_invalid": "Путь на Яндекс Диске некорректен или выходит за границы корня.",
    "disk_response_invalid": "Яндекс Диск вернул ответ неподдерживаемого формата; данные не переданы модели.",
    "disk_redirect_blocked": "Яндекс Диск вернул перенаправление; AIC его не выполнял.",
    "disk_unavailable": "Яндекс Диск временно недоступен. Подробности соединения и секреты скрыты.",
}


class YandexConnectorError(RuntimeError):
    """A provider failure with a fixed, content-free user-facing message."""

    def __init__(self, code: str) -> None:
        self.code = code if code in _ERROR_MESSAGES else "disk_unavailable"
        super().__init__(_ERROR_MESSAGES[self.code])

    @property
    def user_message(self) -> str:
        return _ERROR_MESSAGES[self.code]


class YandexMailReader:
    """Bounded IMAP reader. Search is on-demand; connection preflight is separate."""

    def __init__(
        self,
        address: str,
        app_password: str,
        *,
        host: str = "imap.ya.ru",
        imap_factory: Callable[[], Any] | None = None,
        timeout_seconds: int = 15,
    ) -> None:
        try:
            self._address = normalize_mailbox_address(address)
        except (TypeError, ValueError):
            raise ValueError("Yandex Mail address is invalid.") from None
        self._password = _validate_secret(app_password, name="Yandex Mail app password")
        normalized_host = host.strip().casefold() if isinstance(host, str) else ""
        if normalized_host not in YANDEX_IMAP_HOSTS:
            raise ValueError("Yandex IMAP host is not allowed.")
        self._host = normalized_host
        self._imap_factory = imap_factory
        self._timeout = max(5, min(int(timeout_seconds), 30))

    def __repr__(self) -> str:
        return f"YandexMailReader(host={self._host!r}, credentials=<redacted>)"

    def preflight(self) -> None:
        """Check TLS/login and read-only mailbox metadata without fetching messages."""
        mailbox = self._connect()
        try:
            try:
                status, _ = mailbox.select("INBOX", readonly=True)
            except Exception:
                raise YandexConnectorError("mail_inbox_unavailable") from None
            if status != "OK":
                raise YandexConnectorError("mail_inbox_unavailable")
            if not self._uidvalidity(mailbox):
                raise YandexConnectorError("mail_metadata_unavailable")
            try:
                status, data = mailbox.uid("SEARCH", None, "ALL")
            except Exception:
                raise YandexConnectorError("mail_metadata_unavailable") from None
            if status != "OK" or _uid_response_size(data) > _MAX_MAIL_UID_RESPONSE_BYTES:
                raise YandexConnectorError("mail_metadata_unavailable")
        finally:
            _logout_imap(mailbox)

    def search_recent_text(self, query: str | None = None, *, limit: int = 5) -> list[dict[str, str]]:
        """Search or summarize only the latest bounded INBOX window, in read-only mode."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_MAIL_RESULTS:
            raise ValueError("Yandex Mail result limit is invalid.")
        terms: list[str] = []
        if query is not None:
            if not isinstance(query, str) or not query.strip() or len(query) > _MAX_MAIL_QUERY_CHARS:
                raise YandexConnectorError("mail_query_invalid")
            terms = _query_terms(query)
            if not terms:
                raise YandexConnectorError("mail_query_invalid")

        mailbox = self._connect()
        try:
            try:
                status, _ = mailbox.select("INBOX", readonly=True)
            except Exception:
                raise YandexConnectorError("mail_inbox_unavailable") from None
            if status != "OK":
                raise YandexConnectorError("mail_inbox_unavailable")
            try:
                status, data = mailbox.uid("SEARCH", None, "ALL")
            except Exception:
                raise YandexConnectorError("mail_metadata_unavailable") from None
            if status != "OK" or _uid_response_size(data) > _MAX_MAIL_UID_RESPONSE_BYTES:
                raise YandexConnectorError("mail_metadata_unavailable")

            uids = sorted(set(_parse_uid_list(data)))[-_MAX_MAIL_CANDIDATES:]
            results: list[dict[str, str]] = []
            for uid in reversed(uids):
                try:
                    headers = _fetch_literal(
                        mailbox,
                        uid,
                        f"BODY.PEEK[HEADER.FIELDS ({_MAIL_HEADER_FIELDS})]",
                    )
                    if not headers or len(headers) > _MAX_HEADER_BYTES:
                        continue
                    parsed_headers = BytesParser(policy=policy.default).parsebytes(headers)
                    subject = _redact_header(str(parsed_headers.get("Subject", "")), 180)
                    date_value = _redact_header(str(parsed_headers.get("Date", "")), 80)
                    from_value = _redact_header(str(parsed_headers.get("From", "")), 240)
                    structure = _parse_bodystructure(_fetch_metadata(mailbox, uid, "BODYSTRUCTURE"))
                    body = _extract_plain_text(mailbox, uid, structure, headers)
                except (UnsafeMailMessage, ValueError, TypeError):
                    continue
                except Exception:
                    continue
                if not body:
                    continue
                searchable = f"{subject}\n{from_value}\n{body}".casefold()
                if terms and not all(term in searchable for term in terms):
                    continue
                results.append(
                    {
                        "date": date_value or "Дата не указана",
                        "subject": subject or "(без темы)",
                        "text": _clip_text(body, 1200),
                    }
                )
                if len(results) >= limit:
                    break
            return results
        finally:
            _logout_imap(mailbox)

    def _connect(self) -> Any:
        try:
            if self._imap_factory is not None:
                mailbox = self._imap_factory()
            else:
                mailbox = imaplib.IMAP4_SSL(
                    self._host,
                    YANDEX_IMAP_PORT,
                    ssl_context=ssl.create_default_context(),
                    timeout=self._timeout,
                )
        except Exception:
            raise YandexConnectorError("mail_unavailable") from None
        try:
            mailbox.login(self._address, self._password)
            return mailbox
        except imaplib.IMAP4.error:
            _logout_imap(mailbox)
            raise YandexConnectorError("mail_auth_rejected") from None
        except Exception:
            _logout_imap(mailbox)
            raise YandexConnectorError("mail_unavailable") from None

    @staticmethod
    def _uidvalidity(mailbox: Any) -> int | None:
        try:
            response = mailbox.response("UIDVALIDITY")
        except Exception:
            return None
        values: list[bytes | str] = []
        if isinstance(response, tuple) and len(response) > 1:
            data = response[1]
            if isinstance(data, (list, tuple)):
                values.extend(item for item in data if isinstance(item, (bytes, str)))
            elif isinstance(data, (bytes, str)):
                values.append(data)
        for item in values:
            match = re.search(rb"[0-9]+" if isinstance(item, bytes) else r"[0-9]+", item)
            if match:
                try:
                    value = int(match.group(0))
                except (ValueError, TypeError):
                    continue
                if value > 0:
                    return value
        return None


class YandexDiskReader:
    """Bounded HTTPS WebDAV reader; exposes only PROPFIND and GET operations."""

    def __init__(
        self,
        login: str,
        app_password: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._login = _validate_login(login)
        self._password = _validate_secret(app_password, name="Yandex Disk WebDAV app password")
        self._transport = transport
        self._timeout = max(3.0, min(float(timeout_seconds), 30.0))

    def __repr__(self) -> str:
        return "YandexDiskReader(transport='webdav_https', credentials=<redacted>)"

    @staticmethod
    def normalize_path(path: str) -> str:
        if not isinstance(path, str) or len(path) > 512:
            raise YandexConnectorError("disk_path_invalid")
        value = path.strip()
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise YandexConnectorError("disk_path_invalid")
        if "\\" in value or "?" in value or "#" in value or "://" in value or "//" in value:
            raise YandexConnectorError("disk_path_invalid")
        value = value.strip("/")
        if not value:
            return "/"
        parts = value.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise YandexConnectorError("disk_path_invalid")
        if any(len(part) > 255 for part in parts):
            raise YandexConnectorError("disk_path_invalid")
        return "/" + "/".join(parts)

    def probe_root(self) -> None:
        """Validate WebDAV authorization using Depth: 0; discard the response body."""
        _status, _headers, _content = self._request(
            "PROPFIND",
            "/",
            headers=self._propfind_headers(depth="0"),
            content=_DAV_PROPFIND_BODY,
            expected_statuses={207, 200},
            max_response_bytes=64 * 1024,
        )

    def list_folder(self, path: str = "/") -> dict[str, Any]:
        normalized = self.normalize_path(path)
        _status, _headers, content = self._request(
            "PROPFIND",
            normalized,
            headers=self._propfind_headers(depth="1"),
            content=_DAV_PROPFIND_BODY,
            expected_statuses={207},
            max_response_bytes=_MAX_DISK_XML_BYTES,
        )
        if b"<!doctype" in content.lower() or b"<!entity" in content.lower():
            raise YandexConnectorError("disk_response_invalid")
        try:
            root = ET.fromstring(content)
        except (ET.ParseError, ValueError):
            raise YandexConnectorError("disk_response_invalid") from None
        entries: list[dict[str, Any]] = []
        truncated = False
        requested = normalized.rstrip("/")
        for item in root.iter(f"{_DAV}response"):
            href_node = item.find(f"{_DAV}href")
            if href_node is None or not isinstance(href_node.text, str):
                continue
            item_path = self._path_from_href(href_node.text)
            if item_path is None or item_path == normalized:
                continue
            relative = self._direct_child_name(requested, item_path)
            if relative is None:
                continue
            properties = self._successful_properties(item)
            if properties is None:
                continue
            resource_type = properties.find(f"{_DAV}resourcetype")
            is_directory = resource_type is not None and resource_type.find(f"{_DAV}collection") is not None
            size_value = properties.findtext(f"{_DAV}getcontentlength")
            try:
                size_bytes = int(size_value) if size_value and size_value.isdigit() else None
            except (TypeError, ValueError):
                size_bytes = None
            modified = properties.findtext(f"{_DAV}getlastmodified") or ""
            content_type = properties.findtext(f"{_DAV}getcontenttype") or ""
            entry = {
                "name": _clean_remote_value(relative, 255),
                "path": item_path,
                "is_directory": is_directory,
                "size_bytes": size_bytes,
                "modified_at": _clean_remote_value(modified, 80),
                "content_type": _clean_remote_value(content_type, 120),
            }
            if len(entries) >= _MAX_DISK_LIST_ITEMS:
                truncated = True
                break
            entries.append(entry)
        return {"path": normalized, "entries": entries, "truncated": truncated}

    def download_file(self, path: str) -> dict[str, Any]:
        """Download one explicitly named file as bytes; it is never passed to the model."""
        normalized = self.normalize_path(path)
        if normalized == "/" or normalized.endswith("/"):
            raise YandexConnectorError("disk_path_invalid")
        _status, _headers, content = self._request(
            "GET",
            normalized,
            headers={"Accept": "*/*"},
            content=None,
            expected_statuses={200},
            max_response_bytes=_MAX_DISK_DOWNLOAD_BYTES,
        )
        filename = normalized.rsplit("/", 1)[-1]
        if not filename:
            raise YandexConnectorError("disk_path_invalid")
        return {"path": normalized, "filename": _clean_remote_value(filename, 255), "content": content}

    def read_text_file(self, path: str) -> dict[str, Any]:
        normalized = self.normalize_path(path)
        if normalized == "/" or normalized.endswith("/"):
            raise YandexConnectorError("disk_path_invalid")
        suffix = PurePosixPath(normalized).suffix.casefold()
        if suffix not in ALLOWED_EXTENSIONS:
            raise YandexConnectorError("disk_unsupported_type")
        _status, headers, content = self._request(
            "GET",
            normalized,
            headers={"Accept": "text/plain, text/markdown, text/csv, application/json, application/octet-stream"},
            content=None,
            expected_statuses={200},
            max_response_bytes=_MAX_DISK_FILE_BYTES,
        )
        content_type = headers.get("content-type", "").split(";", 1)[0].strip().casefold()
        if content_type and content_type not in _DISK_ALLOWED_CONTENT_TYPES:
            raise YandexConnectorError("disk_unsupported_type")
        text = _decode_text(content)
        try:
            if suffix == ".json":
                parsed = json.loads(text)
                sanitized_value, redactions = _redact_json(parsed)
                text = json.dumps(sanitized_value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            elif suffix == ".csv":
                text, redactions = _sanitize_csv(text)
            else:
                text, redactions = _redact_inline(text)
        except (LocalFileError, json.JSONDecodeError, RecursionError, TypeError, ValueError):
            raise YandexConnectorError("disk_response_invalid") from None
        text = text.strip()
        truncated = len(text) > _MAX_DISK_CONTEXT_CHARS
        if truncated:
            text = text[: _MAX_DISK_CONTEXT_CHARS - 1].rstrip() + "…"
        return {
            "path": normalized,
            "text": text,
            "size_bytes": len(content),
            "redactions": redactions,
            "truncated": truncated,
        }

    @staticmethod
    def _propfind_headers(*, depth: str) -> dict[str, str]:
        return {
            "Depth": depth,
            "Content-Type": "application/xml; charset=utf-8",
            "Accept": "application/xml, text/xml",
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        content: bytes | None,
        expected_statuses: set[int],
        max_response_bytes: int,
    ) -> tuple[int, dict[str, str], bytes]:
        if method not in {"PROPFIND", "GET"} or max_response_bytes <= 0:
            raise ValueError("Only bounded WebDAV PROPFIND and GET operations are allowed.")
        url = self._url_for_path(path, directory=method == "PROPFIND")
        client_kwargs: dict[str, Any] = {
            "auth": (self._login, self._password),
            "timeout": httpx.Timeout(self._timeout),
            "verify": True,
            "follow_redirects": False,
            "trust_env": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        try:
            with httpx.Client(**client_kwargs) as client:
                with client.stream(method, url, headers=headers, content=content) as response:
                    status = response.status_code
                    if status in {301, 302, 303, 307, 308}:
                        raise YandexConnectorError("disk_redirect_blocked")
                    if status == 401:
                        raise YandexConnectorError("disk_auth_rejected")
                    if status == 403:
                        raise YandexConnectorError("disk_forbidden")
                    if status == 402:
                        raise YandexConnectorError("disk_payment_required")
                    if status == 404:
                        raise YandexConnectorError("disk_not_found")
                    if status not in expected_statuses:
                        raise YandexConnectorError("disk_unavailable")
                    content_length = response.headers.get("content-length", "")
                    if content_length.isdigit() and int(content_length) > max_response_bytes:
                        raise YandexConnectorError("disk_file_too_large")
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in response.iter_bytes():
                        total += len(chunk)
                        if total > max_response_bytes:
                            raise YandexConnectorError("disk_file_too_large")
                        chunks.append(chunk)
                    return status, dict(response.headers), b"".join(chunks)
        except YandexConnectorError:
            raise
        except httpx.TimeoutException:
            raise YandexConnectorError("disk_unavailable") from None
        except httpx.RequestError:
            raise YandexConnectorError("disk_unavailable") from None
        except Exception:
            raise YandexConnectorError("disk_unavailable") from None

    @staticmethod
    def _url_for_path(path: str, *, directory: bool) -> str:
        normalized = YandexDiskReader.normalize_path(path)
        if normalized == "/":
            return f"{YANDEX_WEBDAV_URL}/"
        encoded = "/".join(quote(segment, safe="-._~") for segment in normalized.strip("/").split("/"))
        url_path = "/" + encoded
        if directory:
            url_path += "/"
        return f"{YANDEX_WEBDAV_URL}{url_path}"

    @staticmethod
    def _path_from_href(href: str) -> str | None:
        if not isinstance(href, str) or len(href) > 2048:
            return None
        parsed = urlsplit(href)
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            return None
        if parsed.scheme or parsed.netloc:
            try:
                port = parsed.port
            except ValueError:
                return None
            if (
                parsed.scheme.casefold() != "https"
                or (parsed.hostname or "").casefold() != YANDEX_WEBDAV_HOST
                or port not in {None, 443}
            ):
                return None
        try:
            decoded = unquote(parsed.path, errors="strict")
            normalized = YandexDiskReader.normalize_path(decoded)
        except (UnicodeError, YandexConnectorError):
            return None
        return normalized

    @staticmethod
    def _direct_child_name(parent: str, item_path: str) -> str | None:
        if parent in {"", "/"}:
            relative = item_path.strip("/")
        else:
            prefix = parent + "/"
            if not item_path.startswith(prefix):
                return None
            relative = item_path[len(prefix) :]
        if not relative or "/" in relative:
            return None
        return relative

    @staticmethod
    def _successful_properties(response: ET.Element) -> ET.Element | None:
        for propstat in response.findall(f"{_DAV}propstat"):
            status_text = propstat.findtext(f"{_DAV}status") or ""
            if " 200 " in f" {status_text} ":
                return propstat.find(f"{_DAV}prop")
        return None


class YandexDataAccess:
    """Local email/data access with background connection preflight and no remote-channel exposure."""

    def __init__(
        self,
        settings: Settings,
        *,
        mail_reader: YandexMailReader | None = None,
        disk_reader: YandexDiskReader | None = None,
        mail_poll_interval_seconds: float = 60.0,
        mail_poll_backoff_seconds: float = 10.0,
    ) -> None:
        self.mail_reader = mail_reader
        self.disk_reader = disk_reader
        if mail_reader is None and settings.yandex_mail_enabled:
            self.mail_reader = YandexMailReader(
                settings.yandex_mail_address or "",
                settings.yandex_mail_app_password or "",
                host=settings.yandex_mail_imap_host,
            )
        if disk_reader is None and settings.yandex_disk_enabled:
            self.disk_reader = YandexDiskReader(
                settings.yandex_disk_login or "",
                settings.yandex_disk_app_password or "",
            )
        self._last_result = {"mail": "idle", "disk": "idle"}
        self._mail_poll_interval = max(10.0, min(float(mail_poll_interval_seconds), 3600.0))
        self._mail_backoff = max(1.0, min(float(mail_poll_backoff_seconds), 300.0))
        self._mail_running = False
        self._mail_stop_event: asyncio.Event | None = None
        self._mail_task: asyncio.Task[None] | None = None

    def __repr__(self) -> str:
        return (
            "YandexDataAccess("
            f"mail_enabled={self.mail_reader is not None}, "
            f"disk_enabled={self.disk_reader is not None}, credentials=<redacted>)"
        )

    @property
    def mail_enabled(self) -> bool:
        return self.mail_reader is not None

    @property
    def disk_enabled(self) -> bool:
        return self.disk_reader is not None

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {
            "mail": {
                "configured": self.mail_enabled,
                "enabled": self.mail_enabled,
                "transport": "imap_ssl_read_only",
                "last_result": self._last_result["mail"],
                "running": self._mail_running,
                "automatic_polling": self.mail_enabled,
                "smtp": False,
                "attachments": False,
            },
            "disk": {
                "configured": self.disk_enabled,
                "enabled": self.disk_enabled,
                "transport": "webdav_https_read_only",
                "last_result": self._last_result["disk"],
                "automatic_polling": False,
                "writes": False,
                "yandex_360_plan_required": True,
            },
        }

    async def start(self) -> None:
        """Start the shared background connection-preflight lifecycle for email."""
        if self._mail_task is not None or self.mail_reader is None:
            return
        self._mail_stop_event = asyncio.Event()
        self._mail_running = True
        self._mail_task = asyncio.create_task(
            self._run_mail_polling(self._mail_stop_event),
            name="aic-yandex-mail-poller",
        )

    async def stop(self) -> None:
        if self._mail_stop_event is not None:
            self._mail_stop_event.set()
        task = self._mail_task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        self._mail_task = None
        self._mail_stop_event = None
        self._mail_running = False

    async def _run_mail_polling(self, stop_event: asyncio.Event) -> None:
        backoff = self._mail_backoff
        try:
            while not stop_event.is_set():
                try:
                    await asyncio.to_thread(self.poll_mail_once)
                    backoff = self._mail_backoff
                    wait_seconds = self._mail_poll_interval
                except asyncio.CancelledError:
                    raise
                except Exception:
                    wait_seconds = backoff
                    backoff = min(300.0, backoff * 2.0)
                await self._wait_or_stop(stop_event, wait_seconds)
        finally:
            self._mail_running = False

    @staticmethod
    async def _wait_or_stop(stop_event: asyncio.Event, seconds: float) -> None:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        except TimeoutError:
            pass

    def poll_mail_once(self) -> None:
        """Check IMAP login and INBOX metadata without fetching message bodies."""
        if self.mail_reader is None:
            raise YandexConnectorError("mail_not_configured")
        try:
            self.mail_reader.preflight()
        except Exception:
            self._last_result["mail"] = "temporarily_unavailable"
            raise
        self._last_result["mail"] = "checked"

    def search_mail(self, query: str | None = None) -> list[dict[str, str]]:
        if self.mail_reader is None:
            raise YandexConnectorError("mail_not_configured")
        try:
            result = self.mail_reader.search_recent_text(query, limit=_MAX_MAIL_RESULTS)
        except YandexConnectorError as exc:
            if exc.code != "mail_query_invalid":
                self._last_result["mail"] = "temporarily_unavailable"
            raise
        except Exception:
            self._last_result["mail"] = "temporarily_unavailable"
            raise YandexConnectorError("mail_unavailable") from None
        self._last_result["mail"] = "checked"
        return result

    def list_disk(self, path: str = "/") -> dict[str, Any]:
        if self.disk_reader is None:
            raise YandexConnectorError("disk_not_configured")
        try:
            normalized = YandexDiskReader.normalize_path(path)
            result = self.disk_reader.list_folder(normalized)
        except YandexConnectorError as exc:
            if exc.code != "disk_path_invalid":
                self._last_result["disk"] = "temporarily_unavailable"
            raise
        except Exception:
            self._last_result["disk"] = "temporarily_unavailable"
            raise YandexConnectorError("disk_unavailable") from None
        self._last_result["disk"] = "checked"
        return result

    def read_disk(self, path: str) -> dict[str, Any]:
        if self.disk_reader is None:
            raise YandexConnectorError("disk_not_configured")
        try:
            normalized = YandexDiskReader.normalize_path(path)
            result = self.disk_reader.read_text_file(normalized)
        except YandexConnectorError as exc:
            if exc.code not in {"disk_path_invalid", "disk_unsupported_type"}:
                self._last_result["disk"] = "temporarily_unavailable"
            raise
        except Exception:
            self._last_result["disk"] = "temporarily_unavailable"
            raise YandexConnectorError("disk_unavailable") from None
        self._last_result["disk"] = "checked"
        return result

    def download_disk(self, path: str) -> dict[str, Any]:
        if self.disk_reader is None:
            raise YandexConnectorError("disk_not_configured")
        try:
            normalized = YandexDiskReader.normalize_path(path)
            result = self.disk_reader.download_file(normalized)
        except YandexConnectorError as exc:
            if exc.code != "disk_path_invalid":
                self._last_result["disk"] = "temporarily_unavailable"
            raise
        except Exception:
            self._last_result["disk"] = "temporarily_unavailable"
            raise YandexConnectorError("disk_unavailable") from None
        self._last_result["disk"] = "checked"
        return result

    async def aclose(self) -> None:
        await self.stop()
        self.close()

    def close(self) -> None:
        # Connections and HTTP clients are scoped to one operation; stop the poller first.
        if self._mail_task is not None:
            self._mail_task.cancel()
        self._mail_task = None
        self._mail_stop_event = None
        self._mail_running = False


def _validate_secret(value: str, *, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} is invalid.")
    secret = value.strip()
    if not secret or len(secret) > 256 or any(ord(character) < 33 or ord(character) == 127 for character in secret):
        raise ValueError(f"{name} is invalid.")
    return secret


def _validate_login(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Yandex Disk login is invalid.")
    login = value.strip()
    if (
        not login
        or len(login) > 256
        or any(ord(character) < 33 or ord(character) == 127 for character in login)
        or any(character in login for character in "/\\?#")
    ):
        raise ValueError("Yandex Disk login is invalid.")
    return login


def _logout_imap(mailbox: Any) -> None:
    try:
        mailbox.logout()
    except Exception:
        try:
            mailbox.shutdown()
        except Exception:
            pass


def _uid_response_size(data: Any) -> int:
    if not isinstance(data, (list, tuple)):
        return _MAX_MAIL_UID_RESPONSE_BYTES + 1
    total = 0
    for item in data:
        if isinstance(item, bytes):
            total += len(item)
        elif isinstance(item, str):
            total += len(item.encode("utf-8", "replace"))
        else:
            return _MAX_MAIL_UID_RESPONSE_BYTES + 1
        if total > _MAX_MAIL_UID_RESPONSE_BYTES:
            return total
    return total


def _parse_uid_list(data: Any) -> list[int]:
    result: list[int] = []
    if not isinstance(data, (list, tuple)):
        return result
    for item in data:
        if not isinstance(item, (bytes, str)):
            continue
        raw = item.decode("ascii", "ignore") if isinstance(item, bytes) else item
        for word in raw.split():
            if word.isdigit():
                uid = int(word)
                if uid > 0:
                    result.append(uid)
    return result


def _fetch_literal(mailbox: Any, uid: int, item: str) -> bytes:
    status, data = mailbox.uid("FETCH", str(uid), f"({item})")
    if status != "OK" or not isinstance(data, (list, tuple)):
        raise UnsafeMailMessage("IMAP message section could not be fetched.")
    for row in data:
        if isinstance(row, tuple) and len(row) >= 2 and isinstance(row[1], bytes):
            return row[1]
    return b""


def _fetch_metadata(mailbox: Any, uid: int, item: str) -> bytes:
    status, data = mailbox.uid("FETCH", str(uid), f"({item})")
    if status != "OK" or not isinstance(data, (list, tuple)):
        raise UnsafeMailMessage("IMAP message structure could not be fetched.")
    rows: list[bytes] = []
    for row in data:
        if isinstance(row, tuple) and row and isinstance(row[0], bytes):
            rows.append(row[0])
        elif isinstance(row, bytes):
            rows.append(row)
    joined = b" ".join(rows)
    if len(joined) > 64 * 1024:
        raise UnsafeMailMessage("IMAP body structure is too large.")
    return joined


def _extract_plain_text(mailbox: Any, uid: int, structure: Any, top_headers: bytes) -> str | None:
    for candidate in _plain_text_sections(structure)[:_MAX_TEXT_PARTS]:
        if candidate.octets is None or candidate.octets <= 0 or candidate.octets > _MAX_BODY_BYTES:
            continue
        if candidate.section == "TEXT":
            mime_headers = top_headers
        else:
            mime_headers = _fetch_literal(mailbox, uid, f"BODY.PEEK[{candidate.section}.MIME]")
        if len(mime_headers) > _MAX_HEADER_BYTES:
            continue
        part_headers = BytesParser(policy=policy.default).parsebytes(mime_headers)
        if (
            part_headers.get_content_type().casefold() != "text/plain"
            or part_headers.get_content_disposition() == "attachment"
            or part_headers.get_filename()
            or _bodystructure_marks_attachment(structure, candidate.section)
        ):
            continue
        body = _fetch_literal(mailbox, uid, f"BODY.PEEK[{candidate.section}]<0.{_MAX_BODY_BYTES}>")
        if len(body) >= _MAX_BODY_BYTES:
            continue
        separator = b"" if mime_headers.endswith(b"\r\n\r\n") else b"\r\n"
        part = BytesParser(policy=policy.default).parsebytes(mime_headers + separator + body)
        if part.get_content_type().casefold() != "text/plain" or part.is_multipart():
            continue
        try:
            content = part.get_content()
        except (LookupError, UnicodeError, ValueError):
            continue
        if isinstance(content, str):
            cleaned = _clean_body(content)
            if cleaned:
                return _redact_inline(cleaned)[0]
    return None


def _query_terms(query: str) -> list[str]:
    stop_words = {
        "and", "for", "from", "the", "with", "about", "это", "что", "где", "как", "мне", "моя",
        "мой", "мое", "моё", "письмо", "письма", "почта", "почту", "найди", "найти", "поищи",
        "покажи", "последний", "последние", "входящие", "ящик", "яндекс", "mail", "email", "inbox",
    }
    values = [term.casefold() for term in re.findall(r"[\w-]{2,}", query, flags=re.UNICODE)]
    return [term for term in values if term not in stop_words][:8]


def _redact_header(value: str, maximum: int) -> str:
    cleaned = _clean_header(value, max_length=maximum)
    return _redact_inline(cleaned)[0]


def _clip_text(value: str, maximum: int) -> str:
    text = value.strip()
    if len(text) <= maximum:
        return text
    return text[: maximum - 1].rstrip() + "…"


def _clean_remote_value(value: str, maximum: int) -> str:
    normalized = str(value).replace("\r", " ").replace("\n", " ")
    return _CONTROL_RE.sub(" ", normalized).strip()[:maximum]


def _decode_text(content: bytes) -> str:
    try:
        if content.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            text = content.decode("utf-32")
        elif content.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = content.decode("utf-16")
        else:
            text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise YandexConnectorError("disk_response_invalid") from None
    return _CONTROL_RE.sub(" ", text.replace("\r\n", "\n").replace("\r", "\n"))
