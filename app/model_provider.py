from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable


ChatMessage = dict[str, str]


@runtime_checkable
class ModelProvider(Protocol):
    """Provider boundary for local model runtimes.

    The interface deliberately exposes text generation and health only. It does not
    expose credentials, network clients, or a mechanism for granting tool access.
    """

    def chat(self, messages: Sequence[ChatMessage]) -> str: ...

    def model_available(self) -> bool: ...

    def close(self) -> None: ...
