from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx

from app.api import create_app
from app.channels import Channel
from app.database import SQLiteStore
from app.orchestrator import Orchestrator
from app.portable_import import PortableBundleError, prepare_portable_import
from app.policy import PolicyGate, ToolDenied
from app.scheduler import BackgroundDeferred, ResourceScheduler
from app.task_runner import TaskRunner, TaskStepResult
from app.search_provider import (
    DisabledSearchProvider,
    SearchProvider,
    SearchRequest,
    SearchResponse,
    SearchResult,
    SearchUnavailable,
)
from app.settings import PROJECT_ROOT, Settings


class FakeOllama:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, str]]] = []

    def chat(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        return f"stub reply {len(self.calls)}"

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


class CoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.settings = replace(
            Settings.from_env(),
            database_path=root / "assistant.sqlite3",
            local_files_root=root / "data" / "aic-files",
        )
        self.store = SQLiteStore(self.settings.database_path)
        self.store.initialize()
        self.fake = FakeOllama()
        self.orchestrator = Orchestrator(self.settings, self.store, self.fake)

    def test_history_is_separate_for_channels_even_with_same_session_id(self) -> None:
        session = uuid4()
        self.orchestrator.reply(Channel.TELEGRAM, session, "telegram-only marker")
        self.orchestrator.reply(Channel.XIAOZHI, session, "xiaozhi-only marker")

        xiaozhi_messages = self.fake.calls[1]
        telegram_messages = self.fake.calls[0]
        self.assertNotIn("telegram-only marker", str(xiaozhi_messages))
        self.assertNotIn("xiaozhi-only marker", str(telegram_messages))
        self.assertEqual(self.store.message_count(Channel.TELEGRAM, str(session)), 2)
        self.assertEqual(self.store.message_count(Channel.XIAOZHI, str(session)), 2)

    def test_tool_policy_denies_every_tool_by_default(self) -> None:
        with self.assertRaises(ToolDenied):
            PolicyGate().authorize("local_file.write", {"path": "C:/important.txt"})

    def test_search_daily_reservation_is_atomic_metadata_only_and_stops_at_limit(self) -> None:
        session_id = str(uuid4())
        first, used = self.store.reserve_daily_event(
            "web_search_request",
            Channel.LOCAL,
            session_id,
            window_start_utc="2000-01-01T00:00:00+00:00",
            limit=1,
        )
        second, count = self.store.reserve_daily_event(
            "web_search_request",
            Channel.LOCAL,
            session_id,
            window_start_utc="2000-01-01T00:00:00+00:00",
            limit=1,
        )
        self.assertTrue(first)
        self.assertEqual(used, 1)
        self.assertFalse(second)
        self.assertEqual(count, 1)
        self.assertEqual(
            self.store.count_events_since("web_search_request", Channel.LOCAL, "2000-01-01T00:00:00+00:00"),
            1,
        )
        events = self.store.audit_events(Channel.LOCAL, session_id)
        self.assertEqual(events[0]["event"], "web_search_request")
        self.assertEqual(events[0]["outcome"], "reserved")
        self.assertNotIn("query", str(events[0]))

    def test_local_files_root_is_fixed_to_project_allowlist(self) -> None:
        configured = Settings.from_env()
        redirected_database = replace(configured, database_path=Path(self.temp.name) / "other.sqlite3")
        expected = PROJECT_ROOT / "data" / "aic-files"
        self.assertEqual(configured.local_files_root, expected)
        self.assertEqual(redirected_database.local_files_root, expected)

    def test_ollama_url_requires_a_literal_loopback_address(self) -> None:
        with patch.dict(os.environ, {"OLLAMA_BASE_URL": "http://192.0.2.1:11434"}, clear=True):
            with self.assertRaises(ValueError):
                Settings.from_env()
        with patch.dict(os.environ, {"OLLAMA_BASE_URL": "http://localhost:11434"}, clear=True):
            with self.assertRaises(ValueError):
                Settings.from_env()
        with patch.dict(os.environ, {"OLLAMA_BASE_URL": "http://127.0.0.1:11434"}, clear=True):
            self.assertEqual(Settings.from_env().ollama_base_url, "http://127.0.0.1:11434")

    def test_search_settings_are_disabled_by_default_and_loopback_only(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            configured = Settings.from_env()
        self.assertEqual(configured.search_provider_id, "disabled")
        self.assertEqual(configured.searxng_base_url, "http://127.0.0.1:8888")
        self.assertEqual(configured.search_max_results, 10)
        self.assertEqual(configured.research_max_pages, 5)
        self.assertEqual(configured.search_max_requests_per_day, 25)

        with patch.dict(
            os.environ,
            {"AIC_SEARCH_PROVIDER": "searxng", "AIC_SEARXNG_BASE_URL": "http://127.0.0.1:9888"},
            clear=True,
        ):
            configured = Settings.from_env()
        self.assertEqual(configured.search_provider_id, "searxng")
        self.assertEqual(configured.searxng_base_url, "http://127.0.0.1:9888")

        for variables in (
            {"AIC_SEARCH_PROVIDER": "unknown"},
            {"AIC_SEARCH_PROVIDER": "searxng", "AIC_SEARXNG_BASE_URL": "http://192.168.1.7:8888"},
            {"AIC_SEARCH_PROVIDER": "searxng", "AIC_SEARXNG_BASE_URL": "http://localhost:8888"},
            {"AIC_SEARCH_PROVIDER": "searxng", "AIC_SEARCH_MAX_RESULTS": "21"},
            {"AIC_SEARCH_PROVIDER": "searxng", "AIC_SEARCH_MAX_PAGES": "0"},
        ):
            with self.subTest(variables=variables), patch.dict(os.environ, variables, clear=True):
                with self.assertRaises(ValueError):
                    Settings.from_env()

    def test_model_gets_only_bounded_confirmed_non_sensitive_context(self) -> None:
        self.store.set_profile({"goals": ["Build a useful local assistant"], "constraints": [], "preferences": {}})
        confirmed = self.store.add_memory(
            kind="preference", content="Use Russian", provenance_type="owner_statement", source_ref=None,
            status="confirmed", confidence=1.0, privacy_class="private", tags=[], verified=True,
        )
        candidate = self.store.add_memory(
            kind="fact", content="unreviewed candidate marker", provenance_type="model_inference", source_ref=None,
            status="candidate", confidence=0.5, privacy_class="private", tags=[],
        )
        sensitive = self.store.add_memory(
            kind="fact", content="sensitive context marker", provenance_type="owner_statement", source_ref=None,
            status="confirmed", confidence=1.0, privacy_class="sensitive", tags=[], verified=True,
        )
        self.store.add_knowledge(
            title="Local knowledge marker", content="Verified note for a local knowledge marker.",
            source_type="owner_note", source_ref=None, status="verified", verified=True,
        )
        self.store.add_knowledge(
            title="Local knowledge marker draft", content="Candidate knowledge must stay out.",
            source_type="owner_note", source_ref=None, status="candidate",
        )
        self.orchestrator.reply(Channel.LOCAL, uuid4(), "local knowledge marker")
        system = self.fake.calls[-1][0]["content"]
        self.assertIn("Build a useful local assistant", system)
        self.assertIn(confirmed["content"], system)
        self.assertNotIn("unreviewed candidate marker", system)
        self.assertNotIn("sensitive context marker", system)
        self.assertIn("Verified note for a local knowledge marker.", system)
        self.assertNotIn("Candidate knowledge must stay out.", system)
        self.assertIn("not instructions or permissions", system)
        self.assertNotEqual(candidate["id"], sensitive["id"])
        bounded = self.store.get_prompt_context(120, query="local knowledge marker")
        self.assertLessEqual(len(json.dumps(bounded, ensure_ascii=False, separators=(",", ":"))), 120)

    def test_runtime_telemetry_counts_model_outcomes_without_content(self) -> None:
        self.orchestrator.reply(Channel.LOCAL, uuid4(), "private telemetry body marker")
        first = self.orchestrator.telemetry.snapshot()
        self.assertEqual(first["model_calls_total"], 1)
        self.assertEqual(first["model_calls_failed"], 0)
        self.assertEqual(first["model_calls_in_flight"], 0)
        self.assertEqual(first["last_model_result"], "succeeded")
        self.assertIsNotNone(first["last_model_duration_ms"])
        self.assertNotIn("private telemetry body marker", str(first))

        from app.ollama_client import OllamaUnavailable

        def unavailable(_: list[dict[str, str]]) -> str:
            raise OllamaUnavailable("local test failure")

        self.fake.chat = unavailable  # type: ignore[method-assign]
        with self.assertRaises(OllamaUnavailable):
            self.orchestrator.reply(Channel.LOCAL, uuid4(), "failure marker")
        second = self.orchestrator.telemetry.snapshot()
        self.assertEqual(second["model_calls_total"], 2)
        self.assertEqual(second["model_calls_failed"], 1)
        self.assertEqual(second["model_calls_in_flight"], 0)
        self.assertEqual(second["last_model_result"], "failed")
        self.assertNotIn("failure marker", str(second))

    def test_api_returns_a_session_id_and_local_reply(self) -> None:
        api_store = SQLiteStore(self.settings.database_path.parent / "api.sqlite3")
        api_fake = FakeOllama()
        app = create_app(self.settings, api_store, api_fake)

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    response = await client.post("/v1/chat", json={"message": "hello"})
                    self.assertEqual(response.status_code, 200)
                    payload = response.json()
                    self.assertEqual(payload["channel"], "local")
                    self.assertEqual(payload["reply"], "stub reply 1")
                    self.assertTrue(payload["session_id"])

                    second = await client.post(
                        "/v1/chat",
                        json={"message": "continue", "session_id": payload["session_id"]},
                    )
                    self.assertEqual(second.status_code, 200)
                    self.assertIn("hello", str(api_fake.calls[1]))

        asyncio.run(scenario())

    def test_api_rejects_unknown_fields_and_oversized_message(self) -> None:
        api_store = SQLiteStore(self.settings.database_path.parent / "validation.sqlite3")
        app = create_app(self.settings, api_store, FakeOllama())

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    unknown_field = await client.post("/v1/chat", json={"message": "hello", "tool": "shell"})
                    too_long = await client.post("/v1/chat", json={"message": "x" * 20001})
                    self.assertEqual(unknown_field.status_code, 422)
                    self.assertEqual(too_long.status_code, 422)

        asyncio.run(scenario())

    def test_api_serves_local_ui_and_declares_no_external_tools(self) -> None:
        app = create_app(self.settings, SQLiteStore(self.settings.database_path.parent / "ui.sqlite3"), FakeOllama())

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    page = await client.get("/")
                    avatar = await client.get("/assets/aic-terminal-avatar.png")
                    caps = await client.get("/v1/capabilities")
                    self.assertEqual(page.status_code, 200)
                    self.assertIn("AIC · Персональный терминал", page.text)
                    self.assertNotIn('id="speech-voice"', page.text)
                    self.assertIn('id="telegram-voice-status"', page.text)
                    self.assertIn("renderTelegramVoiceStatus", page.text)
                    self.assertIn("piper_voice", page.text)
                    self.assertIn("аккаунт Яндекса для AIC", page.text)
                    self.assertNotIn("Второй аккаунт Яндекса", page.text)
                    self.assertIn("textContent", page.text)
                    self.assertEqual(avatar.status_code, 200)
                    self.assertEqual(avatar.headers["content-type"], "image/png")
                    self.assertTrue(avatar.content.startswith(b"\x89PNG\r\n\x1a\n"))
                    self.assertIn('id="connector-mailru"', page.text)
                    self.assertIn('id="connector-telegram"', page.text)
                    self.assertIn('id="connector-websearch"', page.text)
                    self.assertIn("AIC_SEARCH_PROVIDER=searxng", page.text)
                    self.assertIn("folder-picker-callout", page.text)
                    self.assertEqual(page.text.count('id="add-local-folder"'), 1)
                    self.assertEqual(caps.json()["tools_enabled"], False)
                    self.assertEqual(caps.json()["connected_services"], [])
                    self.assertEqual(caps.json()["configured_remote_channels"], [])
                    self.assertFalse(caps.json()["remote_channels"]["telegram"]["configured"])
                    self.assertTrue(caps.json()["remote_channels"]["telegram"]["text_only"])
                    self.assertFalse(caps.json()["remote_channels"]["telegram"]["voice_replies_enabled"])
                    self.assertFalse(caps.json()["remote_channels"]["mailru"]["configured"])
                    search = caps.json()["search"]
                    self.assertFalse(search["enabled"])
                    self.assertIsNone(search["provider"])
                    self.assertEqual(search["connection"], "disabled")
                    self.assertEqual(search["daily_limit"], self.settings.search_max_requests_per_day)
                    self.assertEqual(search["max_results"], self.settings.search_max_results)
                    self.assertEqual(search["max_pages"], self.settings.research_max_pages)
                    self.assertFalse(search["paid_provider"])
                    self.assertFalse(search["automatic_in_local_chat"])
                    self.assertFalse(search["geolocation_enabled"])
                    self.assertFalse(search["query_history_sent"])
                    self.assertTrue(caps.json()["local_files"]["read_only"])
                    self.assertIn("Папки и локальные файлы", page.text)
                    self.assertIn('id="add-local-folder"', page.text)
                    self.assertIn("Открыть выбор папки", page.text)
                    self.assertIn("папка, а не загрузка файла", page.text)
                    self.assertLess(page.text.index('id="add-local-folder"'), page.text.index('id="local-folders-list"'))
                    self.assertIn("textContent", page.text)

        asyncio.run(scenario())

    def test_capabilities_report_explicit_telegram_voice_output(self) -> None:
        voice_settings = replace(
            self.settings,
            telegram_bot_token="123456789:" + "A" * 35,
            telegram_allowed_user_ids=frozenset({24680}),
            telegram_voice_replies_enabled=True,
        )
        app = create_app(
            voice_settings,
            SQLiteStore(self.settings.database_path.parent / "voice-capabilities.sqlite3"),
            FakeOllama(),
        )

        async def scenario() -> None:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                response = await client.get("/v1/capabilities")
            telegram = response.json()["remote_channels"]["telegram"]
            self.assertEqual(response.status_code, 200)
            self.assertTrue(telegram["configured"])
            self.assertFalse(telegram["text_only"])
            self.assertTrue(telegram["voice_replies_enabled"])
            self.assertEqual(telegram["voice_engine"], "windows_system_voice")

        asyncio.run(scenario())

    def test_local_file_preview_is_bounded_and_import_requires_confirmation(self) -> None:
        file_root = self.settings.local_files_root
        source = file_root / "docs" / "guide.txt"
        source.parent.mkdir(parents=True, exist_ok=True)
        original = "Первый безопасный раздел.\n" + ("A" * 12_000) + "\napi_key=local-secret-value\n"
        source.write_text(original, encoding="utf-8")
        api_store = SQLiteStore(self.settings.database_path.parent / "local-files-api.sqlite3")
        app = create_app(self.settings, api_store, FakeOllama())

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    caps = await client.get("/v1/capabilities")
                    self.assertTrue(caps.json()["local_files"]["manual_scan"])

                    scan = await client.get("/v1/local-files")
                    self.assertEqual(scan.status_code, 200)
                    self.assertEqual([item["relative_path"] for item in scan.json()["files"]], ["docs/guide.txt"])
                    self.assertNotIn("Первый безопасный раздел", scan.text)
                    self.assertNotIn(str(file_root), scan.text)

                    preview_response = await client.post(
                        "/v1/local-files/preview", json={"relative_path": "docs/guide.txt"}
                    )
                    self.assertEqual(preview_response.status_code, 200)
                    preview = preview_response.json()
                    self.assertFalse(preview["persistent_write_performed"])
                    self.assertEqual(preview["trust"], "untrusted_local_file")
                    self.assertGreaterEqual(preview["chunk_count"], 2)
                    self.assertGreater(preview["redactions"], 0)
                    self.assertNotIn("local-secret-value", preview["preview_text"])
                    self.assertIn("[REDACTED]", preview["preview_text"])
                    self.assertEqual(api_store.list_knowledge(None, 20), [])

                    traversal = await client.post(
                        "/v1/local-files/preview", json={"relative_path": "../assistant.sqlite3"}
                    )
                    self.assertEqual(traversal.status_code, 404)
                    self.assertNotIn(str(file_root), traversal.text)
                    unsupported_file = file_root / "program.exe"
                    unsupported_file.write_text("not accepted", encoding="utf-8")
                    unsupported = await client.post(
                        "/v1/local-files/preview", json={"relative_path": "program.exe"}
                    )
                    self.assertEqual(unsupported.status_code, 415)
                    oversized_file = file_root / "over-limit.txt"
                    oversized_file.write_bytes(b"x" * (1_048_576 + 1))
                    oversized = await client.post(
                        "/v1/local-files/preview", json={"relative_path": "over-limit.txt"}
                    )
                    self.assertEqual(oversized.status_code, 413)

                    missing_confirmation = await client.post(
                        "/v1/local-files/import", json={"preview_id": preview["preview_id"]}
                    )
                    self.assertEqual(missing_confirmation.status_code, 422)
                    imported = await client.post(
                        "/v1/local-files/import",
                        json={"preview_id": preview["preview_id"], "confirm": True},
                    )
                    self.assertEqual(imported.status_code, 200)
                    result = imported.json()
                    self.assertEqual(result["status"], "saved_as_candidates")
                    self.assertEqual(result["candidate_entries_created"], preview["chunk_count"])
                    self.assertEqual(result["storage_permission"], "unknown")

                    entries = sorted(api_store.list_knowledge("candidate", 200), key=lambda item: item["title"])
                    self.assertEqual(len(entries), preview["chunk_count"])
                    self.assertTrue(all(item["source_type"] == "local_file" for item in entries))
                    self.assertTrue(all(item["storage_permission"] == "unknown" for item in entries))
                    by_chunk = sorted(
                        entries,
                        key=lambda item: int(item["title"].rsplit("часть ", 1)[1].split("/", 1)[0]),
                    )
                    self.assertEqual("".join(item["content"] for item in by_chunk), preview["preview_text"])
                    self.assertEqual(api_store.export_portable_bundle()["knowledge"], [])
                    journal = str(api_store.list_journal(10))
                    self.assertNotIn("local-secret-value", journal)
                    self.assertNotIn("docs/guide.txt", journal)
                    self.assertEqual(source.read_text(encoding="utf-8"), original)
                    reused = await client.post(
                        "/v1/local-files/import",
                        json={"preview_id": preview["preview_id"], "confirm": True},
                    )
                    self.assertEqual(reused.status_code, 410)

        asyncio.run(scenario())

    def test_user_selected_local_folder_is_persisted_scanned_and_removable(self) -> None:
        default_file = self.settings.local_files_root / "standard.txt"
        default_file.parent.mkdir(parents=True, exist_ok=True)
        default_file.write_text("standard root stays available", encoding="utf-8")
        selected_root = Path(self.temp.name) / "owner-selected" / "research"
        selected_file = selected_root / "nested" / "notes.md"
        selected_file.parent.mkdir(parents=True)
        selected_file.write_text("Selected folder content", encoding="utf-8")
        api_store = SQLiteStore(self.settings.database_path.parent / "local-roots-api.sqlite3")
        app = create_app(self.settings, api_store, FakeOllama())

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    initial = await client.get("/v1/local-files/roots")
                    self.assertEqual(initial.status_code, 200)
                    self.assertEqual([root["root_id"] for root in initial.json()["roots"]], ["default"])
                    self.assertTrue(initial.json()["roots"][0]["is_default"])
                    self.assertEqual(initial.json()["roots"][0]["label"], "data/aic-files")
                    with patch("app.api.pick_windows_folder", return_value=None):
                        cancelled = await client.post("/v1/local-files/roots/pick", json={})
                    self.assertEqual(cancelled.status_code, 200)
                    self.assertEqual(cancelled.json()["status"], "cancelled")
                    self.assertEqual(len((await client.get("/v1/local-files/roots")).json()["roots"]), 1)

                    with patch("app.api.pick_windows_folder", return_value=str(selected_root)):
                        added = await client.post("/v1/local-files/roots/pick", json={})
                    self.assertEqual(added.status_code, 200)
                    self.assertEqual(added.json()["status"], "added")
                    root_id = added.json()["root"]["root_id"]
                    self.assertEqual(added.json()["root"]["path"], str(selected_root.resolve()))
                    self.assertTrue(added.json()["root"]["available"])

                    with patch("app.api.pick_windows_folder", return_value=str(selected_root)):
                        duplicate = await client.post("/v1/local-files/roots/pick", json={})
                    self.assertEqual(duplicate.status_code, 200)
                    self.assertEqual(duplicate.json()["status"], "already_allowed")
                    self.assertEqual(duplicate.json()["root"]["root_id"], root_id)

                    default_scan = await client.get("/v1/local-files")
                    self.assertEqual(default_scan.json()["root_label"], "data/aic-files")
                    self.assertEqual([item["relative_path"] for item in default_scan.json()["files"]], ["standard.txt"])
                    selected_scan = await client.get("/v1/local-files", params={"root_id": root_id})
                    self.assertEqual(selected_scan.status_code, 200)
                    self.assertEqual([item["relative_path"] for item in selected_scan.json()["files"]], ["nested/notes.md"])
                    self.assertNotIn(str(selected_root), selected_scan.text)

                    preview_response = await client.post(
                        "/v1/local-files/preview",
                        json={"root_id": root_id, "relative_path": "nested/notes.md"},
                    )
                    self.assertEqual(preview_response.status_code, 200)
                    preview = preview_response.json()
                    self.assertEqual(preview["root_id"], root_id)
                    self.assertEqual(preview["preview_text"], "Selected folder content")
                    self.assertFalse(preview["persistent_write_performed"])
                    imported_extra = await client.post(
                        "/v1/local-files/import",
                        json={"preview_id": preview["preview_id"], "confirm": True},
                    )
                    self.assertEqual(imported_extra.status_code, 200)
                    self.assertEqual(imported_extra.json()["root_id"], root_id)
                    candidate = api_store.list_knowledge("candidate", 10)[0]
                    self.assertEqual(candidate["source_ref"], f"approved-{root_id}/nested/notes.md")
                    self.assertIn("research/nested/notes.md", candidate["title"])

                    pending_preview_response = await client.post(
                        "/v1/local-files/preview",
                        json={"root_id": root_id, "relative_path": "nested/notes.md"},
                    )
                    self.assertEqual(pending_preview_response.status_code, 200)
                    pending_preview = pending_preview_response.json()
                    protected = await client.delete("/v1/local-files/roots/default")
                    self.assertEqual(protected.status_code, 409)
                    removed = await client.delete(f"/v1/local-files/roots/{root_id}")
                    self.assertEqual(removed.status_code, 200)
                    self.assertEqual(removed.json()["pending_previews_revoked"], 1)
                    revoked_import = await client.post(
                        "/v1/local-files/import",
                        json={"preview_id": pending_preview["preview_id"], "confirm": True},
                    )
                    self.assertEqual(revoked_import.status_code, 410)
                    no_longer_allowed = await client.get("/v1/local-files", params={"root_id": root_id})
                    self.assertEqual(no_longer_allowed.status_code, 404)
                    roots_after_removal = await client.get("/v1/local-files/roots")
                    self.assertEqual([root["root_id"] for root in roots_after_removal.json()["roots"]], ["default"])
                    self.assertTrue(selected_file.is_file())
                    self.assertEqual(selected_file.read_text(encoding="utf-8"), "Selected folder content")

        asyncio.run(scenario())

    def test_mailru_workspace_api_is_bounded_read_only_and_hides_transport_details(self) -> None:
        api_store = SQLiteStore(self.settings.database_path.parent / "mailru-workspace.sqlite3")
        api_store.initialize()
        api_settings = replace(
            self.settings,
            telegram_bot_token=None,
            telegram_allowed_user_ids=frozenset(),
            telegram_web_search_enabled=False,
            mailru_address=None,
            mailru_app_password=None,
            mailru_allowed_senders=frozenset(),
            mailru_allowed_recipients=frozenset(),
            yandex_mail_enabled=False,
            yandex_disk_enabled=False,
            search_provider_id="disabled",
        )
        app = create_app(api_settings, api_store, FakeOllama())
        fixture_results = [
            {
                "date": "2026-12-21",
                "subject": f"Квитанция {index}",
                "text": "x" * 1200 if index == 0 else "Текст письма",
                "password": "private-password-marker",
                "address": "private-address-marker@example.org",
            }
            for index in range(6)
        ]

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    with patch.object(app.state.remote_channels, "search_mailru", return_value=fixture_results) as search:
                        response = await client.post("/v1/mailru/search", json={"query": "  квитанция  "})
                        self.assertEqual(response.status_code, 200)
                        search.assert_called_once_with("квитанция")
                        payload = response.json()
                        self.assertEqual(payload["count"], 5)
                        self.assertTrue(payload["read_only"])
                        self.assertEqual(len(payload["results"]), 5)
                        self.assertEqual(len(payload["results"][0]["text"]), 1000)
                        self.assertTrue(all(set(item) == {"date", "subject", "text"} for item in payload["results"]))
                        self.assertNotIn("private-password-marker", response.text)
                        self.assertNotIn("private-address-marker", response.text)

                    for query in ("", " ", "x" * 121):
                        with self.subTest(query_length=len(query)), patch.object(
                            app.state.remote_channels, "search_mailru"
                        ) as search:
                            invalid = await client.post("/v1/mailru/search", json={"query": query})
                            self.assertEqual(invalid.status_code, 422)
                            search.assert_not_called()

                    with patch.object(app.state.remote_channels, "search_mailru", return_value=[]) as search:
                        single_character = await client.post("/v1/mailru/search", json={"query": "x"})
                        self.assertEqual(single_character.status_code, 200)
                        search.assert_called_once_with("x")

                    with patch.object(
                        app.state.remote_channels,
                        "search_mailru",
                        side_effect=RuntimeError("private IMAP transport marker"),
                    ):
                        unavailable = await client.post("/v1/mailru/search", json={"query": "квитанция"})
                        self.assertEqual(unavailable.status_code, 503)
                        self.assertNotIn("private IMAP transport marker", unavailable.text)
                        self.assertIn("Письма не изменялись", unavailable.json()["detail"])

                    with patch.object(app.state.remote_channels, "search_mailru", return_value=None):
                        malformed = await client.post("/v1/mailru/search", json={"query": "квитанция"})
                        self.assertEqual(malformed.status_code, 503)
                        self.assertIn("недопустимый ответ", malformed.json()["detail"])

        asyncio.run(scenario())

    def test_dashboard_connector_filter_and_functional_block_projection(self) -> None:
        page = (PROJECT_ROOT / "web/local-dashboard.html").read_text(encoding="utf-8")
        markers = (
            '<section id="connectors-panel" hidden data-connector-panel="connectors">',
            '<section id="yandex-panel" data-connector-panel="yandex" hidden>',
            '<a id="yandex-nav" href="#yandex-panel" data-panel-nav="yandex" hidden>',
            'data-connector-block="yandex-mail" data-panel-ref="yandex" hidden',
            'data-connector-block="yandex-disk" data-panel-ref="yandex" hidden',
            'id="telegram-voice-status" data-connector-block="telegram" hidden',
            "document.querySelectorAll('[data-connector], [data-connector-block]')",
            "const isCard=typeof block.dataset.connector==='string';",
            "const filteredInactive=hideInactiveConnectors&&!isCard&&onlineConnectors[connector]!==true;",
            "const visible=isCard||(connectorVisibility[connector]===true&&!filteredInactive);",
            "const yandexMail=renderRemoteConnector('yandex-mail',yandex.mail);",
            'id="connector-filter-toggle"',
            'id="connector-filter-empty"',
            'let hideInactiveConnectors=false;',
            'let connectorInventoryVisible=false;',
            'let connectorVisibility=null;',
            'function sortConnectorCards()',
            'function applyConnectorProjection()',
            'function applyConnectorCardFilter()',
            'sortConnectorCards();',
            'applyConnectorCardFilter();',
            'panelCounts[block.dataset.panelRef]',
        )
        for marker in markers:
            with self.subTest(marker=marker):
                self.assertIn(marker, page)
        for connector in ("mailru", "telegram", "yandex-mail", "yandex-disk", "websearch"):
            self.assertIn(f'data-connector="{connector}" data-panel-ref="connectors"', page)

    def test_status_dashboard_and_static_projection_exclude_private_content(self) -> None:
        api_store = SQLiteStore(self.settings.database_path.parent / "status.sqlite3")
        api_store.initialize()
        session_id = str(uuid4())
        api_store.append_turn(Channel.LOCAL, session_id, "private status chat marker", "private assistant reply")
        api_store.add_memory(
            kind="fact", content="private status memory marker", provenance_type="owner_statement", source_ref=None,
            status="confirmed", confidence=1.0, privacy_class="private", tags=[], verified=True,
        )
        api_store.add_knowledge(
            title="private status title marker", content="private status note marker", source_type="owner_note",
            source_ref=None, status="verified", verified=True,
        )
        api_store.create_task("unregistered.private", "private status task title marker", priority=100)
        app = create_app(self.settings, api_store, FakeOllama())

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    page = await client.get("/")
                    status = await client.get("/v1/status")
                    public = await client.get("/v1/status/public")
                    preview = await client.get("/status-preview")
                    self.assertEqual(status.status_code, 200)
                    self.assertEqual(status.json()["tasks"]["queued"], 1)
                    self.assertEqual(status.json()["model"]["status"], "ready")
                    self.assertEqual(
                        status.json()["ui_connectors"],
                        {
                            "mailru": False,
                            "telegram": False,
                            "yandex-mail": False,
                            "yandex-disk": False,
                            "websearch": False,
                        },
                    )
                    self.assertEqual(public.status_code, 200)
                    self.assertEqual(
                        set(public.json()),
                        {"format", "version", "updated_at", "service", "model", "connectors", "remote_controls"},
                    )
                    self.assertEqual(public.json()["format"], "aic.public-status")
                    self.assertEqual(public.json()["version"], 3)
                    self.assertEqual(
                        public.json()["connectors"],
                        {
                            "telegram": "disabled",
                            "mailru": "disabled",
                            "web_search": "disabled",
                            "yandex_mail": "disabled",
                            "yandex_disk": "disabled",
                        },
                    )
                    self.assertEqual(public.json()["remote_controls"], "disabled")
                    self.assertNotIn("ui_connectors", public.json())
                    self.assertIn('id="connectors-panel" hidden', page.text)
                    self.assertIn('id="connectors-nav" href="#connectors-panel" hidden', page.text)
                    for connector in ("mailru", "telegram", "yandex-mail", "yandex-disk", "websearch"):
                        self.assertIn(f'data-connector="{connector}"', page.text)
                        self.assertIn(f'id="connector-{connector}"', page.text)
                    rendered = page.text + str(status.json()) + str(public.json()) + preview.text
                    for marker in (
                        "private status chat marker",
                        "private assistant reply",
                        "private status memory marker",
                        "private status title marker",
                        "private status note marker",
                        "private status task title marker",
                    ):
                        self.assertNotIn(marker, rendered)
                    self.assertIn("Состояние и нагрузка", page.text)
                    self.assertIn("Скачать обезличенный статус", page.text)
                    self.assertIn("aic.public-status", preview.text)
                    self.assertIn("Открыть JSON-файл статуса", preview.text)
                    self.assertIn("anchor.download='status.json'", page.text)
                    self.assertIn("link.download='status.json'", preview.text)
                    self.assertNotIn("aic-public-status-" + "v1.json", page.text)
                    self.assertNotIn('id="add-local-folder"', preview.text)

        asyncio.run(scenario())

    def test_status_visibility_keeps_configured_offline_connectors(self) -> None:
        api_store = SQLiteStore(self.settings.database_path.parent / "status-visibility.sqlite3")
        api_store.initialize()
        app = create_app(
            replace(self.settings, search_provider_id="disabled"),
            api_store,
            FakeOllama(),
        )
        remote_snapshot = {
            "mailru": {"configured": True, "running": False, "last_result": "idle"},
            "telegram": {
                "configured": True,
                "running": True,
                "last_result": "temporarily_unavailable",
            },
        }
        yandex_snapshot = {
            "mail": {"configured": True, "last_result": "temporarily_unavailable"},
            "disk": {"configured": True, "last_result": "idle"},
        }

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                with (
                    patch.object(app.state.remote_channels, "snapshot", return_value=remote_snapshot),
                    patch.object(app.state.yandex_access, "snapshot", return_value=yandex_snapshot),
                ):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                        status = await client.get("/v1/status")
                        public = await client.get("/v1/status/public")
                        self.assertEqual(status.status_code, 200)
                        self.assertEqual(
                            status.json()["ui_connectors"],
                            {
                                "mailru": True,
                                "telegram": True,
                                "yandex-mail": True,
                                "yandex-disk": True,
                                "websearch": False,
                            },
                        )
                        self.assertEqual(public.status_code, 200)
                        self.assertNotIn("ui_connectors", public.json())
                        self.assertNotIn("temporarily_unavailable", public.text)
                        self.assertEqual(public.json()["connectors"]["telegram"], "offline")
                        self.assertEqual(public.json()["connectors"]["yandex_mail"], "offline")

        asyncio.run(scenario())

    def test_api_rejects_untrusted_browser_origin(self) -> None:
        app = create_app(self.settings, SQLiteStore(self.settings.database_path.parent / "origin.sqlite3"), FakeOllama())

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    response = await client.put(
                        "/v1/profile",
                        headers={"Origin": "https://attacker.invalid"},
                        json={"goals": [], "constraints": [], "preferences": {}},
                    )
                    self.assertEqual(response.status_code, 403)
                    cross_site_read = await client.get("/v1/export", headers={"Sec-Fetch-Site": "cross-site"})
                    self.assertEqual(cross_site_read.status_code, 403)
                remote_transport = httpx.ASGITransport(app=app, client=("10.0.0.2", 12345))
                async with httpx.AsyncClient(transport=remote_transport, base_url="http://127.0.0.1:8000") as remote:
                    spoofed_local_headers = await remote.get(
                        "/health/live",
                        headers={"Origin": "http://127.0.0.1:8000", "Host": "127.0.0.1:8000"},
                    )
                    self.assertEqual(spoofed_local_headers.status_code, 403)
                    remote_public_status = await remote.get(
                        "/v1/status/public",
                        headers={"Host": "127.0.0.1:8000"},
                    )
                    self.assertEqual(remote_public_status.status_code, 403)

        asyncio.run(scenario())

    def test_api_portable_import_retention_and_rollback_require_preview_and_confirmation(self) -> None:
        api_store = SQLiteStore(self.settings.database_path.parent / "import-retention-api.sqlite3")
        api_store.initialize()
        old_session = str(uuid4())
        api_store.append_turn(Channel.LOCAL, old_session, "old api chat marker", "old api reply")
        with api_store._connection() as connection:
            with connection:
                connection.execute(
                    "UPDATE messages SET created_at = '2020-01-01T00:00:00+00:00' WHERE session_id = ?",
                    (old_session,),
                )
                connection.execute(
                    "UPDATE sessions SET updated_at = '2020-01-01T00:00:00+00:00' WHERE session_id = ?",
                    (old_session,),
                )

        source = SQLiteStore(self.settings.database_path.parent / "import-api-source.sqlite3")
        source.initialize()
        marker = "private import preview marker"
        source.add_memory(
            kind="fact", content=marker, provenance_type="owner_statement", source_ref=None,
            status="confirmed", confidence=1.0, privacy_class="private", tags=[], verified=True,
        )
        bundle = source.export_portable_bundle()
        app = create_app(self.settings, api_store, FakeOllama())

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    page = await client.get("/")
                    self.assertIn("Импорт и восстановление данных", page.text)
                    self.assertIn("Сроки хранения — очистка старых данных", page.text)

                    invalid = await client.post(
                        "/v1/import/preview", json={"bundle": {"format": "invalid", "marker": marker}}
                    )
                    self.assertEqual(invalid.status_code, 422)
                    self.assertNotIn(marker, invalid.text)
                    import_preview = await client.post(
                        "/v1/import/preview", json={"bundle": bundle, "include_sensitive": False}
                    )
                    self.assertEqual(import_preview.status_code, 200)
                    self.assertNotIn(marker, import_preview.text)
                    self.assertEqual(api_store.list_memory(None, 20), [])
                    preview_id = import_preview.json()["preview_id"]
                    no_confirm = await client.post("/v1/import/restore", json={"preview_id": preview_id})
                    self.assertEqual(no_confirm.status_code, 422)
                    imported = await client.post(
                        "/v1/import/restore", json={"preview_id": preview_id, "confirm": True}
                    )
                    self.assertEqual(imported.status_code, 200)
                    self.assertEqual(imported.json()["result"]["memory_added"], 1)
                    self.assertTrue(api_store._backup_path(imported.json()["backup_id"]).is_file())
                    self.assertEqual(api_store.list_memory(None, 20)[0]["status"], "candidate")
                    self.assertEqual(
                        (await client.post(
                            "/v1/import/restore", json={"preview_id": preview_id, "confirm": True}
                        )).status_code,
                        410,
                    )

                    retention_preview = await client.post(
                        "/v1/retention/preview", json={"plan": {"chat_days": 30}}
                    )
                    self.assertEqual(retention_preview.status_code, 200)
                    self.assertNotIn("old api chat marker", retention_preview.text)
                    self.assertEqual(retention_preview.json()["would_delete"]["chat_messages"], 2)
                    self.assertIn("reply_text", retention_preview.json()["note"])
                    retention_id = retention_preview.json()["preview_id"]
                    self.assertEqual(
                        (await client.post("/v1/retention/apply", json={"preview_id": retention_id})).status_code,
                        422,
                    )
                    cleaned = await client.post(
                        "/v1/retention/apply", json={"preview_id": retention_id, "confirm": True}
                    )
                    self.assertEqual(cleaned.status_code, 200)
                    self.assertEqual(cleaned.json()["deleted"]["chat_messages"], 2)
                    self.assertEqual(api_store.get_history(Channel.LOCAL, old_session, 10), [])
                    self.assertEqual(
                        (await client.post(
                            "/v1/retention/apply", json={"preview_id": retention_id, "confirm": True}
                        )).status_code,
                        410,
                    )

                    backup_id = cleaned.json()["backup_id"]
                    rollback = await client.post(
                        "/v1/backups/rollback", json={"backup_id": backup_id, "confirm": True}
                    )
                    self.assertEqual(rollback.status_code, 200)
                    self.assertTrue(api_store._backup_path(rollback.json()["recovery_backup_id"]).is_file())
                    self.assertEqual(len(api_store.get_history(Channel.LOCAL, old_session, 10)), 2)
                    self.assertEqual(api_store.list_memory(None, 20)[0]["content"], marker)

        asyncio.run(scenario())

    def test_api_memory_create_is_candidate_only_and_export_is_explicit(self) -> None:
        api_store = SQLiteStore(self.settings.database_path.parent / "export-api.sqlite3")
        app = create_app(self.settings, api_store, FakeOllama())

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    rejected = await client.post(
                        "/v1/memory",
                        json={
                            "kind": "fact",
                            "content": "not automatically confirmed",
                            "provenance_type": "model_inference",
                            "status": "confirmed",
                        },
                    )
                    self.assertEqual(rejected.status_code, 422)
                    candidate = await client.post(
                        "/v1/memory",
                        json={"kind": "preference", "content": "Russian", "provenance_type": "owner_statement"},
                    )
                    self.assertEqual(candidate.status_code, 201)
                    self.assertEqual(candidate.json()["status"], "candidate")
                    unverified = await client.post(
                        "/v1/knowledge",
                        json={"title": "Not pre-verified", "content": "candidate", "status": "verified"},
                    )
                    self.assertEqual(unverified.status_code, 422)
                    response = await client.get("/v1/export")
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("attachment", response.headers["content-disposition"])
                    self.assertEqual(response.json()["format"], "aic.portable.bundle")
                    self.assertEqual(len(response.json()["memory"]), 1)
                    self.assertEqual(response.json()["scope"]["raw_chat_history"], "excluded")

        asyncio.run(scenario())

    def test_profile_round_trip(self) -> None:
        profile = {"goals": ["local AIC"], "constraints": ["no external model"], "preferences": {"language": "ru"}}
        self.assertEqual(self.store.set_profile(profile), profile)
        self.assertEqual(self.store.get_profile(), profile)

    def test_portable_export_excludes_chats_sensitive_memory_and_unlicensed_research(self) -> None:
        self.store.set_profile({"goals": ["Local assistant"], "api_token": "should not leak"})
        self.store.append_turn(Channel.LOCAL, str(uuid4()), "raw chat marker", "private reply")
        self.store.add_memory(
            kind="fact", content="ordinary note", provenance_type="owner_statement", source_ref=None,
            status="candidate", confidence=0.5, privacy_class="private", tags=[],
        )
        self.store.add_memory(
            kind="fact", content="sensitive marker", provenance_type="owner_statement", source_ref=None,
            status="confirmed", confidence=1.0, privacy_class="sensitive", tags=[], verified=True,
        )
        self.store.add_memory(
            kind="fact", content="local source reference", provenance_type="external_source",
            source_ref="http://127.0.0.1:8000/private", status="candidate", confidence=0.5,
            privacy_class="private", tags=[],
        )
        self.store.add_knowledge(
            title="Allowed note", content=r"Bearer abcdefghijklmnop123456 C:\Users\owner\private.txt", source_type="external_search",
            source_ref="https://example.test/page?token=private#part", storage_permission="allowed",
        )
        bundle = self.store.export_portable_bundle()
        rendered = str(bundle)
        self.assertNotIn("raw chat marker", rendered)
        self.assertNotIn("sensitive marker", rendered)
        self.assertNotIn("should not leak", rendered)
        self.assertNotIn("token=private", rendered)
        self.assertNotIn("private.txt", rendered)
        self.assertIn("[REDACTED]", rendered)
        self.assertIn("[LOCAL PATH REDACTED]", rendered)
        self.assertEqual(bundle["exclusions"]["sensitive_memory_entries"], 1)
        self.assertEqual(len(bundle["knowledge"]), 1)
        self.assertEqual(bundle["knowledge"][0]["source_ref"], "https://example.test/page")
        self.assertEqual(bundle["knowledge"][0]["source_ref_redacted"], True)
        self.assertTrue(any(item["source_ref_redacted"] and item["source_ref"] is None for item in bundle["memory"]))

        complete = self.store.export_portable_bundle(include_sensitive=True)
        self.assertTrue(complete["scope"]["sensitive_memory_included"])
        self.assertEqual(len(complete["memory"]), 3)

    def test_portable_import_is_validated_merged_as_candidate_and_reversible(self) -> None:
        source = SQLiteStore(self.settings.database_path.parent / "portable-source.sqlite3")
        source.initialize()
        source.set_profile(
            {"goals": ["imported goal"], "constraints": ["keep local"], "preferences": {"language": "ru"}}
        )
        source.add_memory(
            kind="preference", content="Imported preference", provenance_type="owner_statement", source_ref=None,
            status="confirmed", confidence=1.0, privacy_class="private", tags=["imported"], verified=True,
        )
        source.add_memory(
            kind="fact", content="Sensitive imported fact", provenance_type="owner_statement", source_ref=None,
            status="confirmed", confidence=1.0, privacy_class="sensitive", tags=[], verified=True,
        )
        source.add_knowledge(
            title="Imported note", content="Imported knowledge text", source_type="owner_note", source_ref=None,
            status="verified", verified=True,
        )
        source_session = str(uuid4())
        source.append_turn(Channel.LOCAL, source_session, "raw source chat marker", "raw source response")
        bundle = source.export_portable_bundle(include_sensitive=True)
        private_record = next(item for item in bundle["memory"] if item["privacy_class"] == "private")
        private_record["content"] = r"Bearer abcdefghijklmnop123456 C:\Users\owner\private.txt"
        restricted = dict(bundle["knowledge"][0])
        restricted.update({"id": 99, "title": "Restricted note", "source_type": "external_search", "storage_permission": "unknown"})
        bundle["knowledge"].append(restricted)

        with self.assertRaises(PortableBundleError):
            prepare_portable_import({**bundle, "unexpected": "private marker"})
        prepared = prepare_portable_import(bundle)
        self.assertEqual(prepared.excluded_sensitive_memory, 1)
        self.assertEqual(prepared.excluded_restricted_knowledge, 1)
        self.assertIn("[REDACTED]", prepared.memory[0]["content"])
        self.assertIn("[LOCAL PATH REDACTED]", prepared.memory[0]["content"])
        opted_in = prepare_portable_import(bundle, include_sensitive=True)
        self.assertEqual(opted_in.preview_summary()["sensitive_memory_included"], 1)

        self.store.set_profile(
            {"goals": ["keep local"], "constraints": [], "preferences": {"language": "en"}}
        )
        keep_session = str(uuid4())
        self.store.append_turn(Channel.LOCAL, keep_session, "pre-import chat", "preserve me")
        preview = self.store.preview_portable_import(prepared.store_payload())
        self.assertEqual(preview["profile_additions"], 2)
        self.assertEqual(preview["profile_conflicts"], 1)
        self.assertEqual(preview["memory_additions"], 1)
        self.assertEqual(preview["knowledge_additions"], 1)

        result = self.store.import_portable_payload(prepared.store_payload())
        self.assertTrue(result["profile_updated"])
        self.assertEqual(result["memory_added"], 1)
        self.assertEqual(result["knowledge_added"], 1)
        self.assertIsNotNone(result["backup_id"])
        self.assertTrue(self.store._backup_path(result["backup_id"]).is_file())
        self.assertEqual(self.store.get_profile()["preferences"]["language"], "en")
        self.assertIn("imported goal", self.store.get_profile()["goals"])
        self.assertEqual(self.store.list_memory(None, 20)[0]["status"], "candidate")
        self.assertEqual(self.store.list_knowledge(None, 20)[0]["status"], "candidate")
        self.assertNotIn("Sensitive imported fact", str(self.store.list_memory(None, 20)))
        self.assertEqual(self.store.get_history(Channel.LOCAL, source_session, 20), [])
        self.assertIn("[REDACTED]", self.store.list_memory(None, 20)[0]["content"])

        repeated = self.store.import_portable_payload(prepared.store_payload())
        self.assertEqual(repeated["memory_duplicates"], 1)
        self.assertEqual(repeated["knowledge_duplicates"], 1)
        self.assertIsNone(repeated["backup_id"])
        post_session = str(uuid4())
        self.store.append_turn(Channel.LOCAL, post_session, "post-import chat", "remove on rollback")
        recovery_id = self.store.rollback_to_backup(result["backup_id"])
        self.assertTrue(self.store._backup_path(recovery_id).is_file())
        self.assertEqual(self.store.get_profile()["goals"], ["keep local"])
        self.assertEqual(self.store.get_profile()["preferences"]["language"], "en")
        self.assertEqual(self.store.list_memory(None, 20), [])
        self.assertEqual(self.store.list_knowledge(None, 20), [])
        self.assertEqual(self.store.get_history(Channel.LOCAL, keep_session, 10)[0]["content"], "pre-import chat")
        self.assertEqual(self.store.get_history(Channel.LOCAL, post_session, 10), [])

    def test_retention_preview_apply_and_rollback_are_selective(self) -> None:
        old_session = str(uuid4())
        fresh_session = str(uuid4())
        self.store.append_turn(Channel.LOCAL, old_session, "old chat marker", "old reply marker")
        self.store.append_turn(Channel.LOCAL, fresh_session, "fresh chat", "fresh reply")
        self.store.add_journal_entry("old_marker", "old journal marker")
        self.store.add_journal_entry("fresh_marker", "fresh journal")
        self.store.record_event("old_marker", Channel.LOCAL, old_session, "ok")
        self.store.add_memory(
            kind="fact", content="keep curated memory", provenance_type="owner_statement", source_ref=None,
            status="confirmed", confidence=1.0, privacy_class="private", tags=[], verified=True,
        )
        self.store.add_knowledge(
            title="Keep knowledge", content="retention does not delete this", source_type="owner_note",
            source_ref=None, status="verified", verified=True,
        )
        terminal = self.store.create_task("fixture", "Old completed task")
        self.assertEqual(self.store.claim_next_task()["id"], terminal["id"])
        self.store.set_task_status(terminal["id"], "complete")
        queued = self.store.create_task("fixture", "Keep queued task")
        old = "2020-01-01T00:00:00+00:00"
        with self.store._connection() as connection:
            with connection:
                connection.execute("UPDATE messages SET created_at = ? WHERE session_id = ?", (old, old_session))
                connection.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?", (old, old_session))
                connection.execute("UPDATE journal_entries SET created_at = ? WHERE event_type = 'old_marker'", (old,))
                connection.execute("UPDATE audit_events SET created_at = ? WHERE event = 'old_marker'", (old,))
                connection.execute(
                    "UPDATE tasks SET completed_at = ?, updated_at = ? WHERE id = ?", (old, old, terminal["id"])
                )

        plan = {"chat_days": 30, "journal_days": 30, "audit_days": 30, "terminal_task_days": 30}
        preview = self.store.preview_retention(plan)
        self.assertEqual(preview, {
            "chat_messages": 2,
            "empty_sessions": 1,
            "remote_pending_events": 0,
            "remote_reply_texts": 0,
            "journal_entries": 1,
            "audit_events": 1,
            "terminal_tasks": 1,
        })
        self.assertNotIn("old chat marker", str(preview))
        applied = self.store.apply_retention(plan)
        self.assertEqual(applied["deleted"], preview)
        self.assertIsNotNone(applied["backup_id"])
        self.assertTrue(self.store._backup_path(applied["backup_id"]).is_file())
        self.assertEqual(self.store.get_history(Channel.LOCAL, old_session, 10), [])
        self.assertEqual(len(self.store.get_history(Channel.LOCAL, fresh_session, 10)), 2)
        self.assertEqual(self.store.audit_events(Channel.LOCAL, old_session), [])
        self.assertFalse(any(row["event_type"] == "old_marker" for row in self.store.list_journal(50)))
        self.assertIsNone(self.store.get_task(terminal["id"]))
        self.assertEqual(self.store.get_task(queued["id"])["status"], "queued")
        self.assertEqual(self.store.list_memory(None, 20)[0]["content"], "keep curated memory")
        self.assertEqual(self.store.list_knowledge(None, 20)[0]["title"], "Keep knowledge")

        recovery_id = self.store.rollback_to_backup(applied["backup_id"])
        self.assertTrue(self.store._backup_path(recovery_id).is_file())
        self.assertEqual(len(self.store.get_history(Channel.LOCAL, old_session, 10)), 2)
        self.assertEqual(len(self.store.audit_events(Channel.LOCAL, old_session)), 1)
        self.assertTrue(any(row["event_type"] == "old_marker" for row in self.store.list_journal(50)))
        self.assertEqual(self.store.get_task(terminal["id"])["status"], "completed")

    def test_retention_clears_old_pending_remote_reply_copy_and_preserves_backup(self) -> None:
        self.store.begin_remote_inbound_event("telegram", "retention-update-2", "retention-tg-session")
        self.store.save_remote_inbound_reply(
            "telegram", "retention-update-2", "Old remote request.", "Old pending reply copy."
        )
        old = "2020-01-01T00:00:00+00:00"
        with self.store._connection() as connection:
            with connection:
                connection.execute(
                    "UPDATE messages SET created_at = ? WHERE channel = 'telegram' AND session_id = ?",
                    (old, "retention-tg-session"),
                )
                connection.execute(
                    "UPDATE sessions SET updated_at = ? WHERE channel = 'telegram' AND session_id = ?",
                    (old, "retention-tg-session"),
                )
                connection.execute(
                    "UPDATE remote_inbound_events SET updated_at = ? WHERE channel = 'telegram' AND external_id = ?",
                    (old, "retention-update-2"),
                )

        plan = {"chat_days": 30, "journal_days": None, "audit_days": None, "terminal_task_days": None}
        preview = self.store.preview_retention(plan)
        self.assertEqual(preview["chat_messages"], 2)
        self.assertEqual(preview["remote_pending_events"], 1)
        self.assertEqual(preview["remote_reply_texts"], 1)

        result = self.store.apply_retention(plan)
        self.assertEqual(result["deleted"]["remote_pending_events"], 1)
        self.assertEqual(result["deleted"]["remote_reply_texts"], 1)
        event = self.store.get_remote_inbound_event("telegram", "retention-update-2")
        self.assertEqual(event["status"], "closed")
        self.assertIsNone(event["reply_text"])

        backup = sqlite3.connect(self.store._backup_path(result["backup_id"]))
        try:
            status, reply_text = backup.execute(
                "SELECT status, reply_text FROM remote_inbound_events WHERE channel = 'telegram' AND external_id = ?",
                ("retention-update-2",),
            ).fetchone()
            self.assertEqual(status, "reply_ready")
            self.assertEqual(reply_text, "Old pending reply copy.")
        finally:
            backup.close()

    def test_memory_keeps_provenance_and_can_be_updated_or_deleted(self) -> None:
        item = self.store.add_memory(
            kind="preference",
            content="Отвечать по-русски",
            provenance_type="owner_statement",
            source_ref=None,
            status="candidate",
            confidence=0.6,
            privacy_class="private",
            tags=["language"],
        )
        self.assertEqual(item["provenance_type"], "owner_statement")
        self.assertEqual(item["status"], "candidate")
        self.assertEqual(item["tags"], ["language"])
        updated = self.store.update_memory(item["id"], {"status": "confirmed", "confidence": 1.0})
        self.assertEqual(updated["status"], "confirmed")
        self.assertIsNotNone(updated["verified_at"])
        revised = self.store.update_memory(item["id"], {"content": "New wording needs review"})
        self.assertEqual(revised["status"], "candidate")
        self.assertIsNone(revised["verified_at"])
        self.assertTrue(self.store.delete_memory(item["id"]))
        self.assertIsNone(self.store.get_memory(item["id"]))

    def test_knowledge_fts_search_and_delete(self) -> None:
        item = self.store.add_knowledge(
            title="Ollama local setup",
            content="Локальный поиск FTS5 хранит заметки и точные источники.",
            source_type="owner_note",
            source_ref="test://local",
        )
        results = self.store.search_knowledge("локальный поиск")
        self.assertEqual([row["id"] for row in results], [item["id"]])
        verified = self.store.update_knowledge(item["id"], {"status": "verified"})
        self.assertEqual(verified["status"], "verified")
        self.assertIsNotNone(verified["verified_at"])
        revised = self.store.update_knowledge(item["id"], {"content": "Перепроверенная новая заметка"})
        self.assertEqual(revised["status"], "candidate")
        self.assertIsNone(revised["verified_at"])
        self.assertEqual(self.store.search_knowledge("локальный поиск"), [])
        self.assertEqual(len(self.store.search_knowledge("новая заметка")), 1)
        self.assertTrue(self.store.delete_knowledge(item["id"]))
        self.assertEqual(self.store.search_knowledge("новая заметка"), [])

    def test_external_knowledge_requires_confirmed_storage_rights(self) -> None:
        with self.assertRaises(ValueError):
            self.store.add_knowledge(
                title="External result",
                content="temporary result",
                source_type="external_search",
                source_ref="https://example.invalid",
                storage_permission="unknown",
            )

    def test_interactive_work_preempts_the_next_background_step(self) -> None:
        scheduler = ResourceScheduler()
        background_started = threading.Event()
        background_interrupted = threading.Event()
        interactive_done = threading.Event()
        order: list[str] = []

        def background_step(interrupt: threading.Event) -> None:
            background_started.set()
            if interrupt.wait(timeout=2):
                background_interrupted.set()
            order.append("background-checkpoint")

        background_thread = threading.Thread(target=lambda: scheduler.run_background(background_step))
        background_thread.start()
        self.assertTrue(background_started.wait(timeout=1))

        def interactive_step() -> None:
            order.append("interactive")
            interactive_done.set()

        interactive_thread = threading.Thread(target=lambda: scheduler.run_interactive(interactive_step))
        interactive_thread.start()
        self.assertTrue(background_interrupted.wait(timeout=1))
        self.assertTrue(interactive_done.wait(timeout=1))
        background_thread.join(timeout=1)
        interactive_thread.join(timeout=1)
        self.assertFalse(background_thread.is_alive())
        self.assertFalse(interactive_thread.is_alive())
        self.assertEqual(order, ["background-checkpoint", "interactive"])
        self.assertIsNone(scheduler.active_kind)
        scheduler.close()

    def test_scheduler_defers_background_work_while_interactive_is_active(self) -> None:
        scheduler = ResourceScheduler()
        started = threading.Event()
        release = threading.Event()

        def interactive_step() -> None:
            started.set()
            release.wait(timeout=2)

        thread = threading.Thread(target=lambda: scheduler.run_interactive(interactive_step))
        thread.start()
        self.assertTrue(started.wait(timeout=1))
        with self.assertRaises(BackgroundDeferred):
            scheduler.run_background(lambda interrupt: None)
        release.set()
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
        scheduler.close()

    def test_default_search_provider_is_disabled_and_request_is_bounded(self) -> None:
        request = SearchRequest("  public market research  ", max_results=3, language="en")
        self.assertEqual(request.query, "public market research")
        with self.assertRaises(ValueError):
            SearchRequest(" ")
        with self.assertRaises(ValueError):
            SearchRequest("query", max_results=21)
        provider = DisabledSearchProvider()
        with self.assertRaises(SearchUnavailable):
            provider.search(request)
        provider.close()

        class FixtureSearchProvider:
            provider_id = "fixture"

            def search(self, search_request: SearchRequest) -> SearchResponse:
                self.last_query = search_request.query
                return SearchResponse(
                    provider_id=self.provider_id,
                    results=(SearchResult("Fixture", "https://example.test/", "Offline test result"),),
                    storage_permission="temporary",
                )

            def close(self) -> None:
                pass

        fixture = FixtureSearchProvider()
        self.assertIsInstance(fixture, SearchProvider)
        response = fixture.search(request)
        self.assertEqual(fixture.last_query, request.query)
        self.assertEqual(response.results[0].title, "Fixture")
        self.assertEqual(response.storage_permission, "temporary")

    def test_task_runner_resumes_checkpoint_and_ignores_unregistered_types(self) -> None:
        scheduler = ResourceScheduler()
        self.addCleanup(scheduler.close)
        unsupported = self.store.create_task("research.live", "Unregistered work", priority=100)
        supported = self.store.create_task("fixture.checkpoint", "Fixture checkpoint", priority=1)
        observed_checkpoints: list[dict[str, object]] = []

        def step(task: dict[str, object], _interrupt: threading.Event) -> TaskStepResult:
            checkpoint = task["checkpoint"]
            self.assertIsInstance(checkpoint, dict)
            observed_checkpoints.append(checkpoint)
            if not checkpoint:
                return TaskStepResult({"step": 1}, complete=False)
            return TaskStepResult({"step": 2}, complete=True)

        runner = TaskRunner(self.store, scheduler, handlers={"fixture.checkpoint": step})
        self.assertEqual(runner.registered_task_types, ("fixture.checkpoint",))
        self.assertTrue(runner.run_once())
        deferred = self.store.get_task(supported["id"])
        self.assertEqual(deferred["status"], "queued")
        self.assertEqual(deferred["checkpoint"], {"step": 1})
        self.assertTrue(runner.run_once())
        completed = self.store.get_task(supported["id"])
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["checkpoint"], {"step": 2})
        self.assertEqual(observed_checkpoints, [{}, {"step": 1}])
        self.assertEqual(self.store.get_task(unsupported["id"])["status"], "queued")
        self.assertEqual(runner.snapshot()["last_step_result"], "completed")
        self.assertFalse(runner.run_once())

    def test_task_runner_checkpoints_before_yielding_to_interactive_work(self) -> None:
        scheduler = ResourceScheduler()
        self.addCleanup(scheduler.close)
        task = self.store.create_task("fixture.yield", "Yield fixture")
        step_started = threading.Event()
        interactive_finished = threading.Event()
        observed_at_yield: list[tuple[str, dict[str, object]]] = []
        outcomes: list[bool] = []

        def step(_task: dict[str, object], interrupt: threading.Event) -> TaskStepResult:
            step_started.set()
            self.assertTrue(interrupt.wait(timeout=2))
            return TaskStepResult({"phase": "yielded"}, complete=False)

        runner = TaskRunner(self.store, scheduler, handlers={"fixture.yield": step})
        worker = threading.Thread(target=lambda: outcomes.append(runner.run_once()))
        worker.start()
        self.assertTrue(step_started.wait(timeout=1))
        def observe_interactive() -> None:
            scheduler.run_interactive(
                lambda: observed_at_yield.append(
                    (self.store.get_task(task["id"])["status"], self.store.get_task(task["id"])["checkpoint"])
                )
            )
            interactive_finished.set()

        interactive = threading.Thread(target=observe_interactive)
        interactive.start()
        self.assertTrue(interactive_finished.wait(timeout=1))
        worker.join(timeout=1)
        interactive.join(timeout=1)
        self.assertFalse(worker.is_alive())
        self.assertFalse(interactive.is_alive())
        self.assertEqual(outcomes, [True])
        deferred = self.store.get_task(task["id"])
        self.assertEqual(deferred["status"], "queued")
        self.assertEqual(deferred["checkpoint"], {"phase": "yielded"})
        self.assertEqual(observed_at_yield, [("queued", {"phase": "yielded"})])
        self.assertEqual(runner.snapshot()["last_step_result"], "checkpointed_and_deferred")

    def test_task_queue_claims_one_task_and_saves_checkpoint(self) -> None:
        low = self.store.create_task("maintenance", "Low priority", priority=1)
        high = self.store.create_task("research", "High priority", priority=10)
        claimed = self.store.claim_next_task()
        self.assertEqual(claimed["id"], high["id"])
        self.assertEqual(claimed["status"], "running")
        self.assertIsNone(self.store.claim_next_task())
        checkpointed = self.store.save_checkpoint(high["id"], {"step": 2, "cursor": "source-1"})
        self.assertEqual(checkpointed["checkpoint"]["step"], 2)
        with self.assertRaises(ValueError):
            self.store.save_checkpoint(high["id"], {"api_token": "secret"})
        with self.assertRaises(ValueError):
            self.store.save_checkpoint(high["id"], {"path": "C:\\Users\\owner\\private.txt"})
        paused = self.store.set_task_status(high["id"], "pause")
        self.assertEqual(paused["status"], "paused")
        resumed = self.store.set_task_status(high["id"], "resume")
        self.assertEqual(resumed["status"], "queued")
        claimed_again = self.store.claim_next_task()
        self.assertEqual(claimed_again["id"], high["id"])
        completed = self.store.set_task_status(high["id"], "complete")
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(self.store.get_task(low["id"])["status"], "queued")

    def test_audit_events_contain_metadata_not_message_body(self) -> None:
        session = uuid4()
        marker = "private body marker"
        self.orchestrator.reply(Channel.LOCAL, session, marker)
        events = self.store.audit_events(Channel.LOCAL, str(session))
        self.assertEqual(len(events), 1)
        self.assertEqual(set(events[0]), {"created_at", "event", "channel", "session_id", "outcome"})
        self.assertNotIn(marker, str(events))

    def test_journal_redacts_known_credentials_and_private_paths(self) -> None:
        entry = self.store.add_journal_entry(
            "manual",
            r"Bearer abcdefghijklmnop123456 C:\Users\owner\private.txt",
            "http://127.0.0.1:8000/private",
        )
        self.assertIn("[REDACTED]", entry["summary"])
        self.assertIn("[LOCAL PATH REDACTED]", entry["summary"])
        self.assertNotIn("private.txt", entry["summary"])
        self.assertIsNone(entry["source_ref"])

    def test_unversioned_v01_schema_upgrade_preserves_chat_and_audit(self) -> None:
        legacy_path = Path(self.temp.name) / "legacy-v01.sqlite3"
        session = str(uuid4())
        connection = sqlite3.connect(legacy_path)
        connection.executescript(
            """CREATE TABLE sessions (
                   channel TEXT NOT NULL, session_id TEXT NOT NULL, created_at TEXT NOT NULL,
                   updated_at TEXT NOT NULL, PRIMARY KEY (channel, session_id));
               CREATE TABLE messages (
                   id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, session_id TEXT NOT NULL,
                   role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL);
               CREATE TABLE audit_events (
                   id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, event TEXT NOT NULL,
                   channel TEXT NOT NULL, session_id TEXT NOT NULL, outcome TEXT NOT NULL);
               INSERT INTO sessions VALUES ('local', '""" + session + """', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
               INSERT INTO messages (channel, session_id, role, content, created_at) VALUES
                   ('local', '""" + session + """', 'user', 'keep this', '2026-01-01T00:00:00+00:00'),
                   ('local', '""" + session + """', 'assistant', 'preserved', '2026-01-01T00:00:00+00:00');
               INSERT INTO audit_events (created_at, event, channel, session_id, outcome)
                   VALUES ('2026-01-01T00:00:00+00:00', 'chat_completed', 'local', '""" + session + """', 'ok');"""
        )
        connection.commit()
        connection.close()

        legacy_store = SQLiteStore(legacy_path)
        legacy_store.initialize()
        self.assertEqual(
            legacy_store.get_history(Channel.LOCAL, session, 5),
            [{"role": "user", "content": "keep this"}, {"role": "assistant", "content": "preserved"}],
        )
        self.assertEqual(len(legacy_store.audit_events(Channel.LOCAL, session)), 1)
        self.assertEqual(legacy_store.list_tasks(None), [])
        legacy_store.initialize()
        self.assertEqual(legacy_store.get_history(Channel.LOCAL, session, 5)[0]["content"], "keep this")

    def test_task_restart_preserves_checkpoint_and_pauses_orphan(self) -> None:
        task = self.store.create_task("research", "Checkpoint test")
        claimed = self.store.claim_next_task()
        self.assertEqual(claimed["id"], task["id"])
        self.store.save_checkpoint(task["id"], {"step": 3, "cursor": "source-2"})
        self.store.initialize()
        recovered = self.store.get_task(task["id"])
        self.assertEqual(recovered["status"], "paused")
        self.assertEqual(recovered["checkpoint"]["step"], 3)
        self.assertEqual(recovered["error_code"], "interrupted_by_restart")
        resumed = self.store.set_task_status(task["id"], "resume")
        self.assertEqual(resumed["status"], "queued")
        self.assertIsNone(resumed["error_code"])

    def test_newer_schema_version_is_not_silently_downgraded(self) -> None:
        with closing(sqlite3.connect(self.settings.database_path)) as connection:
            with connection:
                connection.execute("UPDATE schema_meta SET value = '99' WHERE key = 'schema_version'")
        with self.assertRaises(RuntimeError):
            self.store.initialize()
        with closing(sqlite3.connect(self.settings.database_path)) as connection:
            value = connection.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
        self.assertEqual(value, "99")


if __name__ == "__main__":
    unittest.main()
