"""Global command registry shared by every AIC channel (chat, Telegram, mail).

A command is written as "/name" or "/name <arguments>". Each channel asks the registry
which commands it supports; a command that is not registered for a channel is refused
with a short message. Handlers stay in the channel adapters: this module only parses,
lists and describes commands, so no channel gains new powers by registering a name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

from .goal_service import goal_reply_text, reply_target_var

COMMAND_RE = re.compile(r"/([a-z][a-z0-9_]{0,31})(?:\s+(.*))?", re.DOTALL)

CHANNEL_CHAT = "chat"
CHANNEL_TELEGRAM = "telegram"
CHANNEL_MAIL = "mail"
KNOWN_CHANNELS = frozenset({CHANNEL_CHAT, CHANNEL_TELEGRAM, CHANNEL_MAIL})


CHANNEL_LABELS = {CHANNEL_CHAT: "чат", CHANNEL_TELEGRAM: "Telegram", CHANNEL_MAIL: "почта"}


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    channels: frozenset[str]
    usage: str = ""  # how to write it, for /help and the command list
    example: str = ""  # one real example, for /help and the command list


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

    def all_specs(self) -> list[CommandSpec]:
        return sorted(self._specs.values(), key=lambda spec: spec.name)

    def available(self, channel: str) -> list[CommandSpec]:
        return sorted(
            (spec for spec in self._specs.values() if channel in spec.channels),
            key=lambda spec: spec.name,
        )

    def help_text(self, channel: str) -> str:  # kept for callers that want the plain list
        lines = [f"/{spec.name} — {spec.description}" for spec in self.available(channel)]
        if not lines:
            return "Команд пока нет."
        return "Доступные команды:\n" + "\n".join(lines)


# A handler gets the channel it was called from and the text after the name.
# It returns plain reply text. Channels only deliver text; they never decide what a command does.
CommandHandler = Callable[[str, str], str]


UNKNOWN_COMMAND_REPLY = "Такой команды нет. Список команд: /help"
OWNER_ONLY_REPLY = "Эта команда доступна только владельцу."
# Owner decision 2026-12-26: task control and project commands are owner-only; participants get /help, /goal, /image.
OWNER_ONLY_COMMANDS = frozenset({"approve", "reject", "pause", "resume", "retry", "cancel", "stop", "tasks", "project", "progress", "mailru"})


class CommandRouter:
    """Global dispatch: every channel calls the same `execute`; handlers are registered once."""

    def __init__(
        self,
        registry: CommandRegistry,
        handlers: dict[str, CommandHandler],
        session_handlers: dict[str, Callable[[str, str, str | None], str]] | None = None,
    ) -> None:
        session_handlers = dict(session_handlers or {})
        unknown = set(handlers) | set(session_handlers)
        unknown -= {spec.name for spec in registry.available(CHANNEL_CHAT) + registry.available(CHANNEL_TELEGRAM) + registry.available(CHANNEL_MAIL)}
        if unknown:
            raise ValueError(f"Handlers for unregistered commands: {sorted(unknown)}")
        self._registry = registry
        self._handlers = dict(handlers)
        self._session_handlers = session_handlers

    def _visible(self, channel: str, is_owner: bool) -> list[CommandSpec]:
        """Commands this channel shows to this sender. Owner-only commands stay hidden from others."""

        show_owner = is_owner or channel == CHANNEL_CHAT
        return [s for s in self._registry.available(channel) if show_owner or s.name not in OWNER_ONLY_COMMANDS]

    def help_reply(self, channel: str, args: str, is_owner: bool = False) -> str:
        """`/help` lists the commands this sender may use; `/help <команда>` describes one of them."""

        if not args:
            visible = self._visible(channel, is_owner)
            if not visible:
                return "Команд пока нет."
            lines = [f"/{spec.name} — {spec.description}" for spec in visible]
            return "Доступные команды:\n" + "\n".join(lines) + "\nПодробно: /help <команда>"
        name = args.split()[0].lstrip("/")
        spec = next((s for s in self._registry.available(channel) if s.name == name), None)
        if spec is None:
            return UNKNOWN_COMMAND_REPLY
        owner_only = spec.name in OWNER_ONLY_COMMANDS
        if owner_only and not (is_owner or channel == CHANNEL_CHAT):
            return OWNER_ONLY_REPLY
        where = ", ".join(sorted(CHANNEL_LABELS[c] for c in spec.channels))
        return (
            f"/{spec.name} — {spec.description}\n"
            f"Как писать: {spec.usage or '/' + spec.name}\n"
            f"Пример: {spec.example or '/' + spec.name}\n"
            f"Кто может: {'только владелец' if owner_only else 'все участники канала'}\n"
            f"Где работает: {where}"
        )

    def describe(self, channel: str, is_owner: bool = False) -> list[dict[str, Any]]:
        """Command list for a channel, as the dashboard and /help show it."""

        return [
            {
                "name": spec.name,
                "description": spec.description,
                "usage": spec.usage or f"/{spec.name}",
                "example": spec.example or f"/{spec.name}",
                "owner_only": spec.name in OWNER_ONLY_COMMANDS,
            }
            for spec in self._visible(channel, is_owner)
        ]

    def execute(self, text: str, channel: str, session_id: str | None = None, is_owner: bool = False) -> str | None:
        """Reply text for a command this channel may run; None when the text is not such a command.

        The command runs with its reply target set: a task created here answers in this channel
        (and this chat session, for the local chat).
        """

        reply_channel = {CHANNEL_CHAT: "chat", CHANNEL_TELEGRAM: "telegram", CHANNEL_MAIL: "mailru"}.get(channel)
        token = reply_target_var.set((reply_channel, session_id if channel == CHANNEL_CHAT else None))
        try:
            return self._execute(text, channel, session_id, is_owner)
        finally:
            reply_target_var.reset(token)

    def _execute(self, text: str, channel: str, session_id: str | None, is_owner: bool) -> str | None:
        parsed = parse_command(text)
        if parsed is None:
            return None
        name, args = parsed
        # Owner decision 2026-12-26: a slash command that is not in the registry gets a fixed answer
        # on every channel, instead of going to the model or being silently refused.
        if not self._registry.supports(name, channel):
            return UNKNOWN_COMMAND_REPLY
        # The local chat is the owner's loopback interface, so it is the owner by definition.
        if name in OWNER_ONLY_COMMANDS and not (is_owner or channel == CHANNEL_CHAT):
            return OWNER_ONLY_REPLY
        if name == "help":
            return self.help_reply(channel, args, is_owner)
        if name in self._session_handlers:
            return self._session_handlers[name](channel, args, session_id)
        handler = self._handlers.get(name)
        if handler is None:
            return None
        return handler(channel, args)


def build_router(
    goal_handler: Callable[[str], dict[str, Any]] | None,
    decide_handler: Callable[[str, bool], str] | None = None,
    image_handler: Callable[[str, str], str] | None = None,
    task_handler: Callable[[str, str], str] | None = None,
    session_handler: Callable[[str, str, str | None, str], str] | None = None,
    mail_handler: Callable[[str], str] | None = None,
) -> CommandRouter:
    """The one router for the application. `goal_handler` is the planner (None = planning off).

    `decide_handler(prefix, approve)` records the owner's decision on a `/goal` plan.
    `image_handler(channel, query)` is the shared `/image` lookup; Telegram returns None from it
    because the Telegram adapter delivers photos itself.
    """

    registry = default_registry()

    def goal_command(channel: str, args: str) -> str:
        if goal_handler is None:
            return "Составление задач сейчас недоступно."
        return goal_reply_text(goal_handler, args)

    def approve_command(channel: str, args: str) -> str:
        if decide_handler is None:
            return "Решения по задачам сейчас недоступны."
        return decide_handler(args, True)

    def reject_command(channel: str, args: str) -> str:
        if decide_handler is None:
            return "Решения по задачам сейчас недоступны."
        return decide_handler(args, False)

    def task_command(name: str) -> Callable[[str, str], str]:
        def run(channel: str, args: str) -> str:
            if task_handler is None:
                return "Управление задачами сейчас недоступно."
            return task_handler(name, args)

        return run

    def image_command(channel: str, args: str) -> str | None:
        if image_handler is None or channel == CHANNEL_TELEGRAM:
            return None
        return image_handler(channel, args)

    def mail_command(channel: str, args: str) -> str:
        if mail_handler is None:
            return "Почта Mail.ru сейчас не настроена."
        return mail_handler(args)

    def session_command(name: str) -> Callable[[str, str, str | None], str]:
        def run(channel: str, args: str, session_id: str | None) -> str:
            if session_handler is None or session_id is None:
                return "Проекты доступны в локальном чате."
            return session_handler(name, channel, args, session_id)

        return run

    return CommandRouter(
        registry,
        {
            "goal": goal_command,
            "approve": approve_command,
            "reject": reject_command,
            "image": image_command,
            "tasks": task_command("tasks"),
            "pause": task_command("pause"),
            "resume": task_command("resume"),
            "retry": task_command("retry"),
            "cancel": task_command("cancel"),
            "stop": task_command("stop"),
            "mailru": mail_command,
        },
        {"project": session_command("project"), "progress": session_command("progress")},
    )


def default_registry() -> CommandRegistry:
    registry = CommandRegistry()
    registry.register(
        CommandSpec(
            "help",
            "список команд этого канала; подробно: /help <команда>",
            usage="/help [команда]",
            example="/help goal",
            channels=frozenset({CHANNEL_CHAT, CHANNEL_TELEGRAM, CHANNEL_MAIL}),
        )
    )
    registry.register(
        CommandSpec(
            "mailru",
            "поиск в недавних письмах разрешённых отправителей (только чтение, без модели)",
            usage="/mailru <фраза>",
            example="/mailru оплата",
            channels=frozenset({CHANNEL_CHAT}),
        )
    )
    registry.register(
        CommandSpec(
            "image",
            "найти и прислать до 3 картинок",
            usage="/image <запрос>",
            example="/image котики в шляпах",
            channels=frozenset({CHANNEL_CHAT, CHANNEL_TELEGRAM, CHANNEL_MAIL}),
        )
    )
    registry.register(
        CommandSpec(
            "approve",
            "одобрить план из ответа /goal",
            usage="/approve <номер>",
            example="/approve 1a2b3c4d",
            channels=frozenset({CHANNEL_TELEGRAM, CHANNEL_CHAT, CHANNEL_MAIL}),
        )
    )
    registry.register(
        CommandSpec(
            "reject",
            "отклонить план из ответа /goal",
            usage="/reject <номер>",
            example="/reject 1a2b3c4d",
            channels=frozenset({CHANNEL_TELEGRAM, CHANNEL_CHAT, CHANNEL_MAIL}),
        )
    )
    registry.register(
        CommandSpec("project", "выбрать задачу для этого чата", frozenset({CHANNEL_CHAT}), usage="/project <номер из /tasks>", example="/project 2")
    )
    registry.register(CommandSpec("progress", "ход выбранной задачи и её шаги", frozenset({CHANNEL_CHAT}), usage="/progress", example="/progress"))
    # No global handler: the orchestrator answers /skill itself, so the command stays chat-only.
    registry.register(
        CommandSpec(
            "skill",
            "ответить с выбранным скиллом на один запрос",
            frozenset({CHANNEL_CHAT}),
            usage="/skill <имя> <запрос>",
            example="/skill web-developer сделай страницу о кофейне",
        )
    )
    for name, description, usage, example in (
        ("tasks", "список открытых задач и их статус", "/tasks", "/tasks"),
        ("pause", "приостановить задачу по номеру из /tasks", "/pause <номер>", "/pause 2"),
        ("resume", "вернуть приостановленную задачу", "/resume <номер>", "/resume 2"),
        ("retry", "повторить упавший шаг задачи по номеру из /tasks", "/retry <номер>", "/retry 2"),
        ("cancel", "отменить задачу по номеру из /tasks; невыполненные шаги не запустятся", "/cancel <номер>", "/cancel 2"),
        ("stop", "аварийная остановка: цикл выключен, выполняющиеся задачи приостановлены", "/stop", "/stop"),
    ):
        registry.register(
            CommandSpec(name, description, frozenset({CHANNEL_CHAT, CHANNEL_TELEGRAM, CHANNEL_MAIL}), usage=usage, example=example)
        )
    registry.register(
        CommandSpec(
            "goal",
            "составить задачу по цели; план ждёт вашего одобрения",
            usage="/goal <цель>",
            example="/goal каждый вторник в 10:00 найди и пришли новости про погоду",
            channels=frozenset({CHANNEL_TELEGRAM, CHANNEL_CHAT, CHANNEL_MAIL}),
        )
    )
    return registry


def render_commands_markdown(registry: CommandRegistry) -> str:
    """docs/commands.md is generated from the registry; a test fails when the file is stale."""

    def cell(text: str) -> str:
        return text.replace("|", "\\|")

    lines = [
        "# Команды AIC",
        "",
        "<!-- Создано из app/commands.py. Не править вручную: python -m app.commands -->",
        "",
        "| Команда | Что делает | Как писать | Пример | Где работает | Кто может |",
        "|---|---|---|---|---|---|",
    ]
    for spec in registry.all_specs():
        where = ", ".join(sorted(CHANNEL_LABELS[c] for c in spec.channels))
        who = "только владелец" if spec.name in OWNER_ONLY_COMMANDS else "все участники канала"
        lines.append(
            "| "
            + " | ".join(
                cell(part)
                for part in (
                    f"/{spec.name}",
                    spec.description,
                    spec.usage or f"/{spec.name}",
                    spec.example or f"/{spec.name}",
                    where,
                    who,
                )
            )
            + " |"
        )
    lines += [
        "",
        "Команда, которой нет в списке, получает ответ «Такой команды нет. Список команд: /help».",
        "",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    from pathlib import Path

    target = Path(__file__).resolve().parents[1] / "docs" / "commands.md"
    target.write_text(render_commands_markdown(default_registry()), encoding="utf-8")
    print(f"written: {target}")

