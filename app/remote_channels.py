from __future__ import annotations

import asyncio
from typing import Any

from .database import SQLiteStore
from .mailru_adapter import MailruMailboxAdapter
from .orchestrator import Orchestrator
from .remote_common import RemoteConversationProcessor, SlidingWindowRateLimiter
from .settings import Settings
from .telegram_adapter import TelegramBotAdapter
from .tts import PiperVoiceSynthesizer, WindowsSystemVoiceSynthesizer


def _build_speech_synthesizer(settings: Settings) -> PiperVoiceSynthesizer | WindowsSystemVoiceSynthesizer:
    """Select the configured local speech engine: Windows SAPI by default, Piper on request."""
    if settings.tts_engine == "piper":
        return PiperVoiceSynthesizer(binary=settings.piper_binary, voice=settings.piper_voice or "")
    return WindowsSystemVoiceSynthesizer()


class RemoteChannelService:
    """Lifecycle manager for the explicitly configured outbound-polling adapters."""

    def __init__(
        self,
        settings: Settings,
        store: SQLiteStore,
        orchestrator: Orchestrator,
        *,
        image_search: Any = None,
        command_router: Any = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.orchestrator = orchestrator
        limiter = SlidingWindowRateLimiter(settings.remote_max_messages_per_minute)
        processor = RemoteConversationProcessor(store, orchestrator, limiter)
        adapters: list[Any] = []
        if settings.telegram_bot_token and settings.telegram_allowed_user_ids:
            speech_synthesizer = (
                _build_speech_synthesizer(settings) if settings.telegram_voice_replies_enabled else None
            )
            adapters.append(
                TelegramBotAdapter(
                    settings,
                    store,
                    processor,
                    speech_synthesizer=speech_synthesizer,
                    image_search=image_search,
                    command_router=command_router,
                )
            )
        if all(
            (
                settings.mailru_address,
                settings.mailru_app_password,
                settings.mailru_allowed_senders,
                settings.mailru_allowed_recipients,
            )
        ):
            adapters.append(MailruMailboxAdapter(settings, store, processor, command_router=command_router))
        self._adapters = adapters
        self._stop_event: asyncio.Event | None = None
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def enabled(self) -> bool:
        return bool(self._adapters)

    def has_adapter(self, name: str) -> bool:
        return any(adapter.name == name for adapter in self._adapters)

    def search_mailru(self, query: str) -> list[dict[str, str]]:
        """Run the adapter's bounded, read-only recent-message search."""
        for adapter in self._adapters:
            if adapter.name == "mailru":
                return adapter.search_recent_text(query, limit=5)
        raise RuntimeError("Mail.ru connector is not configured")

    def send_mailru(self, recipient: str, subject: str, text: str) -> None:
        """Send one step's mail through the configured Mail.ru adapter (allowlist and daily limit apply)."""
        for adapter in self._adapters:
            if adapter.name == "mailru":
                adapter.send_allowlisted(recipient, subject, text)
                return
        raise RuntimeError("Mail.ru connector is not configured")

    def snapshot(self) -> dict[str, dict[str, Any]]:
        snapshots = {adapter.name: adapter.snapshot() for adapter in self._adapters}
        for name in ("telegram", "mailru"):
            snapshots.setdefault(
                name,
                {
                    "configured": False,
                    "running": False,
                    "transport": "disabled",
                    "text_only": True,
                    "voice_replies_enabled": False,
                    "voice_engine": "disabled",
                    "voice_diagnostic": {
                        "stage": "disabled",
                        "code": "voice_disabled",
                        "outcome": "disabled",
                    },
                },
            )
        return snapshots

    async def start(self) -> None:
        if self._tasks:
            return
        self._stop_event = asyncio.Event()
        self._tasks = [
            asyncio.create_task(self._run_adapter(adapter), name=f"aic-{adapter.name}-adapter")
            for adapter in self._adapters
        ]

    async def _run_adapter(self, adapter: Any) -> None:
        if self._stop_event is None:
            return
        try:
            await adapter.run(self._stop_event)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Adapter errors are deliberately content-free and never print URLs,
            # mailbox addresses, tokens, message bodies, or transport exceptions.
            return

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        for adapter in self._adapters:
            close = getattr(adapter, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    pass
        self._stop_event = None
