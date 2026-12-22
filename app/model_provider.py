from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable


ChatMessage = dict[str, str]


def validate_model_name(value: object) -> str:
    """Return a bounded Ollama model identifier without control characters.

    Model names are data sent to the loopback Ollama API, not paths, URLs or
    provider credentials. Keeping this validation in one place also protects
    values restored from the local metadata store.
    """
    if not isinstance(value, str):
        raise ValueError("Model name must be a string.")
    name = value.strip()
    if not name or len(name) > 200:
        raise ValueError("Model name must contain between 1 and 200 characters.")
    if any(ord(character) < 33 or ord(character) == 127 or character.isspace() for character in name):
        raise ValueError("Model name must not contain whitespace or control characters.")
    if (
        "://" in name
        or name.startswith(("/", "\\"))
        or "\\" in name
        or any(character in name for character in "?#@")
        or (len(name) >= 3 and name[1] == ":" and name[2] == "/")
    ):
        raise ValueError("Model name must be an Ollama identifier, not a URL or local path.")
    return name


@runtime_checkable
class ModelProvider(Protocol):
    """Provider boundary for local model runtimes.

    The interface deliberately exposes text generation and health only. It does not
    expose credentials, network clients, or a mechanism for granting tool access.
    """

    def chat(self, messages: Sequence[ChatMessage]) -> str: ...

    def model_available(self) -> bool: ...

    def close(self) -> None: ...
