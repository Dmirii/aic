from __future__ import annotations

from dataclasses import dataclass
import imaplib
import os
import socket
import ssl
from typing import Any, Callable

import httpx

from .email_utils import normalize_mailbox_address
from .yandex_connectors import _DAV_PROPFIND_BODY, YandexDiskReader


_ALLOWED_IMAP_HOSTS = frozenset({"imap.ya.ru", "imap.yandex.ru"})
_WEBDAV_URL = "https://webdav.yandex.ru/"
_TIMEOUT_SECONDS = 15


@dataclass(frozen=True, slots=True)
class DiagnosticOutcome:
    code: str
    message: str
    ok: bool = False


_MESSAGES = {
    "MAIL_DISABLED": "AIC Yandex Mail is disabled in the local .env; nothing was contacted.",
    "MAIL_CONFIG_MISSING": "Yandex Mail address or app password is missing; values were not displayed.",
    "MAIL_CONFIG_INVALID": "Yandex Mail address, app password or IMAP host is invalid; values were not displayed.",
    "MAIL_DNS_FAILURE": "Could not resolve the Yandex IMAP server name.",
    "MAIL_CONNECT_TIMEOUT": "Timed out while opening the Yandex IMAP/TLS connection.",
    "MAIL_CONNECT_REFUSED": "The Yandex IMAP TCP connection was refused.",
    "MAIL_TLS_CERTIFICATE_FAILURE": "TLS certificate validation failed for the Yandex IMAP connection.",
    "MAIL_TLS_HANDSHAKE_FAILURE": "TLS negotiation failed for the Yandex IMAP connection.",
    "MAIL_NETWORK_FAILURE": "A network error occurred while opening the Yandex IMAP connection.",
    "MAIL_CONNECT_FAILURE": "The Yandex IMAP connection failed; low-level details are suppressed.",
    "MAIL_AUTH_REJECTED": "Yandex rejected the IMAP login; check the local app password of type «Почта» and IMAP access locally.",
    "MAIL_AUTH_TIMEOUT": "Timed out during Yandex IMAP login.",
    "MAIL_AUTH_TLS_FAILURE": "TLS failed during Yandex IMAP login.",
    "MAIL_AUTH_NETWORK_FAILURE": "The network failed during Yandex IMAP login.",
    "MAIL_AUTH_FAILURE": "Yandex IMAP login failed; server details are suppressed.",
    "MAIL_INBOX_OPEN_FAILED": "Login succeeded, but read-only INBOX selection failed.",
    "MAIL_UID_SEARCH_FAILED": "Login and INBOX worked, but metadata-only UID SEARCH failed.",
    "MAIL_OK": (
        "Yandex IMAP/TLS login, read-only INBOX selection and metadata-only UID checks succeeded. "
        "No message body was fetched and no email was sent."
    ),
    "DISK_DISABLED": "AIC Yandex Disk is disabled in the local .env; nothing was contacted.",
    "DISK_CONFIG_MISSING": "Yandex Disk login or app password is missing; values were not displayed.",
    "DISK_CONFIG_INVALID": "Yandex Disk login or app password is invalid; values were not displayed.",
    "DISK_DNS_FAILURE": "Could not resolve the Yandex WebDAV server name.",
    "DISK_TIMEOUT": "Timed out while contacting the Yandex WebDAV endpoint.",
    "DISK_CONNECT_REFUSED": "The Yandex WebDAV TCP connection was refused.",
    "DISK_TLS_CERTIFICATE_FAILURE": "TLS certificate validation failed for the Yandex WebDAV connection.",
    "DISK_TLS_HANDSHAKE_FAILURE": "TLS negotiation failed for the Yandex WebDAV connection.",
    "DISK_NETWORK_FAILURE": "A network error occurred while contacting Yandex WebDAV.",
    "DISK_CONNECT_FAILURE": "The Yandex WebDAV connection failed; low-level details are suppressed.",
    "DISK_AUTH_REJECTED": "Yandex rejected the WebDAV login; check the local app password of type «Файлы WebDAV» and the login.",
    "DISK_FORBIDDEN": "Yandex denied WebDAV access (HTTP 403); check the Yandex 360 plan and the app password locally.",
    "DISK_PAYMENT_REQUIRED": (
        "Yandex requires a Yandex 360 subscription for WebDAV (HTTP 402); "
        "check the subscription status of the AIC Yandex account locally."
    ),
    "DISK_REDIRECT_BLOCKED": "Yandex WebDAV returned a redirect; AIC did not follow it.",
    "DISK_OK": "Yandex WebDAV PROPFIND succeeded (HTTP 200/207); no file content was read.",
}


def _outcome(code: str) -> DiagnosticOutcome:
    return DiagnosticOutcome(code=code, message=_MESSAGES[code], ok=code.endswith("_OK"))


def _enabled_flag(raw: str | None) -> bool:
    return isinstance(raw, str) and raw.strip().casefold() == "true"


def _valid_app_password(raw_password: str) -> bool:
    return len(raw_password) <= 256 and not any(ord(character) < 33 or ord(character) == 127 for character in raw_password)


def _connection_error_code(exc: BaseException, *, prefix: str) -> str:
    if isinstance(exc, socket.gaierror):
        return f"{prefix}_DNS_FAILURE"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return f"{prefix}_CONNECT_TIMEOUT" if prefix == "MAIL" else f"{prefix}_TIMEOUT"
    if isinstance(exc, ConnectionRefusedError):
        return f"{prefix}_CONNECT_REFUSED"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return f"{prefix}_TLS_CERTIFICATE_FAILURE"
    if isinstance(exc, ssl.SSLError):
        return f"{prefix}_TLS_HANDSHAKE_FAILURE"
    if isinstance(exc, OSError):
        return f"{prefix}_NETWORK_FAILURE"
    return f"{prefix}_CONNECT_FAILURE"


def _mail_stage_error_code(exc: BaseException, *, stage: str) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "MAIL_AUTH_TIMEOUT" if stage == "auth" else "MAIL_INBOX_OPEN_FAILED"
    if isinstance(exc, ssl.SSLError):
        return "MAIL_AUTH_TLS_FAILURE" if stage == "auth" else "MAIL_INBOX_OPEN_FAILED"
    if isinstance(exc, OSError):
        return "MAIL_AUTH_NETWORK_FAILURE" if stage == "auth" else "MAIL_INBOX_OPEN_FAILED"
    if stage == "auth" and isinstance(exc, imaplib.IMAP4.error):
        return "MAIL_AUTH_REJECTED"
    if stage == "auth":
        return "MAIL_AUTH_FAILURE"
    return "MAIL_INBOX_OPEN_FAILED"


def diagnose_yandex_mail(
    address: str | None = None,
    app_password: str | None = None,
    *,
    enabled: bool | None = None,
    imap_host: str | None = None,
    imap_factory: Callable[[], Any] | None = None,
) -> DiagnosticOutcome:
    """Bounded, read-only Yandex IMAP preflight: login, INBOX select, metadata-only UID search."""
    if enabled is None:
        enabled = _enabled_flag(os.environ.get("AIC_YANDEX_MAIL_ENABLED"))
    if not enabled:
        return _outcome("MAIL_DISABLED")

    raw_address = os.environ.get("AIC_YANDEX_MAIL_ADDRESS", "") if address is None else address
    raw_password = os.environ.get("AIC_YANDEX_MAIL_APP_PASSWORD", "") if app_password is None else app_password
    raw_address = raw_address.strip() if isinstance(raw_address, str) else ""
    raw_password = raw_password.strip() if isinstance(raw_password, str) else ""
    if not raw_address or not raw_password:
        return _outcome("MAIL_CONFIG_MISSING")
    if not _valid_app_password(raw_password):
        return _outcome("MAIL_CONFIG_INVALID")
    try:
        mailbox_address = normalize_mailbox_address(raw_address)
    except ValueError:
        return _outcome("MAIL_CONFIG_INVALID")

    raw_host = os.environ.get("AIC_YANDEX_MAIL_IMAP_HOST", "imap.ya.ru") if imap_host is None else imap_host
    host = raw_host.strip().casefold() if isinstance(raw_host, str) else ""
    if host not in _ALLOWED_IMAP_HOSTS:
        return _outcome("MAIL_CONFIG_INVALID")

    mailbox: Any | None = None
    try:
        if imap_factory is None:
            mailbox = imaplib.IMAP4_SSL(
                host,
                993,
                ssl_context=ssl.create_default_context(),
                timeout=_TIMEOUT_SECONDS,
            )
        else:
            mailbox = imap_factory()
    except Exception as exc:
        return _outcome(_connection_error_code(exc, prefix="MAIL"))

    try:
        try:
            mailbox.login(mailbox_address, raw_password)
        except Exception as exc:
            return _outcome(_mail_stage_error_code(exc, stage="auth"))

        try:
            status, _ = mailbox.select("INBOX", readonly=True)
            if status != "OK":
                return _outcome("MAIL_INBOX_OPEN_FAILED")
        except Exception as exc:
            return _outcome(_mail_stage_error_code(exc, stage="inbox"))

        try:
            status, _ = mailbox.uid("SEARCH", None, "ALL")
            if status != "OK":
                return _outcome("MAIL_UID_SEARCH_FAILED")
        except Exception:
            return _outcome("MAIL_UID_SEARCH_FAILED")

        return _outcome("MAIL_OK")
    finally:
        try:
            mailbox.logout()
        except Exception:
            try:
                mailbox.shutdown()
            except Exception:
                pass


def _disk_transport_error_code(exc: BaseException) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "DISK_TIMEOUT"
    cause = exc.__cause__ if isinstance(exc, httpx.ConnectError) else None
    if cause is None and isinstance(exc, OSError):
        cause = exc
    if cause is not None:
        return _connection_error_code(cause, prefix="DISK")
    if isinstance(exc, httpx.TransportError):
        return "DISK_NETWORK_FAILURE"
    return "DISK_CONNECT_FAILURE"


def diagnose_yandex_disk(
    login: str | None = None,
    app_password: str | None = None,
    *,
    enabled: bool | None = None,
    transport: httpx.BaseTransport | None = None,
) -> DiagnosticOutcome:
    """Bounded, read-only WebDAV probe: one PROPFIND to the fixed root, same body and headers as the connector."""
    if enabled is None:
        enabled = _enabled_flag(os.environ.get("AIC_YANDEX_DISK_ENABLED"))
    if not enabled:
        return _outcome("DISK_DISABLED")

    raw_login = os.environ.get("AIC_YANDEX_DISK_LOGIN", "") if login is None else login
    raw_password = os.environ.get("AIC_YANDEX_DISK_APP_PASSWORD", "") if app_password is None else app_password
    raw_login = raw_login.strip() if isinstance(raw_login, str) else ""
    raw_password = raw_password.strip() if isinstance(raw_password, str) else ""
    if not raw_login or not raw_password:
        return _outcome("DISK_CONFIG_MISSING")
    if not _valid_app_password(raw_password):
        return _outcome("DISK_CONFIG_INVALID")

    client_kwargs: dict[str, Any] = {
        "auth": (raw_login, raw_password),
        "timeout": httpx.Timeout(_TIMEOUT_SECONDS),
        "verify": True,
        "follow_redirects": False,
        "trust_env": False,
    }
    if transport is not None:
        client_kwargs["transport"] = transport
    try:
        with httpx.Client(**client_kwargs) as client:
            response = client.request(
                "PROPFIND",
                _WEBDAV_URL,
                headers=YandexDiskReader._propfind_headers(depth="1"),
                content=_DAV_PROPFIND_BODY,
            )
    except httpx.TimeoutException:
        return _outcome("DISK_TIMEOUT")
    except httpx.ConnectError as exc:
        return _outcome(_disk_transport_error_code(exc))
    except httpx.TransportError:
        return _outcome("DISK_NETWORK_FAILURE")
    except OSError as exc:
        return _outcome(_disk_transport_error_code(exc))
    except Exception:
        return _outcome("DISK_CONNECT_FAILURE")

    status = response.status_code
    if status in {207, 200}:
        return _outcome("DISK_OK")
    if status == 401:
        return _outcome("DISK_AUTH_REJECTED")
    if status == 403:
        return _outcome("DISK_FORBIDDEN")
    if status == 402:
        return _outcome("DISK_PAYMENT_REQUIRED")
    if 300 <= status < 400:
        return _outcome("DISK_REDIRECT_BLOCKED")
    return DiagnosticOutcome(
        code="DISK_HTTP_ERROR",
        message=f"Yandex WebDAV returned unexpected HTTP status {status}; expected 200 or 207. Details are suppressed.",
        ok=False,
    )


def main() -> int:
    print(
        "Yandex diagnostics (read-only: IMAP login + INBOX select + UID search; WebDAV PROPFIND. "
        "No message bodies, no writes, no secrets displayed.)"
    )
    mail = diagnose_yandex_mail()
    disk = diagnose_yandex_disk()
    print(f"Mail: Result: {mail.code}")
    print(f"  {mail.message}")
    print(f"Disk: Result: {disk.code}")
    print(f"  {disk.message}")
    results = (mail, disk)
    enabled_results = [result for result in results if not result.code.endswith("_DISABLED")]
    if enabled_results and all(result.ok for result in enabled_results):
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
