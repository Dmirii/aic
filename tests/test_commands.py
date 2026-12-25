from __future__ import annotations

import unittest

from app.commands import (
    CHANNEL_CHAT,
    CHANNEL_MAIL,
    CHANNEL_TELEGRAM,
    CommandRegistry,
    CommandSpec,
    default_registry,
    parse_command,
)


class ParseCommandTests(unittest.TestCase):
    def test_plain_text_is_not_a_command(self) -> None:
        self.assertIsNone(parse_command("привет"))
        self.assertIsNone(parse_command("вот путь /usr/bin"))

    def test_name_and_arguments(self) -> None:
        self.assertEqual(parse_command("/image ромашка"), ("image", "ромашка"))
        self.assertEqual(parse_command("  /help  "), ("help", ""))
        self.assertEqual(parse_command("/image   кот\nсиний"), ("image", "кот\nсиний"))

    def test_invalid_names_are_not_commands(self) -> None:
        self.assertIsNone(parse_command("/Image ромашка"))
        self.assertIsNone(parse_command("/1abc"))
        self.assertIsNone(parse_command("/"))


class CommandRegistryTests(unittest.TestCase):
    def test_default_commands_are_channel_scoped(self) -> None:
        registry = default_registry()
        self.assertTrue(registry.supports("image", CHANNEL_TELEGRAM))
        self.assertFalse(registry.supports("image", CHANNEL_CHAT))
        self.assertFalse(registry.supports("image", CHANNEL_MAIL))
        self.assertTrue(registry.supports("help", CHANNEL_MAIL))
        self.assertFalse(registry.supports("unknown", CHANNEL_TELEGRAM))

    def test_help_lists_only_commands_of_the_channel(self) -> None:
        registry = default_registry()
        telegram = registry.help_text(CHANNEL_TELEGRAM)
        chat = registry.help_text(CHANNEL_CHAT)
        self.assertIn("/image", telegram)
        self.assertIn("/help", telegram)
        self.assertNotIn("/image", chat)
        self.assertIn("/help", chat)

    def test_duplicate_and_unknown_channel_are_rejected(self) -> None:
        registry = CommandRegistry()
        registry.register(CommandSpec("ping", "проверка", frozenset({CHANNEL_CHAT})))
        with self.assertRaises(ValueError):
            registry.register(CommandSpec("ping", "другой", frozenset({CHANNEL_CHAT})))
        with self.assertRaises(ValueError):
            registry.register(CommandSpec("pong", "нет канала", frozenset({"sms"})))
        with self.assertRaises(ValueError):
            registry.register(CommandSpec("empty", "без каналов", frozenset()))


if __name__ == "__main__":
    unittest.main()
