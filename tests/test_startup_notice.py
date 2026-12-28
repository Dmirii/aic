from __future__ import annotations

import asyncio
import json
import os
import unittest
from unittest import mock

import httpx

from app.settings import Settings
from app.startup_notice import StartupSnapshot, build_startup_notice, send_startup_notice

TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdef"


def _snapshot(**overrides) -> StartupSnapshot:
    base = dict(
        started_at="2026-12-24 10:00 UTC",
        work_cycle_enabled=True,
        runner_running=True,
        interval_seconds=60.0,
        model_name="qwen3.5:9b",
        model_ready=True,
        active_items=2,
        paused_items=1,
        awaiting_items=0,
    )
    base.update(overrides)
    return StartupSnapshot(**base)


class StartupNoticeTextTests(unittest.TestCase):
    def test_notice_contains_states_and_counters_without_token(self) -> None:
        text = build_startup_notice(_snapshot())
        self.assertIn("AIC запущен", text)
        self.assertIn("qwen3.5:9b — доступна", text)
        self.assertIn("активных: 2", text)
        self.assertIn("на паузе: 1", text)
        self.assertIn("каждые 60 с", text)
        self.assertNotIn(TOKEN, text)

    def test_notice_warns_when_model_or_cycle_is_down(self) -> None:
        text = build_startup_notice(
            _snapshot(model_ready=False, work_cycle_enabled=False, runner_running=False)
        )
        self.assertIn("НЕ доступна", text)
        self.assertIn("аварийная остановка", text)
        self.assertIn("не работает", text)


class StartupNoticeSendTests(unittest.TestCase):
    def test_sends_to_each_allowed_user_once(self) -> None:
        sent_chat_ids: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertIn(f"/bot{TOKEN}/sendMessage", str(request.url))
            body = json.loads(request.content)
            sent_chat_ids.append(body["chat_id"])
            return httpx.Response(200, json={"ok": True, "result": {}})

        async def run() -> int:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await send_startup_notice(TOKEN, {42, 7, 42}, "hello", client=client)

        self.assertEqual(asyncio.run(run()), 2)
        self.assertEqual(sorted(sent_chat_ids), [7, 42])

    def test_failure_is_contained_and_does_not_raise(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline")

        async def run() -> int:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await send_startup_notice(TOKEN, {42}, "hello", client=client)

        self.assertEqual(asyncio.run(run()), 0)

    def test_rejected_message_is_counted_as_not_sent(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"ok": False, "description": "bad request"})

        async def run() -> int:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await send_startup_notice(TOKEN, {42}, "hello", client=client)

        self.assertEqual(asyncio.run(run()), 0)


class StartupNoticeSettingsTests(unittest.TestCase):
    def test_disabled_by_default(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AIC_TELEGRAM_STARTUP_NOTICE", None)
            self.assertFalse(Settings.from_env().telegram_startup_notice_enabled)

    def test_requires_telegram_bot_and_allowlist(self) -> None:
        env = {"AIC_TELEGRAM_STARTUP_NOTICE": "true", "AIC_TELEGRAM_BOT_TOKEN": "", "AIC_TELEGRAM_ALLOWED_USER_IDS": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            with self.assertRaisesRegex(ValueError, "AIC_TELEGRAM_STARTUP_NOTICE requires"):
                Settings.from_env()


if __name__ == "__main__":
    unittest.main()


class StartupNoticeWiringTests(unittest.TestCase):
    """The notice is scheduled from the app lifespan and built from real store counters."""

    def test_lifespan_sends_snapshot_to_allowlist(self) -> None:
        import dataclasses
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from unittest.mock import AsyncMock, patch

        from app.api import create_app
        from app.database import SQLiteStore
        from app.settings import Settings

        class FakeModel:
            def chat(self, messages):  # pragma: no cover - not called here
                return "stub"

            def model_available(self) -> bool:
                return False

            def current_model(self) -> str:
                return "qwen3.5:9b"

            def close(self) -> None:
                pass

        with TemporaryDirectory() as tmp:
            base = Settings.from_env()
            settings = dataclasses.replace(
                base,
                database_path=Path(tmp) / "aic.sqlite3",
                telegram_bot_token=TOKEN,
                telegram_allowed_user_ids=frozenset({42}),
                telegram_owner_user_ids=frozenset({42}),
                telegram_startup_notice_enabled=True,
                telegram_voice_replies_enabled=False,
            )
            store = SQLiteStore(settings.database_path)
            sender = AsyncMock(return_value=1)
            with patch("app.api.send_startup_notice", sender), patch(
                "app.api.RemoteChannelService.start", AsyncMock(return_value=None)
            ), patch("app.api.RemoteChannelService.stop", AsyncMock(return_value=None)):
                app = create_app(settings, store, FakeModel())

                async def scenario() -> None:
                    async with app.router.lifespan_context(app):
                        for _ in range(100):
                            if sender.await_count:
                                break
                            await asyncio.sleep(0.05)

                asyncio.run(scenario())

            self.assertEqual(sender.await_count, 1)
            token_arg, users_arg, text_arg = sender.await_args.args
            self.assertEqual(token_arg, TOKEN)
            self.assertEqual(set(users_arg), {42})
            self.assertIn("AIC запущен", text_arg)
            self.assertIn("НЕ доступна", text_arg)
            self.assertIn("активных: 0", text_arg)
            self.assertNotIn(TOKEN, text_arg)
