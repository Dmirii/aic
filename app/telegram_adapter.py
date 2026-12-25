from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .channels import Channel
from .commands import CHANNEL_TELEGRAM, default_registry, parse_command
from .goal_service import describe_goal_result
from .database import SQLiteStore
from .remote_common import RemoteConversationProcessor, clip_text, pseudonymous_key
from .search_provider import ImageResult, SearchUnavailable
from .settings import Settings
from .tts import SpeechSynthesisUnavailable, SpeechSynthesizer, is_bounded_ogg_opus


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


IMAGE_QUERY_MAX_CHARS = 200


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
        image_search: Callable[[str, int], tuple[ImageResult, ...]] | None = None,
        goal_handler: Any = None,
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
        self._image_search = image_search
        self._commands = default_registry()
        self._goal_handler = goal_handler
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
        self._voice_diagnostic: dict[str, str | int] = (
            {"stage": "not_attempted", "code": "no_voice_attempt", "outcome": "not_attempted"}
            if self._speech_synthesizer is not None
            else {"stage": "disabled", "code": "voice_disabled", "outcome": "disabled"}
        )

    @property
    def name(self) -> str:
        return "telegram"

    def _set_voice_diagnostic(
        self,
        *,
        stage: str | None = None,
        code: str | None = None,
        outcome: str | None = None,
        exit_code: int | None = None,
    ) -> None:
        """Record closed-schema, content-free diagnostics; never retain raw errors."""
        for key, value, fallback in (
            ("stage", stage, "synthesis"),
            ("code", code, "speech_unavailable"),
            ("outcome", outcome, "in_progress"),
        ):
            if value is not None:
                self._voice_diagnostic[key] = (
                    value
                    if isinstance(value, str) and re.fullmatch(r"[a-z0-9_]{1,80}", value)
                    else fallback
                )
        if (
            isinstance(exit_code, int)
            and not isinstance(exit_code, bool)
            and -(2**31) <= exit_code <= 0xFFFFFFFF
        ):
            self._voice_diagnostic["exit_code"] = exit_code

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
            # This survives later successful getUpdates calls, unlike last_result.
            "voice_diagnostic": dict(self._voice_diagnostic),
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
        parsed = parse_command(text)
        if parsed is not None:
            name, args = parsed
            if name == "help" and self._commands.supports(name, CHANNEL_TELEGRAM):
                await self._send_text(chat_id, self._commands.help_text(CHANNEL_TELEGRAM))
                return True
            if name == "image" and self._commands.supports(name, CHANNEL_TELEGRAM):
                await self._handle_image_command(chat_id, user_id, args)
                return True
            if name == "goal" and self._commands.supports(name, CHANNEL_TELEGRAM):
                await self._handle_goal_command(chat_id, args)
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
            self._voice_diagnostic = {
                "stage": "synthesis",
                "code": "synthesis_started",
                "outcome": "in_progress",
            }
            synthesis_failed = False
            try:
                voice = await asyncio.to_thread(self._speech_synthesizer.synthesize, safe_reply)
            except SpeechSynthesisUnavailable as exc:
                voice = None
                synthesis_failed = True
                self._last_result = "voice_unavailable_text_fallback"
                self._set_voice_diagnostic(
                    stage=exc.stage,
                    code=exc.code,
                    outcome="text_fallback_pending",
                    exit_code=exc.exit_code,
                )
            except Exception:
                self._set_voice_diagnostic(
                    stage="synthesis",
                    code="synthesis_error",
                    outcome="synthesis_uncertain",
                )
                raise
            if synthesis_failed:
                await self._send_text(chat_id, safe_reply)
                self._set_voice_diagnostic(outcome="text_fallback_sent")
            elif not is_bounded_ogg_opus(voice):
                self._last_result = "voice_unavailable_text_fallback"
                self._set_voice_diagnostic(
                    stage="audio_validation",
                    code="invalid_ogg_opus",
                    outcome="text_fallback_pending",
                )
                await self._send_text(chat_id, safe_reply)
                self._set_voice_diagnostic(outcome="text_fallback_sent")
            else:
                self._voice_diagnostic = {
                    "stage": "telegram_send_voice",
                    "code": "send_voice_started",
                    "outcome": "in_progress",
                }
                try:
                    accepted = await self._send_voice(chat_id, safe_reply, voice)
                except Exception:
                    if (
                        self._voice_diagnostic["stage"] != "telegram_send_voice"
                        or self._voice_diagnostic["code"] == "send_voice_started"
                    ):
                        self._set_voice_diagnostic(
                            stage="telegram_send_voice",
                            code="send_voice_error",
                        )
                    self._set_voice_diagnostic(outcome="upload_uncertain")
                    raise
                if not accepted:
                    self._last_result = "voice_rejected_text_fallback"
                    self._set_voice_diagnostic(outcome="text_fallback_pending")
                    await self._send_text(chat_id, safe_reply)
                    self._set_voice_diagnostic(outcome="text_fallback_sent")
                else:
                    self._set_voice_diagnostic(code="voice_sent", outcome="voice_sent")
                    self._voice_diagnostic.pop("exit_code", None)
        await asyncio.to_thread(self._store.mark_remote_inbound_sent, "telegram", str(update_id))
        return True

    async def _send_voice(self, chat_id: int, text: str, voice: bytes) -> bool:
        try:
            response = await self._http.post(
                f"https://api.telegram.org/bot{self._token}/sendVoice",
                data={"chat_id": str(chat_id), "caption": _clip_telegram_caption(text, 1024)},
                files={"voice": ("aic-reply.ogg", voice, "audio/ogg")},
            )
        except httpx.TimeoutException:
            self._set_voice_diagnostic(
                stage="telegram_send_voice",
                code="send_voice_timeout",
            )
            raise
        except httpx.TransportError:
            self._set_voice_diagnostic(
                stage="telegram_send_voice",
                code="send_voice_network_error",
            )
            raise
        try:
            payload = response.json()
        except ValueError:
            self._set_voice_diagnostic(
                stage="telegram_send_voice",
                code="send_voice_invalid_response",
            )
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
            self._set_voice_diagnostic(
                stage="telegram_send_voice",
                code="voice_rejected",
            )
            return False
        if response.status_code >= 400:
            self._set_voice_diagnostic(
                stage="telegram_send_voice",
                code="send_voice_http_error",
            )
        else:
            self._set_voice_diagnostic(
                stage="telegram_send_voice",
                code="send_voice_unexpected_response",
            )
        response.raise_for_status()
        raise ValueError("Telegram did not accept the voice reply.")

    async def _handle_goal_command(self, chat_id: int, goal: str) -> None:
        if not goal:
            await self._send_text(chat_id, "Напишите цель после команды, например: /goal курс USD/RUB по вторникам")
            return
        if self._goal_handler is None:
            await self._send_text(chat_id, "Составление задач сейчас недоступно.")
            return
        try:
            result = await asyncio.to_thread(self._goal_handler, goal)
        except ValueError as exc:
            await self._send_text(chat_id, str(exc))
            return
        except Exception:  # noqa: BLE001 - the owner gets a safe message, never a trace
            await self._send_text(chat_id, "Не удалось составить план. Попробуйте позже.")
            return
        await self._send_text(chat_id, describe_goal_result(result))

    async def _handle_image_command(self, chat_id: int, user_id: int, query: str) -> None:
        if not query:
            await self._send_text(chat_id, "Напишите запрос после команды, например: /image ромашка")
            return
        if len(query) > IMAGE_QUERY_MAX_CHARS:
            await self._send_text(chat_id, "Запрос для картинки слишком длинный.")
            return
        if self._image_search is None:
            await self._send_text(chat_id, "Поиск картинок выключен в настройках AIC.")
            return
        since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
        used = await asyncio.to_thread(
            self._store.count_outcome_events_since, "telegram_photo", Channel.TELEGRAM, "sent", since
        )
        daily_limit = self._settings.image_daily_limit
        remaining = daily_limit - used
        if remaining <= 0:
            await self._send_text(
                chat_id,
                f"Лимит картинок на сутки исчерпан ({daily_limit} из {daily_limit}). Попробуйте позже.",
            )
            return
        target = min(remaining, self._settings.image_per_command)
        try:
            candidates = await asyncio.to_thread(self._image_search, query, target + 3)
        except SearchUnavailable:
            await self._send_text(chat_id, "Поиск картинок сейчас недоступен.")
            return
        if not candidates:
            await self._send_text(chat_id, "Не нашёл подходящих картинок.")
            return
        session_id = pseudonymous_key("tg", str(user_id))
        sent = 0
        for image in candidates:
            if sent >= target:
                break
            delivered = await self._send_photo(chat_id, image)
            await asyncio.to_thread(
                self._store.record_event,
                "telegram_photo",
                Channel.TELEGRAM,
                session_id,
                "sent" if delivered else "failed",
            )
            if delivered:
                sent += 1
        if sent == 0:
            await self._send_text(chat_id, "Не удалось отправить картинки: Telegram не смог загрузить найденные изображения.")

    async def _send_photo(self, chat_id: int, image: ImageResult) -> bool:
        caption = _clip_telegram_caption(f"{image.title}\n{image.page_url}")
        try:
            response = await self._http.post(
                f"https://api.telegram.org/bot{self._token}/sendPhoto",
                json={"chat_id": chat_id, "photo": image.image_url, "caption": caption},
            )
            payload = response.json() if response.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            return False
        return isinstance(payload, dict) and payload.get("ok") is True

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
