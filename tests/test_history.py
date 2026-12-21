from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.channels import Channel
from app.database import SQLiteStore


class HistoryStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.path = self.root / "assistant.sqlite3"
        self.store = SQLiteStore(self.path)
        self.store.initialize()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_history_index_searches_all_owner_visible_conversation_channels(self) -> None:
        self.store.append_turn(
            Channel.LOCAL,
            "local-session",
            "What websites did you give me earlier?",
            "The two websites were time.is/gmt and timeanddate.com/time/gmt.",
        )
        self.store.append_turn(
            Channel.TELEGRAM,
            "tg-pseudonymous-contact",
            "Please remember the project deadline is Friday.",
            "Understood; the deadline is Friday.",
        )
        self.store.append_turn(
            Channel.MAILRU,
            "mail-pseudonymous-contact",
            "The invoice reference is INV-2048.",
            "I noted the invoice reference INV-2048.",
        )

        web_hits = self.store.search_history("which two websites did you give", limit=10)
        self.assertTrue(any("timeanddate.com" in item["content"] for item in web_hits))
        self.assertTrue(any(item["channel"] == "telegram" for item in self.store.search_history("deadline Friday")))
        self.assertTrue(any(item["channel"] == "mailru" for item in self.store.search_history("invoice reference")))
        self.assertEqual(self.store.search_history("deadline Friday", channel="local"), [])
        sessions = self.store.list_history_sessions(limit=20)
        self.assertEqual({row["channel"] for row in sessions}, {"local", "telegram", "mailru"})

    def test_history_session_pagination_is_stable_and_newest_messages_are_available(self) -> None:
        session_id = "local-session"
        for index in range(3):
            self.store.append_turn(Channel.LOCAL, session_id, f"user turn {index}", f"assistant turn {index}")

        first = self.store.list_history_messages("local", session_id, limit=3)
        self.assertTrue(first["has_more"])
        self.assertEqual([item["content"] for item in first["messages"]], ["assistant turn 1", "user turn 2", "assistant turn 2"])
        older = self.store.list_history_messages("local", session_id, before_id=first["before_id"], limit=3)
        self.assertFalse(older["has_more"])
        self.assertEqual([item["content"] for item in older["messages"]], ["user turn 0", "assistant turn 0", "user turn 1"])

    def test_active_only_delete_keeps_pre_delete_backup_then_backup_purge_scrubs_it(self) -> None:
        self.store.append_turn(
            Channel.LOCAL,
            "recall-session",
            "Earlier unique history phrase foxtrot-731.",
            "Saved reply phrase foxtrot-731.",
        )
        plan = {"target": "session", "channel": "local", "session_id": "recall-session"}
        preview = self.store.preview_history_deletion(plan)
        self.assertEqual(preview["messages"], 2)
        self.assertEqual(preview["sessions"], 1)
        self.assertEqual(preview["backups"], 0)

        active_only = self.store.apply_history_deletion(plan, purge_backups=False)
        self.assertEqual(active_only["messages_deleted"], 2)
        self.assertIsNotNone(active_only["backup_id"])
        self.assertEqual(self.store.message_count(Channel.LOCAL, "recall-session"), 0)
        self.assertEqual(self.store.search_history("foxtrot-731"), [])

        backup_path = self.store._backup_path(active_only["backup_id"])
        backup = sqlite3.connect(backup_path)
        try:
            self.assertEqual(backup.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2)
        finally:
            backup.close()

        purged = self.store.apply_history_deletion({"target": "all"}, purge_backups=True)
        self.assertIsNone(purged["backup_id"])
        self.assertEqual(purged["backups_scrubbed"], 1)
        self.assertEqual(purged["backups_failed"], 0)
        backup = sqlite3.connect(backup_path)
        try:
            self.assertEqual(backup.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
            check = backup.execute("PRAGMA quick_check").fetchone()[0]
            self.assertEqual(check, "ok")
        finally:
            backup.close()

    def test_session_delete_clears_pending_remote_reply_and_backup_scrub_clears_its_copy(self) -> None:
        self.store.begin_remote_inbound_event("telegram", "update-991", "tg-session-991")
        self.store.save_remote_inbound_reply(
            "telegram",
            "update-991",
            "Incoming remote message with violet-551 marker.",
            "Queued remote reply with violet-551 marker.",
        )
        plan = {"target": "session", "channel": "telegram", "session_id": "tg-session-991"}

        preview = self.store.preview_history_deletion(plan)
        self.assertEqual(preview["messages"], 2)
        self.assertEqual(preview["remote_pending_events"], 1)
        self.assertEqual(preview["remote_reply_texts"], 1)

        result = self.store.apply_history_deletion(plan, purge_backups=False)
        self.assertEqual(result["remote_events_cancelled"], 1)
        self.assertEqual(result["remote_reply_records_cleared"], 1)
        active_event = self.store.get_remote_inbound_event("telegram", "update-991")
        self.assertEqual(active_event["status"], "closed")
        self.assertIsNone(active_event["reply_text"])

        backup_path = self.store._backup_path(result["backup_id"])
        preview_all = self.store.preview_history_deletion({"target": "all"})
        self.assertEqual(preview_all["backup_remote_pending_events"], 1)
        self.assertEqual(preview_all["backup_remote_reply_texts"], 1)
        self.store.apply_history_deletion({"target": "all"}, purge_backups=True)
        backup = sqlite3.connect(backup_path)
        try:
            status, reply_text = backup.execute(
                "SELECT status, reply_text FROM remote_inbound_events WHERE channel = 'telegram' AND external_id = ?",
                ("update-991",),
            ).fetchone()
            self.assertEqual(status, "closed")
            self.assertIsNone(reply_text)
            self.assertEqual(backup.execute("PRAGMA quick_check").fetchone()[0], "ok")
        finally:
            backup.close()

    def test_deleting_active_session_cancels_processing_remote_event(self) -> None:
        self.store.begin_remote_inbound_event("mailru", "uid-18", "mailru-session-18")
        plan = {"target": "session", "channel": "mailru", "session_id": "mailru-session-18"}
        preview = self.store.preview_history_deletion(plan)
        self.assertEqual(preview["messages"], 0)
        self.assertEqual(preview["remote_pending_events"], 1)
        self.assertEqual(preview["remote_reply_texts"], 0)

        result = self.store.apply_history_deletion(plan)
        self.assertEqual(result["remote_events_cancelled"], 1)
        event = self.store.get_remote_inbound_event("mailru", "uid-18")
        self.assertEqual(event["status"], "closed")
        with self.assertRaises(ValueError):
            self.store.save_remote_inbound_reply("mailru", "uid-18", "incoming text", "late reply")

    def test_message_delete_updates_fts_index_and_preserves_other_turns(self) -> None:
        self.store.append_turn(Channel.LOCAL, "keep-session", "needle phrase first", "first answer")
        self.store.append_turn(Channel.LOCAL, "keep-session", "second user message", "second answer")
        hits = self.store.search_history("needle phrase")
        target_id = next(item["id"] for item in hits if item["role"] == "user")
        result = self.store.apply_history_deletion({"target": "messages", "message_ids": [target_id]})
        self.assertEqual(result["messages_deleted"], 1)
        self.assertEqual(self.store.search_history("needle phrase"), [])
        remaining = self.store.list_history_messages("local", "keep-session", limit=20)["messages"]
        self.assertEqual(len(remaining), 3)
        self.assertEqual(self.store.message_count(Channel.LOCAL, "keep-session"), 3)

    def test_message_delete_clears_matching_remote_reply_copy_only(self) -> None:
        self.store.begin_remote_inbound_event("telegram", "update-552", "tg-session-552")
        self.store.save_remote_inbound_reply(
            "telegram", "update-552", "Owner message marker indigo-552.", "AIC reply marker indigo-552."
        )
        reply = next(
            item for item in self.store.search_history("indigo-552")
            if item["role"] == "assistant"
        )
        plan = {"target": "messages", "message_ids": [reply["id"]]}
        preview = self.store.preview_history_deletion(plan)
        self.assertEqual(preview["remote_pending_events"], 1)
        self.assertEqual(preview["remote_reply_texts"], 1)

        result = self.store.apply_history_deletion(plan)
        self.assertEqual(result["messages_deleted"], 1)
        self.assertEqual(result["remote_reply_records_cleared"], 1)
        event = self.store.get_remote_inbound_event("telegram", "update-552")
        self.assertEqual(event["status"], "closed")
        self.assertIsNone(event["reply_text"])
        self.assertEqual(self.store.message_count(Channel.TELEGRAM, "tg-session-552"), 1)

    def test_history_delete_plan_and_search_queries_are_validated(self) -> None:
        with self.assertRaises(ValueError):
            self.store.search_history("!@#$")
        with self.assertRaises(ValueError):
            self.store.list_history_sessions(channel="xiaozhi")
        with self.assertRaises(ValueError):
            self.store.apply_history_deletion({"target": "messages", "message_ids": [0]})
        with self.assertRaises(ValueError):
            self.store.apply_history_deletion({"target": "session", "channel": "mailru", "session_id": ""})


if __name__ == "__main__":
    unittest.main()
