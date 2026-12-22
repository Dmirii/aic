from __future__ import annotations

from dataclasses import replace
import imaplib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from app.api import create_app
from app.channels import Channel
from app.database import SQLiteStore
from app.settings import Settings
from app.status import public_status
from app.yandex_connectors import (
    YANDEX_WEBDAV_HOST,
    YandexConnectorError,
    YandexDataAccess,
    YandexDiskReader,
    YandexMailReader,
)


MAIL_PASSWORD = "mail-app-password-fixture"
DISK_PASSWORD = "disk-webdav-password-fixture"


class YandexSettingsTests(unittest.TestCase):
    def test_services_are_independent_opt_ins_and_credentials_are_hidden(self) -> None:
        with patch.dict(
            os.environ,
            {
                "AIC_YANDEX_MAIL_ENABLED": "true",
                "AIC_YANDEX_MAIL_ADDRESS": "SECOND.Account@Yandex.example",
                "AIC_YANDEX_MAIL_APP_PASSWORD": MAIL_PASSWORD,
                "AIC_YANDEX_MAIL_IMAP_HOST": "imap.yandex.ru",
            },
            clear=True,
        ):
            mail_settings = Settings.from_env()
        self.assertTrue(mail_settings.yandex_mail_enabled)
        self.assertEqual(mail_settings.yandex_mail_address, "second.account@yandex.example")
        self.assertEqual(mail_settings.yandex_mail_imap_host, "imap.yandex.ru")
        self.assertFalse(mail_settings.yandex_disk_enabled)
        self.assertNotIn(MAIL_PASSWORD, repr(mail_settings))

        with patch.dict(
            os.environ,
            {
                "AIC_YANDEX_DISK_ENABLED": "true",
                "AIC_YANDEX_DISK_LOGIN": "second.account@yandex.example",
                "AIC_YANDEX_DISK_APP_PASSWORD": DISK_PASSWORD,
            },
            clear=True,
        ):
            disk_settings = Settings.from_env()
        self.assertFalse(disk_settings.yandex_mail_enabled)
        self.assertTrue(disk_settings.yandex_disk_enabled)
        self.assertEqual(disk_settings.yandex_disk_login, "second.account@yandex.example")
        self.assertNotIn(DISK_PASSWORD, repr(disk_settings))

    def test_partial_invalid_or_hostile_yandex_configuration_fails_closed(self) -> None:
        invalid_cases = [
            {"AIC_YANDEX_MAIL_ENABLED": "sometimes"},
            {"AIC_YANDEX_MAIL_ENABLED": "true"},
            {"AIC_YANDEX_MAIL_ADDRESS": "owner@yandex.example", "AIC_YANDEX_MAIL_APP_PASSWORD": MAIL_PASSWORD},
            {
                "AIC_YANDEX_MAIL_ENABLED": "true",
                "AIC_YANDEX_MAIL_ADDRESS": "owner@yandex.example",
                "AIC_YANDEX_MAIL_APP_PASSWORD": MAIL_PASSWORD,
                "AIC_YANDEX_MAIL_IMAP_HOST": "attacker.invalid",
            },
            {
                "AIC_YANDEX_DISK_ENABLED": "true",
                "AIC_YANDEX_DISK_LOGIN": "owner@yandex.example",
            },
            {
                "AIC_YANDEX_DISK_ENABLED": "true",
                "AIC_YANDEX_DISK_LOGIN": "owner@yandex.example/../../other",
                "AIC_YANDEX_DISK_APP_PASSWORD": DISK_PASSWORD,
            },
        ]
        for env in invalid_cases:
            with self.subTest(keys=sorted(env)), patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    Settings.from_env()

    def test_explicitly_disabled_yandex_services_ignore_stored_credentials(self) -> None:
        for off_value in ("false", "0", ""):
            with self.subTest(off_value=off_value):
                env = {
                    "AIC_YANDEX_MAIL_ENABLED": off_value,
                    "AIC_YANDEX_MAIL_ADDRESS": "owner@yandex.example",
                    "AIC_YANDEX_MAIL_APP_PASSWORD": MAIL_PASSWORD,
                    "AIC_YANDEX_DISK_ENABLED": off_value,
                    "AIC_YANDEX_DISK_LOGIN": "owner@yandex.example",
                    "AIC_YANDEX_DISK_APP_PASSWORD": DISK_PASSWORD,
                }
                with patch.dict(os.environ, env, clear=True):
                    settings = Settings.from_env()
                self.assertFalse(settings.yandex_mail_enabled)
                self.assertFalse(settings.yandex_disk_enabled)

    def test_removed_enabled_flag_with_stored_credentials_still_fails_closed(self) -> None:
        for env in (
            {"AIC_YANDEX_DISK_LOGIN": "owner@yandex.example", "AIC_YANDEX_DISK_APP_PASSWORD": DISK_PASSWORD},
            {"AIC_YANDEX_MAIL_ADDRESS": "owner@yandex.example", "AIC_YANDEX_MAIL_APP_PASSWORD": MAIL_PASSWORD},
        ):
            with self.subTest(keys=sorted(env)), patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    Settings.from_env()


class FakeYandexIMAP:
    def __init__(self, messages: dict[int, dict[str, bytes]], *, uidvalidity: int = 41) -> None:
        self.messages = messages
        self.uidvalidity = uidvalidity
        self.readonly_values: list[bool] = []
        self.commands: list[tuple[str, tuple[object, ...]]] = []
        self.logged_out = False

    def login(self, _address: str, _password: str):
        return "OK", [b"logged in"]

    def select(self, mailbox: str, readonly: bool = False):
        self.readonly_values.append(readonly)
        if mailbox != "INBOX":
            return "NO", []
        return "OK", [str(len(self.messages)).encode("ascii")]

    def response(self, key: str):
        if key == "UIDVALIDITY":
            return "UIDVALIDITY", [str(self.uidvalidity).encode("ascii")]
        return key, []

    def uid(self, command: str, *args):
        operation = command.upper()
        self.commands.append((operation, args))
        if operation == "SEARCH":
            return "OK", [" ".join(str(uid) for uid in sorted(self.messages)).encode("ascii")]
        if operation == "FETCH":
            uid = int(args[0])
            query = str(args[1])
            message = self.messages[uid]
            if "HEADER.FIELDS" in query:
                return "OK", [(b"1 (UID " + str(uid).encode() + b" BODY[HEADER.FIELDS]", message["headers"])]
            if "BODYSTRUCTURE" in query:
                return "OK", [message["structure"]]
            if ".MIME]" in query:
                section = query.split("BODY.PEEK[", 1)[1].split(".MIME", 1)[0]
                return "OK", [(b"1 BODY[MIME]", message.get(f"mime:{section}", b""))]
            if "BODY.PEEK[" in query:
                section = query.split("BODY.PEEK[", 1)[1].split("]", 1)[0]
                body_key = "body" if section == "TEXT" else f"body:{section}"
                return "OK", [(b"1 BODY[TEXT]", message.get(body_key, b""))]
        raise AssertionError(f"Unexpected IMAP command: {operation} {args!r}")

    def logout(self):
        self.logged_out = True
        return "BYE", [b"logout"]


class YandexMailReaderTests(unittest.TestCase):
    @staticmethod
    def _plain_message(subject: str, body: bytes, sender: str = "friend@example.org") -> dict[str, bytes]:
        headers = (
            f"From: {sender}\r\n"
            f"Subject: {subject}\r\n"
            "Date: Tue, 13 Oct 2026 10:15:00 +0000\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            "Content-Transfer-Encoding: 7bit\r\n\r\n"
        ).encode("ascii")
        structure = (
            b"2 (UID 2 BODYSTRUCTURE (\"TEXT\" \"PLAIN\" (\"CHARSET\" \"UTF-8\") NIL NIL \"7BIT\" "
            + str(len(body)).encode("ascii")
            + b" 1))"
        )
        return {"headers": headers, "structure": structure, "body": body}

    def test_search_is_read_only_bounded_and_uses_body_peek(self) -> None:
        messages = {
            5: self._plain_message("Old note", b"This old message is unrelated."),
            8: self._plain_message("Invoice", b"Receipt reference 4815 is ready."),
        }
        fake = FakeYandexIMAP(messages)
        reader = YandexMailReader("owner@yandex.example", MAIL_PASSWORD, imap_factory=lambda: fake)

        result = reader.search_recent_text("receipt", limit=3)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["subject"], "Invoice")
        self.assertIn("Receipt reference 4815", result[0]["text"])
        self.assertEqual(fake.readonly_values, [True])
        self.assertTrue(fake.logged_out)
        self.assertTrue(all(operation in {"SEARCH", "FETCH"} for operation, _args in fake.commands))
        fetched = [str(args[1]) for operation, args in fake.commands if operation == "FETCH"]
        self.assertTrue(fetched)
        body_sections = [query for query in fetched if "BODY[" in query or "BODY.PEEK[" in query]
        self.assertTrue(body_sections)
        self.assertTrue(all("BODY.PEEK[" in query for query in body_sections))
        self.assertFalse(any("BODY[" in query and "BODY.PEEK[" not in query for query in body_sections))

    def test_authentication_error_is_fixed_and_does_not_expose_secret(self) -> None:
        class RejectedIMAP(FakeYandexIMAP):
            def login(self, _address: str, _password: str):
                raise imaplib.IMAP4.error(f"login rejected {MAIL_PASSWORD}")

        fake = RejectedIMAP({})
        reader = YandexMailReader("owner@yandex.example", MAIL_PASSWORD, imap_factory=lambda: fake)
        with self.assertRaises(YandexConnectorError) as caught:
            reader.search_recent_text()
        self.assertEqual(caught.exception.code, "mail_auth_rejected")
        self.assertNotIn(MAIL_PASSWORD, str(caught.exception))
        self.assertNotIn(MAIL_PASSWORD, repr(reader))
        self.assertTrue(fake.logged_out)

    def test_oversized_uid_metadata_is_rejected_before_fetching_messages(self) -> None:
        class HugeUIDIMAP(FakeYandexIMAP):
            def uid(self, command: str, *args):
                if command.upper() == "SEARCH":
                    self.commands.append((command.upper(), args))
                    return "OK", [b"1" * (128 * 1024 + 1)]
                return super().uid(command, *args)

        fake = HugeUIDIMAP({})
        reader = YandexMailReader("owner@yandex.example", MAIL_PASSWORD, imap_factory=lambda: fake)
        with self.assertRaises(YandexConnectorError) as caught:
            reader.search_recent_text()
        self.assertEqual(caught.exception.code, "mail_metadata_unavailable")
        self.assertFalse(any(operation == "FETCH" for operation, _args in fake.commands))
        self.assertTrue(fake.logged_out)

    def test_query_and_limit_are_validated_before_network_access(self) -> None:
        def fail_if_called():
            raise AssertionError("The IMAP factory must not run for invalid input.")

        reader = YandexMailReader("owner@yandex.example", MAIL_PASSWORD, imap_factory=fail_if_called)
        with self.assertRaises(YandexConnectorError) as caught:
            reader.search_recent_text("  ")
        self.assertEqual(caught.exception.code, "mail_query_invalid")
        with self.assertRaises(ValueError):
            reader.search_recent_text(None, limit=6)


class YandexEmailLifecycleTests(unittest.TestCase):
    class FakeReader:
        def __init__(self, error: Exception | None = None) -> None:
            self.error = error
            self.preflight_calls = 0

        def preflight(self) -> None:
            self.preflight_calls += 1
            if self.error is not None:
                raise self.error

    def _access(self, reader) -> YandexDataAccess:
        with patch.dict(os.environ, {}, clear=True):
            settings = Settings.from_env()
        return YandexDataAccess(settings, mail_reader=reader)

    def test_preflight_is_read_only_and_does_not_fetch_message_bodies(self) -> None:
        fake = FakeYandexIMAP({})
        reader = YandexMailReader("owner@yandex.example", MAIL_PASSWORD, imap_factory=lambda: fake)

        reader.preflight()

        self.assertEqual(fake.readonly_values, [True])
        self.assertTrue(fake.logged_out)
        self.assertTrue(fake.commands)
        self.assertFalse(any(operation == "FETCH" for operation, _args in fake.commands))

    def test_poll_once_updates_common_email_status(self) -> None:
        reader = self.FakeReader()
        access = self._access(reader)

        access.poll_mail_once()
        snapshot = access.snapshot()["mail"]
        self.assertEqual(snapshot["last_result"], "checked")
        self.assertTrue(snapshot["automatic_polling"])
        self.assertFalse(snapshot["running"])

        reader.error = RuntimeError("connection failed")
        with self.assertRaises(RuntimeError):
            access.poll_mail_once()
        self.assertEqual(access.snapshot()["mail"]["last_result"], "temporarily_unavailable")

    def test_background_poller_starts_and_stops(self) -> None:
        import asyncio

        reader = self.FakeReader()
        access = self._access(reader)

        async def scenario() -> None:
            await access.start()
            for _ in range(100):
                if reader.preflight_calls and access.snapshot()["mail"]["last_result"] == "checked":
                    break
                await asyncio.sleep(0.01)
            self.assertGreater(reader.preflight_calls, 0)
            self.assertTrue(access.snapshot()["mail"]["running"])
            await access.stop()
            self.assertFalse(access.snapshot()["mail"]["running"])

        asyncio.run(scenario())


class YandexDiskReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.requests: list[httpx.Request] = []

    def _reader(self, handler) -> YandexDiskReader:
        def capture(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        return YandexDiskReader(
            "owner@yandex.example",
            DISK_PASSWORD,
            transport=httpx.MockTransport(capture),
        )

    @staticmethod
    def _folder_response() -> httpx.Response:
        xml = f"""<?xml version="1.0" encoding="utf-8"?>
        <d:multistatus xmlns:d="DAV:">
          <d:response><d:href>/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
          <d:response><d:href>/Notes%20and%20plans/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype><d:getcontentlength>0</d:getcontentlength></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
          <d:response><d:href>/report%20one.txt</d:href><d:propstat><d:prop><d:resourcetype/><d:getcontentlength>17</d:getcontentlength><d:getcontenttype>text/plain</d:getcontenttype></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
        </d:multistatus>"""
        return httpx.Response(207, headers={"Content-Type": "application/xml"}, text=xml)

    def test_listing_uses_depth_one_propfind_and_only_returns_direct_children(self) -> None:
        reader = self._reader(lambda request: self._folder_response())
        result = reader.list_folder("/")
        self.assertEqual(result["path"], "/")
        self.assertEqual([entry["name"] for entry in result["entries"]], ["Notes and plans", "report one.txt"])
        self.assertTrue(result["entries"][0]["is_directory"])
        self.assertFalse(result["entries"][1]["is_directory"])
        self.assertEqual(self.requests[0].method, "PROPFIND")
        self.assertEqual(self.requests[0].headers.get("Depth"), "1")
        self.assertEqual(self.requests[0].url.host, YANDEX_WEBDAV_HOST)
        self.assertEqual(self.requests[0].url.scheme, "https")

    def test_text_preview_redacts_secrets_and_download_returns_original_bytes(self) -> None:
        original = b"title,secret\nplan,API_KEY=should-not-be-shown\n"

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path == "/report.csv":
                return httpx.Response(200, headers={"Content-Type": "text/csv; charset=utf-8"}, content=original)
            return httpx.Response(404)

        reader = self._reader(handler)
        preview = reader.read_text_file("/report.csv")
        self.assertGreaterEqual(preview["redactions"], 1)
        self.assertNotIn("should-not-be-shown", preview["text"])
        self.assertEqual(preview["size_bytes"], len(original))
        downloaded = reader.download_file("/report.csv")
        self.assertEqual(downloaded["content"], original)
        self.assertEqual(downloaded["filename"], "report.csv")
        self.assertEqual([request.method for request in self.requests], ["GET", "GET"])
        self.assertTrue(all(request.url.host == YANDEX_WEBDAV_HOST for request in self.requests))

    def test_redirects_are_blocked_and_no_second_request_is_followed(self) -> None:
        reader = self._reader(lambda _request: httpx.Response(302, headers={"Location": "https://attacker.invalid/file"}))
        with self.assertRaises(YandexConnectorError) as caught:
            reader.download_file("/notes.pdf")
        self.assertEqual(caught.exception.code, "disk_redirect_blocked")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].url.host, YANDEX_WEBDAV_HOST)

    def test_payment_required_402_is_a_tariff_problem_not_a_network_problem(self) -> None:
        reader = self._reader(lambda _request: httpx.Response(402))
        with self.assertRaises(YandexConnectorError) as caught:
            reader.list_folder("/")
        self.assertEqual(caught.exception.code, "disk_payment_required")
        self.assertIn("Яндекс 360", caught.exception.user_message)
        self.assertEqual(len(self.requests), 1)

    def test_path_traversal_and_remote_href_hosts_are_rejected(self) -> None:
        for path in ("../secret.txt", "/a/../../secret.txt", "//attacker.invalid/file", "\\\\server\\share"):
            with self.subTest(path=path), self.assertRaises(YandexConnectorError):
                YandexDiskReader.normalize_path(path)
        self.assertIsNone(YandexDiskReader._path_from_href("https://attacker.invalid/private.txt"))
        self.assertIsNone(YandexDiskReader._path_from_href("https://webdav.yandex.ru:444/file.txt"))

    def test_webdav_dtd_is_rejected(self) -> None:
        dtd = b'<!DOCTYPE d:multistatus [<!ENTITY secret "not-safe">]><d:multistatus xmlns:d="DAV:"></d:multistatus>'
        reader = self._reader(lambda _request: httpx.Response(207, content=dtd))
        with self.assertRaises(YandexConnectorError) as caught:
            reader.list_folder("/")
        self.assertEqual(caught.exception.code, "disk_response_invalid")


class YandexApiTests(unittest.TestCase):
    class FakeModel:
        def __init__(self) -> None:
            self.calls: list[list[dict[str, str]]] = []

        def chat(self, messages):
            self.calls.append(messages)
            return "fixture answer"

        def model_available(self) -> bool:
            return True

        def close(self) -> None:
            pass

    class FakeMail:
        def preflight(self):
            self.preflight_calls = getattr(self, "preflight_calls", 0) + 1

        def search_recent_text(self, query, *, limit):
            self.last_query = query
            self.last_limit = limit
            return [{"date": "2026-10-13", "subject": "Fixture subject", "text": "Fixture body"}]

    class FakeDisk:
        def list_folder(self, path):
            return {"path": path, "entries": [{"name": "fixture.txt", "path": "/fixture.txt", "is_directory": False}], "truncated": False}

        def read_text_file(self, path):
            return {"path": path, "text": "safe fixture text", "size_bytes": 17, "redactions": 0, "truncated": False}

        def download_file(self, path):
            return {"path": path, "filename": "fixture.txt", "content": b"fixture download"}

    def test_local_routes_surface_read_only_data_and_status_without_credentials(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.dict(os.environ, {}, clear=True):
                settings = replace(
                    Settings.from_env(),
                    database_path=root / "assistant.sqlite3",
                    local_files_root=root / "aic-files",
                )
            fake_mail = self.FakeMail()
            fake_model = self.FakeModel()
            store = SQLiteStore(settings.database_path)
            access = YandexDataAccess(settings, mail_reader=fake_mail, disk_reader=self.FakeDisk())
            app = create_app(settings, store, fake_model, yandex_access=access)

            async def scenario() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                        initial = (await client.get("/v1/status")).json()
                        self.assertTrue(initial["integrations"]["yandex"]["mail"]["configured"])
                        self.assertTrue(initial["integrations"]["yandex"]["mail"]["running"])
                        self.assertTrue(initial["integrations"]["yandex"]["mail"]["automatic_polling"])
                        self.assertTrue(initial["integrations"]["yandex"]["disk"]["configured"])
                        self.assertNotIn(MAIL_PASSWORD, json.dumps(initial))
                        self.assertNotIn(DISK_PASSWORD, json.dumps(initial))

                        mail = await client.post("/v1/yandex/mail/search", json={"query": "invoice"})
                        self.assertEqual(mail.status_code, 200)
                        self.assertEqual(mail.json()["count"], 1)
                        self.assertEqual(fake_mail.last_query, "invoice")
                        self.assertEqual(fake_mail.last_limit, 5)

                        listing = await client.post("/v1/yandex/disk/list", json={"path": "/"})
                        self.assertEqual(listing.status_code, 200)
                        self.assertEqual(listing.json()["entries"][0]["name"], "fixture.txt")
                        preview = await client.post("/v1/yandex/disk/read", json={"path": "/fixture.txt"})
                        self.assertEqual(preview.status_code, 200)
                        self.assertEqual(preview.json()["text"], "safe fixture text")
                        download = await client.post("/v1/yandex/disk/download", json={"path": "/fixture.txt"})
                        self.assertEqual(download.status_code, 200)
                        self.assertEqual(download.content, b"fixture download")
                        self.assertEqual(download.headers["content-type"], "application/octet-stream")
                        self.assertIn("attachment", download.headers["content-disposition"])

                        capabilities = (await client.get("/v1/capabilities")).json()
                        self.assertTrue(capabilities["yandex_data"]["mail"]["configured"])
                        self.assertFalse(capabilities["yandex_data"]["mail"]["on_demand_only"])
                        self.assertTrue(capabilities["yandex_data"]["mail"]["content_on_demand_only"])
                        self.assertTrue(capabilities["yandex_data"]["mail"]["connection_polling"])
                        self.assertTrue(capabilities["yandex_data"]["automatic_polling"])
                        self.assertFalse(capabilities["yandex_data"]["disk_automatic_polling"])
                        self.assertFalse(capabilities["yandex_data"]["mail"]["mailbox_mutations"])
                        self.assertTrue(capabilities["yandex_data"]["disk"]["explicit_download"])
                        self.assertFalse(capabilities["yandex_data"]["disk"]["upload_rename_delete_publish"])
                        public = (await client.get("/v1/status/public")).json()
                        self.assertEqual(public["version"], 3)
                        self.assertEqual(public["connectors"]["yandex_mail"], "online")
                        self.assertEqual(public["connectors"]["yandex_disk"], "online")
                        encoded_public = json.dumps(public)
                        self.assertNotIn("fixture", encoded_public)

                        mail_chat = await client.post("/v1/chat", json={"message": "/yandex-mail invoice"})
                        self.assertEqual(mail_chat.status_code, 200)
                        self.assertEqual(mail_chat.json()["data_source"], "yandex_mail")
                        self.assertIn("Fixture body", str(fake_model.calls[-1]))
                        mail_history = store.get_history(Channel.LOCAL, mail_chat.json()["session_id"], 10)
                        self.assertNotIn("Fixture body", json.dumps(mail_history))

                        disk_chat = await client.post(
                            "/v1/chat", json={"message": "/yandex-disk read /fixture.txt"}
                        )
                        self.assertEqual(disk_chat.status_code, 200)
                        self.assertEqual(disk_chat.json()["data_source"], "yandex_disk")
                        self.assertIn("safe fixture text", str(fake_model.calls[-1]))
                        disk_history = store.get_history(Channel.LOCAL, disk_chat.json()["session_id"], 10)
                        self.assertNotIn("safe fixture text", json.dumps(disk_history))

                        traversal = await client.post("/v1/yandex/disk/list", json={"path": "/../secret.txt"})
                        self.assertEqual(traversal.status_code, 422)
                        extra = await client.post("/v1/yandex/disk/download", json={"path": "/fixture.txt", "delete": True})
                        self.assertEqual(extra.status_code, 422)
                        denied_command = await client.post("/v1/chat", json={"message": "/yandex-disk delete /fixture.txt"})
                        self.assertEqual(denied_command.status_code, 422)
                        after_invalid_input = (await client.get("/v1/status/public")).json()
                        self.assertEqual(after_invalid_input["connectors"]["yandex_disk"], "online")

            import asyncio

            asyncio.run(scenario())

    def test_unconfigured_connectors_fail_without_network_access(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.dict(os.environ, {}, clear=True):
                settings = replace(
                    Settings.from_env(),
                    database_path=root / "assistant.sqlite3",
                    local_files_root=root / "aic-files",
                )
            app = create_app(settings, SQLiteStore(settings.database_path), self.FakeModel())

            async def scenario() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                        mail = await client.post("/v1/yandex/mail/search", json={"query": None})
                        disk = await client.post("/v1/yandex/disk/list", json={"path": "/"})
                        self.assertEqual(mail.status_code, 503)
                        self.assertEqual(disk.status_code, 503)
                        self.assertNotIn("password", mail.text.lower())
                        self.assertNotIn("password", disk.text.lower())

            import asyncio

            asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
