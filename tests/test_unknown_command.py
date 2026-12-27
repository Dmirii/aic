import unittest

from app.commands import (
    CHANNEL_CHAT,
    CHANNEL_MAIL,
    CHANNEL_TELEGRAM,
    UNKNOWN_COMMAND_REPLY,
    build_router,
)


class UnknownCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = build_router(None, None)

    def test_unknown_command_gets_fixed_answer_on_every_channel(self) -> None:
        for channel in (CHANNEL_CHAT, CHANNEL_TELEGRAM, CHANNEL_MAIL):
            with self.subTest(channel=channel):
                self.assertEqual(self.router.execute("/nosuchcommand", channel), UNKNOWN_COMMAND_REPLY)
                self.assertEqual(self.router.execute("/nosuch arg text", channel), UNKNOWN_COMMAND_REPLY)

    def test_known_command_is_not_treated_as_unknown(self) -> None:
        self.assertIn("/help", self.router.execute("/help", CHANNEL_CHAT))

    def test_ordinary_text_is_not_a_command(self) -> None:
        self.assertIsNone(self.router.execute("привет, как дела?", CHANNEL_CHAT))
        self.assertIsNone(self.router.execute("/Nope", CHANNEL_CHAT))

    def test_image_stays_telegram_only_and_is_not_unknown(self) -> None:
        # /image has no global handler: the Telegram adapter keeps its own path.
        self.assertIsNone(self.router.execute("/image кот", CHANNEL_TELEGRAM))


if __name__ == "__main__":
    unittest.main()
