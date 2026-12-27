"""Global task controls for every channel: /tasks, /pause <номер>, /stop.

Owner decision 2026-12-26: task control is a command in the shared registry, so chat, Telegram and
mail behave the same. The number is the first 8 characters of a task id, as shown by /tasks.
/resume <номер> returns a paused task to running; it does not re-enable the cycle after /stop.
"""

from __future__ import annotations

from typing import Any

_OPEN_STATUSES = ("draft", "awaiting_approval", "active", "paused")
_STATUS_LABELS = {
    "draft": "черновик",
    "awaiting_approval": "ждёт решения",
    "active": "выполняется",
    "paused": "приостановлена",
}
_MIN_PREFIX = 6


def tasks_text(store: Any) -> str:
    """Open tasks with their number and status; never shows secrets or step parameters."""
    items = [item for item in store.list_work_items(limit=200) if item.get("status") in _OPEN_STATUSES]
    if not items:
        return "Открытых задач нет."
    lines = ["Открытые задачи:"]
    for item in items:
        status = _STATUS_LABELS.get(item.get("status", ""), item.get("status", ""))
        lines.append(f"{item['id'][:8]} — {item.get('title', '')} — {status}")
    return "\n".join(lines)


def _move(store: Any, prefix: str, status: str, action: str, empty: str, done: str, failed: str) -> str:
    prefix = (prefix or "").strip().lower()
    if len(prefix) < _MIN_PREFIX:
        return f"Укажите номер задачи из /tasks, например: /{action} 1a2b3c4d"
    matches = [
        item for item in store.list_work_items(status=status, limit=200)
        if item["id"].lower().startswith(prefix)
    ]
    if not matches:
        return empty
    if len(matches) > 1:
        return "Номер не однозначен. Укажите больше символов из /tasks."
    item = store.set_work_item_status(matches[0]["id"], action)
    if item is None:
        return failed
    return done.format(title=item.get("title", ""))


def pause_text(store: Any, prefix: str) -> str:
    """Pause one running task by its number from /tasks."""
    return _move(
        store, prefix, "active", "pause",
        empty="Выполняющейся задачи с таким номером нет. Проверьте номер в /tasks.",
        done="Задача «{title}» приостановлена. Возобновить: /resume <номер>.",
        failed="Задачу сейчас нельзя приостановить.",
    )


def resume_text(store: Any, prefix: str) -> str:
    """Return one paused task to running by its number from /tasks."""
    return _move(
        store, prefix, "paused", "resume",
        empty="Приостановленной задачи с таким номером нет. Проверьте номер в /tasks.",
        done="Задача «{title}» снова выполняется.",
        failed="Задачу сейчас нельзя возобновить.",
    )


def stop_text(store: Any) -> str:
    """Emergency stop: disable the work cycle and pause every running task."""
    result = store.kill_switch()
    store.add_journal_entry("work_cycle_kill_switch", f"Цикл остановлен командой /stop; приостановлено задач: {result['paused_items']}")
    return f"Цикл остановлен. Приостановлено задач: {result['paused_items']}. Включить снова можно в дашборде."


def task_command_text(store: Any, name: str, args: str) -> str:
    if name == "tasks":
        return tasks_text(store)
    if name == "pause":
        return pause_text(store, args)
    if name == "resume":
        return resume_text(store, args)
    if name == "stop":
        return stop_text(store)
    raise ValueError(f"Unknown task command: {name}")
