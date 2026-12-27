"""Shared `/image` lookup for every channel: query check, daily quota and public image search.

The command is global; only delivery differs. Telegram sends photos (telegram_adapter);
chat and mail get a text list of image and page links built here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .channels import Channel
from .commands import CHANNEL_CHAT, CHANNEL_MAIL, CHANNEL_TELEGRAM
from .search_provider import ImageResult, SearchUnavailable

IMAGE_QUERY_MAX_CHARS = 200
TELEGRAM_QUOTA_EVENT = "telegram_photo"
TEXT_QUOTA_EVENT = "image_link"
_SESSION_LABEL = "image-command"
# Audit rows use the storage channel names (local, telegram, mailru); the router uses chat and mail.
_STORE_CHANNEL = {CHANNEL_CHAT: Channel.LOCAL, CHANNEL_TELEGRAM: Channel.TELEGRAM, CHANNEL_MAIL: Channel.MAILRU}


@dataclass(frozen=True)
class ImageLookup:
    error: str | None
    target: int
    candidates: tuple[ImageResult, ...]


def lookup_images(
    store: Any,
    settings: Any,
    image_search: Callable[[str, int], tuple[ImageResult, ...]] | None,
    query: str,
    channel: str,
) -> ImageLookup:
    """Validate the query, check the 24-hour quota for this channel and search once."""
    if not query:
        return ImageLookup("Напишите запрос после команды, например: /image ромашка", 0, ())
    if len(query) > IMAGE_QUERY_MAX_CHARS:
        return ImageLookup("Запрос для картинки слишком длинный.", 0, ())
    if image_search is None:
        return ImageLookup("Поиск картинок выключен в настройках AIC.", 0, ())
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
    event = TELEGRAM_QUOTA_EVENT if channel == CHANNEL_TELEGRAM else TEXT_QUOTA_EVENT
    store_channel = _STORE_CHANNEL[channel]
    used = store.count_outcome_events_since(event, store_channel, "sent", since)
    daily_limit = settings.image_daily_limit
    remaining = daily_limit - used
    if remaining <= 0:
        return ImageLookup(
            f"Лимит картинок на сутки исчерпан ({daily_limit} из {daily_limit}). Попробуйте позже.", 0, ()
        )
    target = min(remaining, settings.image_per_command)
    try:
        candidates = image_search(query, target + 3)
    except SearchUnavailable:
        return ImageLookup("Поиск картинок сейчас недоступен.", 0, ())
    if not candidates:
        return ImageLookup("Не нашёл подходящих картинок.", 0, ())
    return ImageLookup(None, target, tuple(candidates))


def image_text_reply(
    store: Any,
    settings: Any,
    image_search: Callable[[str, int], tuple[ImageResult, ...]] | None,
    query: str,
    channel: str,
) -> str:
    """Text reply for channels without photo delivery: numbered image and page links."""
    lookup = lookup_images(store, settings, image_search, query, channel)
    if lookup.error is not None:
        return lookup.error
    chosen = lookup.candidates[: lookup.target]
    lines = [f"Нашёл картинки по запросу «{query}»:"]
    for number, image in enumerate(chosen, start=1):
        store.record_event(TEXT_QUOTA_EVENT, _STORE_CHANNEL[channel], _SESSION_LABEL, "sent")
        lines.append(f"{number}. {image.title}\n   картинка: {image.image_url}\n   страница: {image.page_url}")
    return "\n".join(lines)
