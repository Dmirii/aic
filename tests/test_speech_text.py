from __future__ import annotations

import unittest

from app.tts import speech_text


class SpeechTextTests(unittest.TestCase):
    def test_emoji_are_removed_and_words_kept(self) -> None:
        self.assertEqual(speech_text("Привет 😀 как дела?"), "Привет как дела?")

    def test_emoji_modifiers_joiners_and_keycaps_are_removed(self) -> None:
        self.assertEqual(speech_text("Готово 👍🏽 и 👨‍👩‍👧"), "Готово и")
        self.assertEqual(speech_text("Шаг 1️⃣ готов"), "Шаг 1 готов")

    def test_common_symbols_are_kept(self) -> None:
        self.assertEqual(speech_text("Сумма 5 ₽ & 10% © 2026"), "Сумма 5 ₽ & 10% © 2026")

    def test_emoji_only_text_becomes_empty(self) -> None:
        self.assertEqual(speech_text("   😀 🎉   "), "")

    def test_newlines_are_preserved(self) -> None:
        self.assertEqual(speech_text("Первая 😀  строка\nВторая ✅"), "Первая строка\nВторая")

    def test_markdown_markers_are_not_spoken(self) -> None:
        self.assertEqual(speech_text("**Важно**: *курсив* и `код`"), "Важно: курсив и код")
        self.assertEqual(speech_text("## Заголовок\nТекст"), "Заголовок\nТекст")

    def test_non_string_passes_through(self) -> None:
        self.assertIsNone(speech_text(None))


if __name__ == "__main__":
    unittest.main()
