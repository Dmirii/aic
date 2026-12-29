"""`/mailru <фраза>`: owner's read-only search of recent mail (owner decision 2026-12-29).

- only the owner can run it, and only in the local chat (Telegram and mail do not get it);
- an empty or too long phrase is refused before any mailbox access;
- the reply lists date, subject and a short excerpt; the mailbox text is not sent to a model;
- when Mail.ru is off or fails, the reply says so and does not show details.
"""

from __future__ import annotations

import unittest

from app.commands import CHANNEL_CHAT, CHANNEL_MAIL, CHANNEL_TELEGRAM, build_router
from app.mailru_command import mail_search_reply


class MailruCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.queries: list[str] = []
        self.results: list[dict[str, str]] = [
            {"date": "Mon, 28 Dec 2026 10:00:00 +0300", "subject": "Оплата", "text": "Счёт  оплатить\nдо пятницы"}
        ]
        self.broken = False

        def search(query: str) -> list[dict[str, str]]:
            self.queries.append(query)
            if self.broken:
                raise RuntimeError("IMAP login failed for secret@example.ru")
            return self.results

        # The same handler the application wires in api.py.
        self.router = build_router(None, None, mail_handler=lambda args: mail_search_reply(args, search))

    def test_owner_in_local_chat_gets_the_read_only_result(self) -> None:
        reply = self.router.execute("/mailru оплата", CHANNEL_CHAT, is_owner=True)
        self.assertIn("Найдено в почте (только чтение)", reply)
        self.assertIn("Оплата", reply)
        self.assertIn("Счёт оплатить до пятницы", reply)
        self.assertEqual(self.queries, ["оплата"])

    def test_other_channels_do_not_get_it(self) -> None:
        # The local chat is the owner's own screen, so owner-only commands run there.
        # Telegram and mail have no /mailru at all, even for the owner.
        for channel in (CHANNEL_TELEGRAM, CHANNEL_MAIL):
            self.router.execute("/mailru оплата", channel, is_owner=True)
        self.assertEqual(self.queries, [])
        self.assertEqual(len(self.queries), 0)

    def test_empty_phrase_is_refused_without_a_search(self) -> None:
        self.router.execute("/mailru", CHANNEL_CHAT, is_owner=True)
        self.assertEqual(self.queries, [])

    def test_no_match_and_failure_are_plain_messages(self) -> None:
        self.results = []
        self.assertIn("ничего не найдено", self.router.execute("/mailru счёт", CHANNEL_CHAT, is_owner=True))
        self.broken = True
        reply = self.router.execute("/mailru счёт", CHANNEL_CHAT, is_owner=True)
        self.assertIn("временно недоступен", reply)
        self.assertNotIn("@", reply)
        self.assertNotIn("IMAP", reply)

    def test_phrase_limit_is_checked_before_the_mailbox(self) -> None:
        reply = self.router.execute("/mailru " + "а" * 121, CHANNEL_CHAT, is_owner=True)
        self.assertIn("от 1 до 120", reply)
        self.assertEqual(self.queries, [])


if __name__ == "__main__":
    unittest.main()
