from __future__ import annotations

import asyncio
import json
import unicodedata
from typing import Any

import httpx

from .channels import Channel
from .database import SQLiteStore
from .remote_common import RemoteConversationProcessor, clip_text, pseudonymous_key
from .settings import Settings
from .tts import MAX_OPUS_BYTES, SpeechSynthesisUnavailable, SpeechSynthesizer


_TEXT_MESSAGE_FIELDS = frozenset(
    {"message_id", "date", "chat", "from", "text", "entities", "link_preview_options"}
)


def _clip_telegram_text(value: str, maximum: int = 4000) -> str:
    """Remove non-printable controls and keep outbound plain text within Telegram's limit."""
    cleaned = "".join(
        char for char in str(value)
        if char in (chr(10), chr(9)) or unicodedata.category(char) not in {"Cc", "Cs"}
    )
    return clip_text(cleaned, maximum) or "I could not generate a text reply."


def _clip_telegram_caption(value: str, maximum_utf16_units: int = 1024) -> str:
    """Clip a plain caption to Telegram's UTF-16-based entity limit."""
    if maximum_utf16_units < 1:
        return ""
    cleaned = _clip_telegram_text(value, 4000)
    if len(cleaned.encode("utf-16-le")) // 2 <= maximum_utf16_units:
        return cleaned
    remaining = maximum_utf16_units - 1
    kept: list[str] = []
    for character in cleaned:
        units = 2 if ord(character) > 0xFFFF else 1
        if units > remaining:
            break
        kept.append(character)
        remaining -= units
    return "".join(kept).rstrip() + "…"


class TelegramBotAdapter:
    """Private-chat Telegram Bot API adapter using outbound long polling only."""

    def __init__(
        self,
        settings: Settings,
        store: SQLiteStore,
        processor: RemoteConversationProcessor,
        *,
        client: httpx.AsyncClient | None = None,
        long_poll_seconds: int = 25,
        speech_synthesizer: SpeechSynthesizer | None = None,
    ) -> None:
        if not settings.telegram_bot_token or not settings.telegram_allowed_user_ids:
            raise ValueError("Telegram token and a non-empty user allowlist are required.")
        self._token = settings.telegram_bot_token
        self._allowed_user_ids = settings.telegram_allowed_user_ids
        self._settings = settings
        self._store = store
        self._processor = processor
        self._speech_synthesizer = (
            speech_synthesizer
            if settings.telegram_voice_replies_enabled and speech_synthesizer is not None
            else None
        )
        self._long_poll_seconds = max(1, min(int(long_poll_seconds), 50))
        self._owns_client = client is None
        timeout = httpx.Timeout(connect=5.0, read=self._long_poll_seconds + 10.0, write=5.0, pool=5.0)
        self._http = client or httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        )
        self._running = False
        self._last_result = "idle"

    @property
    def name(self) -> str:
        return "telegram"

    def snapshot(self) -> dict[str, Any]:
        return {
            "configured": True,
            "running": self._running,
            "transport": "long_polling",
            "text_only": self._speech_synthesizer is None,
            "voice_replies_enabled": self._speech_synthesizer is not None,
                "voice_engine": (
                    getattr(self._speech_synthesizer, "engine_name", "local_voice")
                    if self._speech_synthesizer is not None
                    else "disabled"
                ),
            "last_result": self._last_result,
        }

    async def run(self, stop_event: asyncio.Event) -> None:
        self._running = True
        state = self._store.get_remote_channel_state("telegram")
        offset = state.get("offset")
        backoff = 2.0
        try:
            while not stop_event.is_set():
                try:
                    updates = await self._get_updates(offset)
                    self._last_result = "connected"
                    backoff = 2.0
                    for update in updates:
                        if stop_event.is_set():
                            break
                        update_id = update.get("update_id")
                        if isinstance(update_id, bool) or not isinstance(update_id, int) or update_id < 0:
                            self._last_result = "invalid_update"
                            continue
                        try:
                            processed = await self._process_update(update)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            processed = False
                            self._last_result = "temporarily_unavailable"
                        if not processed:
                            break
                        offset = max(offset or 0, update_id + 1)
                        self._store.set_remote_channel_state("telegram", {"offset": offset})
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self._last_result = "temporarily_unavailable"
                    await self._wait_or_stop(stop_event, backoff)
                    backoff = min(30.0, backoff * 2.0)
        finally:
            self._running = False

    async def _get_updates(self, offset: int | None) -> list[dict[str, Any]]:
        params: dict[str, str | int] = {
            "timeout": self._long_poll_seconds,
            "allowed_updates": json.dumps(["message"], separators=(",", ":")),
        }
        if offset is not None:
            params["offset"] = offset
        response = await self._http.get(
            f"https://api.telegram.org/bot{self._token}/getUpdates",
            params=params,
            timeout=self._long_poll_seconds + 10.0,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise ValueError("Telegram returned an unexpected response.")
        updates = payload.get("result")
        if not isinstance(updates, list) or len(updates) > 100:
            raise ValueError("Telegram returned an invalid update batch.")
        return [item for item in updates if isinstance(item, dict)]

    async def _process_update(self, update: dict[str, Any]) -> bool:
        message = update.get("message")
        if not isinstance(message, dict):
            return True
        sender = message.get("from")
        chat = message.get("chat")
        if not isinstance(sender, dict) or not isinstance(chat, dict):
            return True
        user_id = sender.get("id")
        chat_id = chat.get("id")
        if (
            isinstance(user_id, bool)
            or not isinstance(user_id, int)
            or user_id <= 0
            or isinstance(chat_id, bool)
            or not isinstance(chat_id, int)
            or chat_id != user_id
            or chat.get("type") != "private"
            or sender.get("is_bot") is True
            or user_id not in self._allowed_user_ids
        ):
            return True

        text = message.get("text")
        if (
            not isinstance(text, str)
            or not text.strip()
            or not set(message).issubset(_TEXT_MESSAGE_FIELDS)
        ):
            return True
        if text.lstrip().startswith("/"):
            await self._send_text(chat_id, "Команды и вложения не поддерживаются. Отправьте обычное текстовое сообщение.")
            return True
        if len(text) > self._settings.max_input_chars:
            await self._send_text(chat_id, "Сообщение превышает допустимый лимит длины.")
            return True

        update_id = update.get("update_id")
        if isinstance(update_id, bool) or not isinstance(update_id, int) or update_id < 0:
            return True
        session_id = pseudonymous_key("tg", str(user_id))
        contact_key = pseudonymous_key("rate", f"telegram:{user_id}")
        event = await asyncio.to_thread(
            self._processor.prepare_reply,
            Channel.TELEGRAM,
            external_id=str(update_id),
            session_id=session_id,
            contact_key=contact_key,
            user_message=clip_text(text, self._settings.max_input_chars),
        )
        if event is None or event["status"] in {"sent", "closed"}:
            return True
        reply_text = event.get("reply_text")
        if event["status"] != "reply_ready" or not isinstance(reply_text, str) or not reply_text:
            return False
        safe_reply = _clip_telegram_text(reply_text)
        if self._speech_synthesizer is None:
            await self._send_text(chat_id, safe_reply)
        else:
            try:
                voice = await asyncio.to_thread(self._speech_synthesizer.synthesize, safe_reply)
            except SpeechSynthesisUnavailable:
                voice = None
                self._last_result = "voice_unavailable_text_fallback"
            if (
                not isinstance(voice, bytes)
                or len(voice) < 64
                or len(voice) > MAX_OPUS_BYTES
                or not voice.startswith(b"OggS")
                or b"OpusHead" not in voice[:256]
            ):
                self._last_result = "voice_unavailable_text_fallback"
                await self._send_text(chat_id, safe_reply)
            elif not await self._send_voice(chat_id, safe_reply, voice):
                self._last_result = "voice_rejected_text_fallback"
                await self._send_text(chat_id, safe_reply)
        await asyncio.to_thread(self._store.mark_remote_inbound_sent, "telegram", str(update_id))
        return True

    async def _send_voice(self, chat_id: int, text: str, voice: bytes) -> bool:
        response = await self._http.post(
            f"https://api.telegram.org/bot{self._token}/sendVoice",
            data={"chat_id": str(chat_id), "caption": _clip_telegram_caption(text, 1024)},
            files={"voice": ("aic-reply.ogg", voice, "audio/ogg")},
        )
        try:
            payload = response.json()
        except ValueError:
            response.raise_for_status()
            raise ValueError("Telegram returned an invalid voice response.") from None
        if isinstance(payload, dict) and payload.get("ok") is True and response.status_code < 400:
            return True
        error_code = payload.get("error_code") if isinstance(payload, dict) else None
        description = payload.get("description", "") if isinstance(payload, dict) else ""
        voice_related_error = (
            isinstance(description, str)
            and any(word in description.lower() for word in ("voice", "opus", "ogg", "audio"))
        )
        if error_code in {400, 403} and voice_related_error:
            return False
        response.raise_for_status()
        raise ValueError("Telegram did not accept the voice reply.")

    async def _send_text(self, chat_id: int, text: str) -> None:
        response = await self._http.post(
            f"https://api.telegram.org/bot{self._token}/sendMessage",
            json={"chat_id": chat_id, "text": _clip_telegram_text(text)},
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise ValueError("Telegram did not accept the text reply.")

    @staticmethod
    async def _wait_or_stop(stop_event: asyncio.Event, seconds: float) -> None:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()
