from __future__ import annotations

from collections import deque
from hashlib import sha256
from threading import Lock
import time
from typing import Any

from .channels import Channel
from .database import SQLiteStore
from .orchestrator import Orchestrator


class SlidingWindowRateLimiter:
    """Small in-memory per-contact limiter; keys should already be pseudonymous."""

    def __init__(self, maximum: int, window_seconds: float = 60.0) -> None:
        if isinstance(maximum, bool) or not isinstance(maximum, int) or maximum < 1:
            raise ValueError("Rate limit must be a positive integer.")
        if window_seconds <= 0:
            raise ValueError("Rate-limit window must be positive.")
        self.maximum = maximum
        self.window_seconds = float(window_seconds)
        self._events: dict[str, deque[float]] = {}
        self._lock = Lock()

    def allow(self, key: str) -> bool:
        if not isinstance(key, str) or not key or len(key) > 128:
            return False
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            events = self._events.setdefault(key, deque())
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= self.maximum:
                return False
            events.append(now)
            if len(self._events) > 2048:
                self._events = {
                    contact: recent
                    for contact, recent in self._events.items()
                    if recent and recent[-1] > cutoff
                }
            return True


def pseudonymous_key(namespace: str, value: str, *, length: int = 32) -> str:
    digest = sha256(f"{namespace}:{value}".encode("utf-8")).hexdigest()
    return f"{namespace[:3]}-{digest[:length]}"


def content_hash(value: str, *, length: int = 16) -> str:
    return sha256(value.encode("utf-8")).hexdigest()[:length]


def clip_text(value: str, maximum: int) -> str:
    text = value.strip()
    if len(text) <= maximum:
        return text
    return text[: maximum - 1].rstrip() + "…"


class RemoteConversationProcessor:
    """Generate a text reply and atomically pair it with a dedupe record."""

    def __init__(
        self,
        store: SQLiteStore,
        orchestrator: Orchestrator,
        rate_limiter: SlidingWindowRateLimiter,
    ) -> None:
        self.store = store
        self.orchestrator = orchestrator
        self.rate_limiter = rate_limiter

    def begin_event(
        self,
        channel: Channel,
        *,
        external_id: str,
        session_id: str,
        contact_key: str,
    ) -> dict[str, Any] | None:
        if channel not in {Channel.TELEGRAM, Channel.MAILRU}:
            raise ValueError("Only remote channels are supported here.")
        existing = self.store.get_remote_inbound_event(channel.value, external_id)
        if existing is not None and existing["status"] in {"sent", "closed", "reply_ready"}:
            return existing
        if existing is None and not self.rate_limiter.allow(contact_key):
            return None
        return self.store.begin_remote_inbound_event(channel.value, external_id, session_id)

    def finish_reply(
        self,
        channel: Channel,
        *,
        external_id: str,
        session_id: str,
        user_message: str,
        untrusted_context: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        if channel not in {Channel.TELEGRAM, Channel.MAILRU}:
            raise ValueError("Only remote channels are supported here.")
        event = self.store.get_remote_inbound_event(channel.value, external_id)
        if event is None or event["session_id"] != session_id:
            raise ValueError("Remote inbound event is not registered.")
        if event["status"] in {"sent", "closed", "reply_ready"}:
            return event
        try:
            if channel == Channel.TELEGRAM:
                telegram_draft = getattr(self.orchestrator, "draft_telegram_reply_with_search", None)
            else:
                telegram_draft = None
            if callable(telegram_draft) and untrusted_context is None:
                reply_text = telegram_draft(session_id, user_message)
            else:
                reply_text = self.orchestrator.draft_reply(
                    channel,
                    session_id,
                    user_message,
                    untrusted_context=untrusted_context,
                )
            self.store.save_remote_inbound_reply(
                channel.value,
                external_id,
                user_message,
                reply_text,
            )
        except Exception:
            try:
                self.store.fail_remote_inbound_event(channel.value, external_id)
            except Exception:
                pass
            raise
        saved = self.store.get_remote_inbound_event(channel.value, external_id)
        if saved is None:
            raise RuntimeError("Remote reply could not be prepared.")
        return saved

    def prepare_reply(
        self,
        channel: Channel,
        *,
        external_id: str,
        session_id: str,
        contact_key: str,
        user_message: str,
    ) -> dict[str, Any] | None:
        event = self.begin_event(
            channel,
            external_id=external_id,
            session_id=session_id,
            contact_key=contact_key,
        )
        if event is None or event["status"] in {"sent", "closed", "reply_ready"}:
            return event
        return self.finish_reply(
            channel,
            external_id=external_id,
            session_id=session_id,
            user_message=user_message,
        )
