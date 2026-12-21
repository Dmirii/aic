from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import unittest
from uuid import uuid4

import httpx

from app.api import create_app
from app.channels import Channel
from app.database import SQLiteStore
from app.settings import Settings


class HistoryApiModel:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, str]]] = []

    def chat(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        return "Ответ с использованием только приложенного локального контекста."

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        return None


class HistoryApiTests(unittest.TestCase):
    def _make_app(self, root: Path, store: SQLiteStore, model: HistoryApiModel):
        settings = replace(
            Settings.from_env(),
            database_path=root / "assistant.sqlite3",
            local_files_root=root / "data" / "aic-files",
            search_provider_id="disabled",
        )
        return create_app(settings, store, model)

    def test_archive_api_lists_searches_views_and_recall_sources(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = SQLiteStore(root / "assistant.sqlite3")
            store.initialize()
            store.append_turn(Channel.LOCAL, str(uuid4()), "Local message about quartz-marker.", "Local reply.")
            store.append_turn(
                Channel.TELEGRAM,
                "tg-pseudonymous-session",
                "Please remember the phrase quartz-marker for the draft.",
                "I noted quartz-marker in this Telegram chat.",
            )
            store.append_turn(Channel.XIAOZHI, "excluded-session", "quartz-marker should not appear", "Excluded channel.")
            model = HistoryApiModel()
            app = self._make_app(root, store, model)

            async def scenario() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                        sessions = await client.get("/v1/history/sessions")
                        self.assertEqual(sessions.status_code, 200)
                        self.assertEqual({item["channel"] for item in sessions.json()["sessions"]}, {"local", "telegram"})
                        self.assertNotIn("xiaozhi", {item["channel"] for item in sessions.json()["sessions"]})

                        hits = await client.get("/v1/history/search", params={"q": "quartz marker"})
                        self.assertEqual(hits.status_code, 200)
                        self.assertTrue(any(item["channel"] == "telegram" for item in hits.json()["hits"]))
                        self.assertNotIn("content", hits.json()["hits"][0])

                        telegram_session = next(item for item in sessions.json()["sessions"] if item["channel"] == "telegram")
                        messages = await client.get(
                            "/v1/history/messages",
                            params={"channel": "telegram", "session_id": telegram_session["session_id"], "limit": 10},
                        )
                        self.assertEqual(messages.status_code, 200)
                        self.assertEqual(len(messages.json()["messages"]), 2)
                        self.assertIn("quartz-marker", messages.json()["messages"][0]["content"])

                        recall = await client.post(
                            "/v1/chat",
                            json={
                                "session_id": str(uuid4()),
                                "message": "Что ты раньше говорил про фразу quartz-marker?",
                            },
                        )
                        self.assertEqual(recall.status_code, 200)
                        self.assertEqual(recall.json()["history_status"], "found")
                        self.assertTrue(any(item["channel"] == "telegram" for item in recall.json()["history_sources"]))
                        self.assertIn("quartz-marker", model.calls[-1][0]["content"])

                        denied = await client.get(
                            "/v1/history/messages", params={"channel": "xiaozhi", "session_id": "excluded-session"}
                        )
                        self.assertEqual(denied.status_code, 422)

                        status = await client.get("/v1/status")
                        self.assertEqual(status.status_code, 200)
                        self.assertNotIn("name", status.json()["model"])
                        self.assertNotIn("configured_model", str(status.json()))
                        ready = await client.get("/health/ready")
                        self.assertEqual(ready.json(), {"status": "ready"})

            asyncio.run(scenario())

    def test_active_delete_and_backup_scrub_require_separate_confirmations(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = SQLiteStore(root / "assistant.sqlite3")
            store.initialize()
            session_id = str(uuid4())
            store.append_turn(Channel.LOCAL, session_id, "Delete-only-active marker amber-992.", "Saved reply amber-992.")
            model = HistoryApiModel()
            app = self._make_app(root, store, model)

            async def scenario() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                        plan = {"target": "session", "channel": "local", "session_id": session_id}
                        active_preview = await client.post(
                            "/v1/history/deletion/preview", json={"plan": plan, "purge_backups": False}
                        )
                        self.assertEqual(active_preview.status_code, 200)
                        counts = active_preview.json()["would_delete"]
                        self.assertEqual(counts["messages"], 2)
                        self.assertEqual(counts["backups"], 0)

                        active_delete = await client.post(
                            "/v1/history/deletion/apply",
                            json={"preview_id": active_preview.json()["preview_id"], "confirm_active": True},
                        )
                        self.assertEqual(active_delete.status_code, 200)
                        self.assertEqual(active_delete.json()["messages_deleted"], 2)
                        self.assertIsNotNone(active_delete.json()["backup_id"])
                        self.assertFalse(active_delete.json()["secure_physical_erasure_guaranteed"])
                        backup_path = store._backup_path(active_delete.json()["backup_id"])
                        backup = sqlite3.connect(backup_path)
                        try:
                            self.assertEqual(backup.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2)
                        finally:
                            backup.close()
                        self.assertEqual(store.message_count(Channel.LOCAL, session_id), 0)

                        all_plan = {"target": "all"}
                        backup_preview = await client.post(
                            "/v1/history/deletion/preview", json={"plan": all_plan, "purge_backups": True}
                        )
                        self.assertEqual(backup_preview.status_code, 200)
                        self.assertEqual(backup_preview.json()["would_delete"]["backups"], 1)
                        self.assertEqual(backup_preview.json()["would_delete"]["backup_messages"], 2)
                        missing_second_confirm = await client.post(
                            "/v1/history/deletion/apply",
                            json={"preview_id": backup_preview.json()["preview_id"], "confirm_active": True},
                        )
                        self.assertEqual(missing_second_confirm.status_code, 422)

                        backup_preview = await client.post(
                            "/v1/history/deletion/preview", json={"plan": all_plan, "purge_backups": True}
                        )
                        purge = await client.post(
                            "/v1/history/deletion/apply",
                            json={
                                "preview_id": backup_preview.json()["preview_id"],
                                "confirm_active": True,
                                "confirm_backups": True,
                            },
                        )
                        self.assertEqual(purge.status_code, 200)
                        self.assertEqual(purge.json()["backups_scrubbed"], 1)
                        self.assertEqual(purge.json()["backups_failed"], 0)
                        self.assertFalse(purge.json()["secure_physical_erasure_guaranteed"])
                        backup = sqlite3.connect(backup_path)
                        try:
                            self.assertEqual(backup.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
                            self.assertEqual(backup.execute("PRAGMA quick_check").fetchone()[0], "ok")
                        finally:
                            backup.close()

            asyncio.run(scenario())

    def test_archive_delete_preview_reports_and_clears_pending_remote_reply_copy(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = SQLiteStore(root / "assistant.sqlite3")
            store.initialize()
            store.begin_remote_inbound_event("telegram", "api-update-77", "api-tg-session-77")
            store.save_remote_inbound_reply(
                "telegram", "api-update-77", "Incoming API-test message.", "Queued API-test reply copy."
            )
            app = self._make_app(root, store, HistoryApiModel())

            async def scenario() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                        plan = {"target": "session", "channel": "telegram", "session_id": "api-tg-session-77"}
                        preview = await client.post(
                            "/v1/history/deletion/preview", json={"plan": plan, "purge_backups": False}
                        )
                        self.assertEqual(preview.status_code, 200)
                        self.assertEqual(preview.json()["would_delete"]["remote_pending_events"], 1)
                        self.assertEqual(preview.json()["would_delete"]["remote_reply_texts"], 1)
                        self.assertTrue(any("reply_text" in warning for warning in preview.json()["warnings"]))

                        applied = await client.post(
                            "/v1/history/deletion/apply",
                            json={"preview_id": preview.json()["preview_id"], "confirm_active": True},
                        )
                        self.assertEqual(applied.status_code, 200)
                        self.assertEqual(applied.json()["remote_events_cancelled"], 1)
                        self.assertEqual(applied.json()["remote_reply_records_cleared"], 1)
                        event = store.get_remote_inbound_event("telegram", "api-update-77")
                        self.assertEqual(event["status"], "closed")
                        self.assertIsNone(event["reply_text"])

            asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
