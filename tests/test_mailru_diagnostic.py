from __future__ import annotations

import imaplib
import socket
import unittest

from app.mailru_diagnostic import diagnose_mailru_imap


class FakeIMAP:
    def __init__(self, *, login_error: Exception | None = None, select_status: str = "OK", search_status: str = "OK") -> None:
        self.login_error = login_error
        self.select_status = select_status
        self.search_status = search_status
        self.calls: list[tuple[object, ...]] = []

    def login(self, address: str, password: str) -> tuple[str, list[bytes]]:
        self.calls.append(("login", address, password))
        if self.login_error is not None:
            raise self.login_error
        return "OK", [b"authenticated"]

    def select(self, mailbox: str, *, readonly: bool) -> tuple[str, list[bytes]]:
        self.calls.append(("select", mailbox, readonly))
        return self.select_status, [b"0"]

    def response(self, code: str) -> tuple[str, list[bytes]]:
        self.calls.append(("response", code))
        return "UIDVALIDITY", [b"12345"]

    def uid(self, command: str, charset: None, criterion: str) -> tuple[str, list[bytes]]:
        self.calls.append(("uid", command, charset, criterion))
        return self.search_status, [b"1 2"]

    def logout(self) -> tuple[str, list[bytes]]:
        self.calls.append(("logout",))
        return "BYE", [b"closed"]


class MailruDiagnosticTests(unittest.TestCase):
    def test_success_checks_readonly_inbox_and_uid_metadata_only(self) -> None:
        mailbox = FakeIMAP()
        result = diagnose_mailru_imap(
            "AIC@example.test",
            "local-test-app-password",
            imap_factory=lambda: mailbox,
        )

        self.assertEqual(result.code, "PREFLIGHT_OK")
        self.assertTrue(result.ok)
        self.assertIn(("select", "INBOX", True), mailbox.calls)
        self.assertIn(("response", "UIDVALIDITY"), mailbox.calls)
        self.assertIn(("uid", "SEARCH", None, "ALL"), mailbox.calls)
        self.assertEqual(mailbox.calls[-1], ("logout",))
        self.assertFalse(any(call[0] in {"fetch", "store", "smtp", "send"} for call in mailbox.calls))

    def test_authentication_failure_is_categorized_without_server_text(self) -> None:
        mailbox = FakeIMAP(login_error=imaplib.IMAP4.error("secret-server-marker"))
        result = diagnose_mailru_imap(
            "aic@example.test",
            "local-test-app-password",
            imap_factory=lambda: mailbox,
        )

        self.assertEqual(result.code, "AUTH_REJECTED")
        self.assertNotIn("secret-server-marker", result.message)
        self.assertNotIn("local-test-app-password", result.message)
        self.assertEqual(mailbox.calls[-1], ("logout",))

    def test_mailbox_selection_failure_is_separate_from_login_failure(self) -> None:
        mailbox = FakeIMAP(select_status="NO")
        result = diagnose_mailru_imap(
            "aic@example.test",
            "local-test-app-password",
            imap_factory=lambda: mailbox,
        )
        self.assertEqual(result.code, "INBOX_OPEN_FAILED")
        self.assertNotIn(("uid", "SEARCH", None, "ALL"), mailbox.calls)

    def test_uid_search_failure_is_categorized_without_message_content(self) -> None:
        mailbox = FakeIMAP(search_status="NO")
        result = diagnose_mailru_imap(
            "aic@example.test",
            "local-test-app-password",
            imap_factory=lambda: mailbox,
        )
        self.assertEqual(result.code, "UID_SEARCH_FAILED")
        self.assertNotIn(b"1 2", result.message.encode())

    def test_dns_failure_has_safe_category(self) -> None:
        result = diagnose_mailru_imap(
            "aic@example.test",
            "local-test-app-password",
            imap_factory=lambda: (_ for _ in ()).throw(socket.gaierror("private-dns-marker")),
        )
        self.assertEqual(result.code, "DNS_FAILURE")
        self.assertNotIn("private-dns-marker", result.message)

    def test_missing_credentials_do_not_connect(self) -> None:
        called = False

        def factory() -> FakeIMAP:
            nonlocal called
            called = True
            return FakeIMAP()

        result = diagnose_mailru_imap("", "", imap_factory=factory)
        self.assertEqual(result.code, "CONFIG_MISSING")
        self.assertFalse(called)


if __name__ == "__main__":
    unittest.main()
