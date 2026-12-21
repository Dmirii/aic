from __future__ import annotations

import imaplib
import socket
import unittest

import httpx

from app.yandex_diagnostic import diagnose_yandex_disk, diagnose_yandex_mail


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

    def uid(self, command: str, charset: None, criterion: str) -> tuple[str, list[bytes]]:
        self.calls.append(("uid", command, charset, criterion))
        return self.search_status, [b"1 2"]

    def logout(self) -> tuple[str, list[bytes]]:
        self.calls.append(("logout",))
        return "BYE", [b"closed"]


class YandexMailDiagnosticTests(unittest.TestCase):
    def test_success_checks_readonly_inbox_and_uid_metadata_only(self) -> None:
        mailbox = FakeIMAP()
        result = diagnose_yandex_mail(
            "owner@yandex.example",
            "local-test-app-password",
            enabled=True,
            imap_factory=lambda: mailbox,
        )

        self.assertEqual(result.code, "MAIL_OK")
        self.assertTrue(result.ok)
        self.assertIn(("select", "INBOX", True), mailbox.calls)
        self.assertIn(("uid", "SEARCH", None, "ALL"), mailbox.calls)
        self.assertEqual(mailbox.calls[-1], ("logout",))
        self.assertFalse(any(call[0] in {"fetch", "store", "smtp", "send"} for call in mailbox.calls))

    def test_authentication_failure_is_categorized_without_server_text(self) -> None:
        mailbox = FakeIMAP(login_error=imaplib.IMAP4.error("secret-server-marker"))
        result = diagnose_yandex_mail(
            "owner@yandex.example",
            "local-test-app-password",
            enabled=True,
            imap_factory=lambda: mailbox,
        )

        self.assertEqual(result.code, "MAIL_AUTH_REJECTED")
        self.assertNotIn("secret-server-marker", result.message)
        self.assertNotIn("local-test-app-password", result.message)
        self.assertEqual(mailbox.calls[-1], ("logout",))

    def test_inbox_selection_failure_is_separate_from_login_failure(self) -> None:
        mailbox = FakeIMAP(select_status="NO")
        result = diagnose_yandex_mail(
            "owner@yandex.example",
            "local-test-app-password",
            enabled=True,
            imap_factory=lambda: mailbox,
        )
        self.assertEqual(result.code, "MAIL_INBOX_OPEN_FAILED")
        self.assertNotIn(("uid", "SEARCH", None, "ALL"), mailbox.calls)

    def test_dns_failure_has_safe_category(self) -> None:
        result = diagnose_yandex_mail(
            "owner@yandex.example",
            "local-test-app-password",
            enabled=True,
            imap_factory=lambda: (_ for _ in ()).throw(socket.gaierror("private-dns-marker")),
        )
        self.assertEqual(result.code, "MAIL_DNS_FAILURE")
        self.assertNotIn("private-dns-marker", result.message)

    def test_missing_credentials_do_not_connect(self) -> None:
        called = False

        def factory() -> FakeIMAP:
            nonlocal called
            called = True
            return FakeIMAP()

        result = diagnose_yandex_mail("", "", enabled=True, imap_factory=factory)
        self.assertEqual(result.code, "MAIL_CONFIG_MISSING")
        self.assertFalse(called)

    def test_disabled_service_does_not_connect(self) -> None:
        called = False

        def factory() -> FakeIMAP:
            nonlocal called
            called = True
            return FakeIMAP()

        result = diagnose_yandex_mail(
            "owner@yandex.example",
            "local-test-app-password",
            enabled=False,
            imap_factory=factory,
        )
        self.assertEqual(result.code, "MAIL_DISABLED")
        self.assertFalse(called)

    def test_non_allowlisted_imap_host_is_rejected_without_connect(self) -> None:
        called = False

        def factory() -> FakeIMAP:
            nonlocal called
            called = True
            return FakeIMAP()

        result = diagnose_yandex_mail(
            "owner@yandex.example",
            "local-test-app-password",
            enabled=True,
            imap_host="imap.attacker.example",
            imap_factory=factory,
        )
        self.assertEqual(result.code, "MAIL_CONFIG_INVALID")
        self.assertFalse(called)


class YandexDiskDiagnosticTests(unittest.TestCase):
    @staticmethod
    def _transport(status: int) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, request=request)

        return httpx.MockTransport(handler)

    def test_propfind_success_returns_ok(self) -> None:
        result = diagnose_yandex_disk(
            "owner",
            "local-test-app-password",
            enabled=True,
            transport=self._transport(207),
        )
        self.assertEqual(result.code, "DISK_OK")
        self.assertTrue(result.ok)

    def test_propfind_matches_connector_body_and_headers(self) -> None:
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["method"] = request.method
            seen["url"] = str(request.url)
            seen["depth"] = request.headers.get("Depth")
            seen["content_type"] = request.headers.get("Content-Type")
            seen["body"] = request.content
            return httpx.Response(207, request=request)

        result = diagnose_yandex_disk(
            "owner",
            "local-test-app-password",
            enabled=True,
            transport=httpx.MockTransport(handler),
        )
        self.assertEqual(result.code, "DISK_OK")
        self.assertEqual(seen["method"], "PROPFIND")
        self.assertEqual(seen["url"], "https://webdav.yandex.ru/")
        self.assertEqual(seen["depth"], "1")
        self.assertIn("application/xml", str(seen["content_type"]))
        self.assertIn(b"<d:propfind", seen["body"])

    def test_unauthorized_is_categorized_as_auth_rejection(self) -> None:
        result = diagnose_yandex_disk(
            "owner",
            "local-test-app-password",
            enabled=True,
            transport=self._transport(401),
        )
        self.assertEqual(result.code, "DISK_AUTH_REJECTED")
        self.assertNotIn("local-test-app-password", result.message)

    def test_forbidden_is_categorized_separately(self) -> None:
        result = diagnose_yandex_disk(
            "owner",
            "local-test-app-password",
            enabled=True,
            transport=self._transport(403),
        )
        self.assertEqual(result.code, "DISK_FORBIDDEN")

    def test_payment_required_402_names_the_tariff_and_shows_the_status(self) -> None:
        result = diagnose_yandex_disk(
            "owner",
            "local-test-app-password",
            enabled=True,
            transport=self._transport(402),
        )
        self.assertEqual(result.code, "DISK_PAYMENT_REQUIRED")
        self.assertIn("402", result.message)
        self.assertIn("Yandex 360", result.message)
        self.assertNotIn("local-test-app-password", result.message)

    def test_redirect_is_not_followed(self) -> None:
        result = diagnose_yandex_disk(
            "owner",
            "local-test-app-password",
            enabled=True,
            transport=self._transport(302),
        )
        self.assertEqual(result.code, "DISK_REDIRECT_BLOCKED")

    def test_http_200_is_accepted_as_success(self) -> None:
        result = diagnose_yandex_disk(
            "owner",
            "local-test-app-password",
            enabled=True,
            transport=self._transport(200),
        )
        self.assertEqual(result.code, "DISK_OK")

    def test_unexpected_status_is_categorized_and_shown(self) -> None:
        result = diagnose_yandex_disk(
            "owner",
            "local-test-app-password",
            enabled=True,
            transport=self._transport(500),
        )
        self.assertEqual(result.code, "DISK_HTTP_ERROR")
        self.assertIn("500", result.message)
        self.assertNotIn("local-test-app-password", result.message)

    def test_missing_credentials_do_not_request(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("transport must not be used without configuration")

        result = diagnose_yandex_disk(
            "",
            "",
            enabled=True,
            transport=httpx.MockTransport(handler),
        )
        self.assertEqual(result.code, "DISK_CONFIG_MISSING")

    def test_disabled_service_does_not_request(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("transport must not be used while disabled")

        result = diagnose_yandex_disk(
            "owner",
            "local-test-app-password",
            enabled=False,
            transport=httpx.MockTransport(handler),
        )
        self.assertEqual(result.code, "DISK_DISABLED")

    def test_dns_failure_has_safe_category(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("wrapped") from socket.gaierror("private-dns-marker")

        result = diagnose_yandex_disk(
            "owner",
            "local-test-app-password",
            enabled=True,
            transport=httpx.MockTransport(handler),
        )
        self.assertEqual(result.code, "DISK_DNS_FAILURE")
        self.assertNotIn("private-dns-marker", result.message)

    def test_connect_refused_has_safe_category(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("wrapped") from ConnectionRefusedError()

        result = diagnose_yandex_disk(
            "owner",
            "local-test-app-password",
            enabled=True,
            transport=httpx.MockTransport(handler),
        )
        self.assertEqual(result.code, "DISK_CONNECT_REFUSED")


if __name__ == "__main__":
    unittest.main()
