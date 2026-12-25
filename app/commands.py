"""Global command registry shared by every AIC channel (chat, Telegram, mail).

A command is written as "/name" or "/name <arguments>". Each channel asks the registry
which commands it supports; a command that is not registered for a channel is refused
with a short message. Handlers stay in the channel adapters: this module only parses,
lists and describes commands, so no channel gains new powers by registering a name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

COMMAND_RE = re.compile(r"/([a-z][a-z0-9_]{0,31})(?:\s+(.*))?", re.DOTALL)

CHANNEL_CHAT = "chat"
CHANNEL_TELEGRAM = "telegram"
CHANNEL_MAIL = "mail"
KNOWN_CHANNELS = frozenset({CHANNEL_CHAT, CHANNEL_TELEGRAM, CHANNEL_MAIL})


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    channels: frozenset[str]


def parse_command(text: str) -> tuple[str, str] | None:
    """Return (name, arguments) for a slash command, or None for ordinary text."""
    if not isinstance(text, str):
        return None
    match = COMMAND_RE.fullmatch(text.strip())
    if match is None:
        return None
    return match.group(1), (match.group(2) or "").strip()


class CommandRegistry:
    def __init__(self) -> None:
        self._specs: dict[str, CommandSpec] = {}

    def register(self, spec: CommandSpec) -> None:
        if spec.name in self._specs:
            raise ValueError("Command is already registered.")
        if not spec.channels or not spec.channels <= KNOWN_CHANNELS:
            raise ValueError("Command must name known channels.")
        self._specs[spec.name] = spec

    def supports(self, name: str, channel: str) -> bool:
        spec = self._specs.get(name)
        return spec is not None and channel in spec.channels

    def available(self, channel: str) -> list[CommandSpec]:
        return sorted(
            (spec for spec in self._specs.values() if channel in spec.channels),
            key=lambda spec: spec.name,
        )

    def help_text(self, channel: str) -> str:
        lines = [f"/{spec.name} — {spec.description}" for spec in self.available(channel)]
        if not lines:
            return "Команд пока нет."
        return "Доступные команды:\n" + "\n".join(lines)


def default_registry() -> CommandRegistry:
    registry = CommandRegistry()
    registry.register(
        CommandSpec(
            "help",
            "список команд этого канала",
            frozenset({CHANNEL_CHAT, CHANNEL_TELEGRAM, CHANNEL_MAIL}),
        )
    )
    registry.register(
        CommandSpec(
            "image",
            "найти и прислать до 3 картинок: /image <запрос>",
            frozenset({CHANNEL_TELEGRAM}),
        )
    )
    registry.register(
        CommandSpec(
            "goal",
            "составить задачу по цели: /goal <цель>; план ждёт вашего одобрения",
            frozenset({CHANNEL_TELEGRAM, CHANNEL_CHAT}),
        )
    )
    return registry
