from __future__ import annotations

from dataclasses import dataclass
import imaplib
import os
import socket
import ssl
from typing import Any, Callable

from .email_utils import normalize_mailbox_address
from .mailru_adapter import MailruMailboxAdapter


@dataclass(frozen=True, slots=True)
class DiagnosticOutcome:
    code: str
    message: str
    ok: bool = False


_MESSAGES = {
    "CONFIG_MISSING": "Local mailbox address or app password is missing; values were not displayed.",
    "CONFIG_INVALID": "Local mailbox address or app-password format is invalid; values were not displayed.",
    "DNS_FAILURE": "Could not resolve the IMAP server name.",
    "CONNECT_TIMEOUT": "Timed out while opening the IMAP/TLS connection.",
    "CONNECT_REFUSED": "The IMAP TCP connection was refused.",
    "TLS_CERTIFICATE_FAILURE": "TLS certificate validation failed.",
    "TLS_HANDSHAKE_FAILURE": "TLS negotiation failed.",
    "NETWORK_FAILURE": "A network error occurred while opening the IMAP connection.",
    "CONNECT_FAILURE": "The IMAP connection failed; low-level details are suppressed.",
    "AUTH_REJECTED": "The IMAP server rejected login; check the active app password and Mail access scope locally.",
    "AUTH_TIMEOUT": "Timed out during IMAP login.",
    "AUTH_TLS_FAILURE": "TLS failed during IMAP login.",
    "AUTH_NETWORK_FAILURE": "The network failed during IMAP login.",
    "AUTH_FAILURE": "IMAP login failed; server details are suppressed.",
    "INBOX_OPEN_FAILED": "Login succeeded, but read-only INBOX selection failed.",
    "UIDVALIDITY_FAILED": "Read-only INBOX opened, but required UIDVALIDITY metadata was unavailable.",
    "UID_SEARCH_FAILED": "Login and INBOX metadata worked, but metadata-only UID SEARCH failed.",
    "PREFLIGHT_OK": (
        "IMAP/TLS login, read-only INBOX selection and metadata-only UID checks succeeded. "
        "No message body was fetched and no email was sent."
    ),
}


def _outcome(code: str) -> DiagnosticOutcome:
    return DiagnosticOutcome(code=code, message=_MESSAGES[code], ok=code == "PREFLIGHT_OK")


def _connection_error_code(exc: BaseException) -> str:
    if isinstance(exc, socket.gaierror):
        return "DNS_FAILURE"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "CONNECT_TIMEOUT"
    if isinstance(exc, ConnectionRefusedError):
        return "CONNECT_REFUSED"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "TLS_CERTIFICATE_FAILURE"
    if isinstance(exc, ssl.SSLError):
        return "TLS_HANDSHAKE_FAILURE"
    if isinstance(exc, OSError):
        return "NETWORK_FAILURE"
    return "CONNECT_FAILURE"


def _stage_error_code(exc: BaseException, *, stage: str) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "AUTH_TIMEOUT" if stage == "auth" else "INBOX_OPEN_FAILED"
    if isinstance(exc, ssl.SSLError):
        return "AUTH_TLS_FAILURE" if stage == "auth" else "INBOX_OPEN_FAILED"
    if isinstance(exc, OSError):
        return "AUTH_NETWORK_FAILURE" if stage == "auth" else "INBOX_OPEN_FAILED"
    if stage == "auth" and isinstance(exc, imaplib.IMAP4.error):
        return "AUTH_REJECTED"
    if stage == "auth":
        return "AUTH_FAILURE"
    return "INBOX_OPEN_FAILED"


def diagnose_mailru_imap(
    address: str | None = None,
    app_password: str | None = None,
    *,
    imap_factory: Callable[[], Any] | None = None,
) -> DiagnosticOutcome:
    """Perform a bounded, read-only IMAP preflight without fetching email bodies or sending mail."""
    raw_address = os.environ.get("AIC_MAILRU_ADDRESS", "") if address is None else address
    raw_password = os.environ.get("AIC_MAILRU_APP_PASSWORD", "") if app_password is None else app_password
    raw_address = raw_address.strip() if isinstance(raw_address, str) else ""
    raw_password = raw_password.strip() if isinstance(raw_password, str) else ""
    if not raw_address or not raw_password:
        return _outcome("CONFIG_MISSING")
    if len(raw_password) > 256 or any(ord(character) < 33 for character in raw_password):
        return _outcome("CONFIG_INVALID")
    try:
        mailbox_address = normalize_mailbox_address(raw_address)
    except ValueError:
        return _outcome("CONFIG_INVALID")

    mailbox: Any | None = None
    try:
        if imap_factory is None:
            mailbox = imaplib.IMAP4_SSL(
                "imap.mail.ru",
                993,
                ssl_context=ssl.create_default_context(),
                timeout=15,
            )
        else:
            mailbox = imap_factory()
    except Exception as exc:
        return _outcome(_connection_error_code(exc))

    try:
        try:
            mailbox.login(mailbox_address, raw_password)
        except Exception as exc:
            return _outcome(_stage_error_code(exc, stage="auth"))

        try:
            status, _ = mailbox.select("INBOX", readonly=True)
            if status != "OK":
                return _outcome("INBOX_OPEN_FAILED")
        except Exception as exc:
            return _outcome(_stage_error_code(exc, stage="inbox"))

        try:
            MailruMailboxAdapter._read_uidvalidity(mailbox)
        except Exception:
            return _outcome("UIDVALIDITY_FAILED")

        try:
            status, _ = mailbox.uid("SEARCH", None, "ALL")
            if status != "OK":
                return _outcome("UID_SEARCH_FAILED")
        except Exception:
            return _outcome("UID_SEARCH_FAILED")

        return _outcome("PREFLIGHT_OK")
    finally:
        try:
            mailbox.logout()
        except Exception:
            try:
                mailbox.shutdown()
            except Exception:
                pass


def main() -> int:
    print("Mail.ru IMAP preflight (read-only; no email body fetch; no SMTP; no email sent)")
    result = diagnose_mailru_imap()
    print(f"Result: {result.code}")
    print(result.message)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
