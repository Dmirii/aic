from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

from app.database import SQLiteStore
from app.search_provider import ImageResult, SearchUnavailable, SearXNGSearchProvider, _is_public_https_url
from app.settings import Settings
from app.telegram_adapter import TelegramBotAdapter

TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdef"
USER_ID = 42


class ImageUrlValidationTests(unittest.TestCase):
    def test_only_public_https_urls_are_accepted(self) -> None:
        self.assertTrue(_is_public_https_url("https://img.example.org/flower.jpg"))
        self.assertFalse(_is_public_https_url("http://img.example.org/flower.jpg"))
        self.assertFalse(_is_public_https_url("https://localhost/flower.jpg"))
        self.assertFalse(_is_public_https_url("https://127.0.0.1/flower.jpg"))
        self.assertFalse(_is_public_https_url("https://[::1]/flower.jpg"))
        self.assertFalse(_is_public_https_url("https://intranet.local/flower.jpg"))
        self.assertFalse(_is_public_https_url("https://img.example.org/a b.jpg"))
        self.assertFalse(_is_public_https_url(None))


class SearXNGImageSearchTests(unittest.TestCase):
    def test_images_category_is_requested_and_unsafe_urls_are_dropped(self) -> None:
        seen_forms: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_forms.append(request.content.decode())
            payload = {
                "results": [
                    {"title": "Ромашка", "url": "https://site.example/page", "img_src": "https://img.example/a.jpg"},
                    {"title": "http", "url": "https://site.example/p", "img_src": "http://img.example/b.jpg"},
                    {"title": "ip", "url": "https://site.example/p", "img_src": "https://10.0.0.5/c.jpg"},
                    {"title": "dup", "url": "https://site.example/p", "img_src": "https://img.example/a.jpg"},
                    {"title": "Ромашка 2", "url": "https://site.example/q", "img_src": "https://img.example/d.png"},
                ]
            }
            return httpx.Response(200, json=payload, headers={"content-type": "application/json"})

        provider = SearXNGSearchProvider(transport=httpx.MockTransport(handler))
        images = provider.search_images("ромашка", max_results=5)
        self.assertIn("categories=images", seen_forms[0])
        self.assertEqual([image.image_url for image in images], ["https://img.example/a.jpg", "https://img.example/d.png"])
        self.assertIsInstance(images[0], ImageResult)

    def test_engine_failure_is_unavailable_not_empty(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            payload = {"results": [], "unresponsive_engines": [["duckduckgo", "SuspendedAccessDenied"]]}
            return httpx.Response(200, json=payload, headers={"content-type": "application/json"})

        provider = SearXNGSearchProvider(transport=httpx.MockTransport(handler))
        with self.assertRaises(SearchUnavailable):
            provider.search_images("ромашка", max_results=3)

    def test_unreachable_service_is_reported_as_unavailable(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline")

        provider = SearXNGSearchProvider(transport=httpx.MockTransport(handler))
        with self.assertRaises(SearchUnavailable):
            provider.search_images("ромашка", max_results=3)


class TelegramImageCommandTests(unittest.TestCase):
    def _adapter(self, tmp: str, search_result: tuple[ImageResult, ...] | Exception, photo_ok: bool = True):
        base = Settings.from_env()
        settings = dataclasses.replace(
            base,
            database_path=Path(tmp) / "aic.sqlite3",
            telegram_bot_token=TOKEN,
            telegram_allowed_user_ids=frozenset({USER_ID}),
        )
        store = SQLiteStore(settings.database_path)
        store.initialize()
        calls: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            body = json.loads(request.content)
            calls.append((method, body))
            if method == "sendPhoto" and not photo_ok:
                return httpx.Response(400, json={"ok": False, "description": "wrong file identifier"})
            return httpx.Response(200, json={"ok": True, "result": {}})

        def image_search(query: str, count: int):
            if isinstance(search_result, Exception):
                raise search_result
            return search_result

        adapter = TelegramBotAdapter(
            settings,
            store,
            processor=None,  # not used by the image command
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            image_search=image_search,
        )
        return adapter, store, calls

    @staticmethod
    def _update(text: str) -> dict:
        return {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "from": {"id": USER_ID, "is_bot": False},
                "chat": {"id": USER_ID, "type": "private"},
                "date": 1798102410,
                "text": text,
            },
        }

    def _images(self, count: int) -> tuple[ImageResult, ...]:
        return tuple(
            ImageResult(title=f"Фото {i}", page_url="https://site.example/p", image_url=f"https://img.example/{i}.jpg")
            for i in range(count)
        )

    def test_sends_up_to_three_photos_and_records_each_sent_photo(self) -> None:
        with TemporaryDirectory() as tmp:
            adapter, store, calls = self._adapter(tmp, self._images(5))
            asyncio.run(adapter._process_update(self._update("/image ромашка")))
            photos = [body for method, body in calls if method == "sendPhoto"]
            self.assertEqual(len(photos), 3)
            self.assertEqual(photos[0]["photo"], "https://img.example/0.jpg")
            self.assertIn("https://site.example/p", photos[0]["caption"])
            since = "2000-01-01T00:00:00+00:00"
            from app.channels import Channel

            self.assertEqual(store.count_outcome_events_since("telegram_photo", Channel.TELEGRAM, "sent", since), 3)

    def test_daily_limit_blocks_further_photos(self) -> None:
        with TemporaryDirectory() as tmp:
            adapter, store, calls = self._adapter(tmp, self._images(5))
            from app.channels import Channel

            for _ in range(Settings.from_env().image_daily_limit):
                store.record_event("telegram_photo", Channel.TELEGRAM, "x", "sent")
            asyncio.run(adapter._process_update(self._update("/image ромашка")))
            self.assertFalse(any(method == "sendPhoto" for method, _ in calls))
            texts = [body["text"] for method, body in calls if method == "sendMessage"]
            self.assertTrue(any("Лимит картинок" in text for text in texts))

    def test_failed_telegram_upload_is_not_counted_as_sent(self) -> None:
        with TemporaryDirectory() as tmp:
            adapter, store, calls = self._adapter(tmp, self._images(3), photo_ok=False)
            asyncio.run(adapter._process_update(self._update("/image ромашка")))
            from app.channels import Channel

            self.assertEqual(store.count_outcome_events_since("telegram_photo", Channel.TELEGRAM, "sent", "2000-01-01T00:00:00+00:00"), 0)
            texts = [body["text"] for method, body in calls if method == "sendMessage"]
            self.assertTrue(any("Не удалось отправить картинки" in text for text in texts))

    def test_search_unavailable_is_reported_without_photos(self) -> None:
        with TemporaryDirectory() as tmp:
            adapter, _, calls = self._adapter(tmp, SearchUnavailable("down"))
            asyncio.run(adapter._process_update(self._update("/image ромашка")))
            self.assertFalse(any(method == "sendPhoto" for method, _ in calls))
            texts = [body["text"] for method, body in calls if method == "sendMessage"]
            self.assertTrue(any("недоступен" in text for text in texts))

    def test_empty_query_asks_for_one(self) -> None:
        with TemporaryDirectory() as tmp:
            adapter, _, calls = self._adapter(tmp, self._images(1))
            asyncio.run(adapter._process_update(self._update("/image")))
            texts = [body["text"] for method, body in calls if method == "sendMessage"]
            self.assertTrue(any("Напишите запрос" in text for text in texts))


class ImageLimitSettingsTests(unittest.TestCase):
    def test_limits_are_read_from_env_with_defaults(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AIC_IMAGE_DAILY_LIMIT", None)
            os.environ.pop("AIC_IMAGE_PER_COMMAND", None)
            settings = Settings.from_env()
            self.assertEqual((settings.image_daily_limit, settings.image_per_command), (5, 3))
        with mock.patch.dict(os.environ, {"AIC_IMAGE_DAILY_LIMIT": "12", "AIC_IMAGE_PER_COMMAND": "2"}, clear=False):
            settings = Settings.from_env()
            self.assertEqual((settings.image_daily_limit, settings.image_per_command), (12, 2))

    def test_invalid_limits_are_rejected(self) -> None:
        for name, value in (("AIC_IMAGE_DAILY_LIMIT", "0"), ("AIC_IMAGE_DAILY_LIMIT", "51"),
                            ("AIC_IMAGE_PER_COMMAND", "6"), ("AIC_IMAGE_PER_COMMAND", "много")):
            with self.subTest(name=name, value=value), mock.patch.dict(os.environ, {name: value}, clear=False):
                with self.assertRaises(ValueError):
                    Settings.from_env()


if __name__ == "__main__":
    unittest.main()
