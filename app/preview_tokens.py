from __future__ import annotations

from threading import Lock
from time import monotonic
from typing import Generic, TypeVar
from secrets import token_urlsafe
from typing import Callable


T = TypeVar("T")


class PreviewTokens(Generic[T]):
    """Bounded, process-local, one-use approval tokens with a short lifetime."""

    def __init__(self, *, ttl_seconds: int = 600, max_entries: int = 20) -> None:
        self.ttl_seconds = max(30, ttl_seconds)
        self.max_entries = max(1, max_entries)
        self._lock = Lock()
        self._entries: dict[str, tuple[float, T]] = {}

    def issue(self, value: T) -> str:
        now = monotonic()
        with self._lock:
            self._purge_expired(now)
            while len(self._entries) >= self.max_entries:
                oldest = min(self._entries, key=lambda key: self._entries[key][0])
                del self._entries[oldest]
            token = token_urlsafe(32)
            self._entries[token] = (now, value)
            return token

    def take(self, token: str) -> T | None:
        now = monotonic()
        with self._lock:
            entry = self._entries.pop(token, None)
            if entry is None or now - entry[0] > self.ttl_seconds:
                return None
            return entry[1]

    def discard_where(self, predicate: Callable[[T], bool]) -> int:
        """Revoke pending entries matching a trusted in-process predicate."""
        with self._lock:
            matching = [token for token, (_, value) in self._entries.items() if predicate(value)]
            for token in matching:
                del self._entries[token]
        return len(matching)

    def _purge_expired(self, now: float) -> None:
        expired = [token for token, (created, _) in self._entries.items() if now - created > self.ttl_seconds]
        for token in expired:
            del self._entries[token]
