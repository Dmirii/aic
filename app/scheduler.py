from __future__ import annotations

from collections.abc import Callable
from threading import Condition, Event
from typing import TypeVar


T = TypeVar("T")


class BackgroundDeferred(RuntimeError):
    """A background step must checkpoint and wait for interactive capacity."""


class InteractiveModel:
    """A model view for interactive requests (goal planning from chat or the API).

    Its calls run through run_interactive, so they take priority over background steps.
    It exposes only what the planner uses: chat and model_available.
    """

    def __init__(self, provider, scheduler: "ResourceScheduler") -> None:
        self._provider = provider
        self._scheduler = scheduler

    def chat(self, messages):
        return self._scheduler.run_interactive(lambda: self._provider.chat(messages))

    def model_available(self) -> bool:
        return bool(self._provider.model_available())


class ResourceScheduler:
    """One-at-a-time, interactive-first gate for model/resource-heavy work.

    A synchronous provider call cannot be preempted by this gate. When an
    interactive request arrives, the currently running background step receives
    a cooperative interrupt event. The interactive request runs immediately after
    that step returns; no new background step can start while it is waiting.
    """

    def __init__(self) -> None:
        self._condition = Condition()
        self._active: str | None = None
        self._interactive_waiters = 0
        self._background_interrupt: Event | None = None
        self._closed = False

    def run_interactive(self, operation: Callable[[], T]) -> T:
        with self._condition:
            if self._closed:
                raise RuntimeError("Resource scheduler is closed.")
            self._interactive_waiters += 1
            if self._active == "background" and self._background_interrupt is not None:
                self._background_interrupt.set()
            try:
                while self._active is not None and not self._closed:
                    self._condition.wait()
                if self._closed:
                    raise RuntimeError("Resource scheduler is closed.")
                self._active = "interactive"
            finally:
                self._interactive_waiters -= 1
        try:
            return operation()
        finally:
            self._release("interactive")

    def run_background(self, operation: Callable[[Event], T]) -> T:
        """Run one cooperative background step or defer it without blocking."""
        with self._condition:
            if self._closed:
                raise RuntimeError("Resource scheduler is closed.")
            if self._active is not None or self._interactive_waiters:
                raise BackgroundDeferred("Interactive work has priority; checkpoint and defer this step.")
            interrupt = Event()
            self._background_interrupt = interrupt
            self._active = "background"
        try:
            return operation(interrupt)
        finally:
            self._release("background")

    def interrupt_background(self) -> None:
        with self._condition:
            if self._background_interrupt is not None:
                self._background_interrupt.set()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            if self._background_interrupt is not None:
                self._background_interrupt.set()
            self._condition.notify_all()

    @property
    def background_available(self) -> bool:
        with self._condition:
            return not self._closed and self._active is None and self._interactive_waiters == 0

    @property
    def interactive_waiting(self) -> bool:
        with self._condition:
            return self._interactive_waiters > 0

    @property
    def active_kind(self) -> str | None:
        with self._condition:
            return self._active

    def _release(self, expected: str) -> None:
        with self._condition:
            if self._active != expected:
                raise RuntimeError("Resource scheduler state is inconsistent.")
            self._active = None
            if expected == "background":
                self._background_interrupt = None
            self._condition.notify_all()
