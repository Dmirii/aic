from __future__ import annotations

import dataclasses
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from app.commands import CHANNEL_CHAT, CHANNEL_MAIL, CHANNEL_TELEGRAM, build_router
from app.database import SQLiteStore
from app.image_command import image_text_reply, lookup_images
from app.search_provider import ImageResult, SearchUnavailable
from app.settings import Settings


def _images(count: int) -> tuple[ImageResult, ...]:
    return tuple(
        ImageResult(title=f"Ромашка {i}", page_url=f"https://example.org/p{i}", image_url=f"https://example.org/i{i}.jpg")
        for i in range(count)
    )


class GlobalImageCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        root = Path(self._tmp.name)
        base = Settings.from_env()
        self.settings = dataclasses.replace(
            base,
            database_path=root / "assistant.sqlite3",
            image_daily_limit=5,
            image_per_command=3,
        )
        self.store = SQLiteStore(self.settings.database_path)
        self.store.initialize()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_chat_and_mail_get_links_from_the_shared_lookup(self) -> None:
        for channel in (CHANNEL_CHAT, CHANNEL_MAIL):
            with self.subTest(channel=channel):
                reply = image_text_reply(self.store, self.settings, lambda q, n: _images(5), "ромашка", channel)
                self.assertIn("https://example.org/i0.jpg", reply)
                self.assertIn("https://example.org/p2", reply)
                self.assertEqual(reply.count("картинка:"), 3)

    def test_router_runs_image_for_chat_and_mail_but_leaves_telegram_to_its_adapter(self) -> None:
        router = build_router(
            None,
            None,
            lambda channel, query: image_text_reply(self.store, self.settings, lambda q, n: _images(3), query, channel),
        )
        self.assertIn("картинка:", router.execute("/image ромашка", CHANNEL_CHAT))
        self.assertIn("картинка:", router.execute("/image ромашка", CHANNEL_MAIL))
        self.assertIsNone(router.execute("/image ромашка", CHANNEL_TELEGRAM))

    def test_empty_query_and_missing_search_are_clear_messages(self) -> None:
        self.assertIn("Напишите запрос", image_text_reply(self.store, self.settings, None, "", CHANNEL_CHAT))
        self.assertIn("выключен", image_text_reply(self.store, self.settings, None, "кот", CHANNEL_CHAT))

    def test_search_failure_is_reported_without_links(self) -> None:
        def broken(query: str, count: int) -> tuple[ImageResult, ...]:
            raise SearchUnavailable("down")

        reply = image_text_reply(self.store, self.settings, broken, "кот", CHANNEL_CHAT)
        self.assertEqual(reply, "Поиск картинок сейчас недоступен.")

    def test_daily_quota_is_shared_per_channel_and_counts_sent_links(self) -> None:
        image_text_reply(self.store, self.settings, lambda q, n: _images(5), "кот", CHANNEL_CHAT)
        image_text_reply(self.store, self.settings, lambda q, n: _images(5), "кот", CHANNEL_CHAT)
        third = image_text_reply(self.store, self.settings, lambda q, n: _images(5), "кот", CHANNEL_CHAT)
        self.assertIn("Лимит картинок", third)
        # Mail has its own counter, so it is not blocked by chat usage.
        self.assertIn("картинка:", image_text_reply(self.store, self.settings, lambda q, n: _images(5), "кот", CHANNEL_MAIL))

    def test_lookup_reports_target_size(self) -> None:
        lookup = lookup_images(self.store, self.settings, lambda q, n: _images(5), "кот", CHANNEL_CHAT)
        self.assertIsNone(lookup.error)
        self.assertEqual(lookup.target, 3)


if __name__ == "__main__":
    unittest.main()
