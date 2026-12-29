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


def _find_one(store: Any, prefix: str, statuses: tuple[str, ...], action: str) -> tuple[dict | None, str | None]:
    """The one task whose id starts with prefix and whose status is in `statuses`, or a message why not."""
    prefix = (prefix or "").strip().lower()
    if len(prefix) < _MIN_PREFIX:
        return None, f"Укажите номер задачи из /tasks, например: /{action} 1a2b3c4d"
    matches = [
        item for item in store.list_work_items(limit=200)
        if item.get("status") in statuses and item["id"].lower().startswith(prefix)
    ]
    if not matches:
        return None, "Задачи с таким номером нет или она сейчас не в нужном состоянии. Проверьте номер в /tasks."
    if len(matches) > 1:
        return None, "Номер не однозначен. Укажите больше символов из /tasks."
    return matches[0], None


def retry_text(store: Any, prefix: str) -> str:
    """Put the failed step of one task back in the queue. The task must be running, not paused."""
    item, problem = _find_one(store, prefix, ("active", "paused"), "retry")
    if item is None:
        return problem or ""
    if item.get("status") == "paused":
        return "Задача на паузе. Сначала возобновите её: /resume <номер>, потом повторите шаг."
    if not store.retry_failed_step(item["id"]):
        return "У этой задачи нет упавшего шага, повторять нечего."
    store.add_journal_entry("work_step_retry_requested", "Повтор упавшего шага по команде владельца", work_item_id=item["id"])
    return f"Шаг задачи «{item.get('title', '')}» поставлен на повтор. Он выполнится при следующем запуске цикла."


def cancel_text(store: Any, prefix: str) -> str:
    """Stop one task for good. Its unfinished steps are cancelled; the journal keeps the record."""
    item, problem = _find_one(store, prefix, ("draft", "active", "paused", "awaiting_approval"), "cancel")
    if item is None:
        return problem or ""
    if item.get("status") == "awaiting_approval":
        return "Задача ждёт решения. Отклонить план можно командой /reject <номер>."
    if store.set_work_item_status(item["id"], "cancel") is None:
        return "Задачу сейчас нельзя отменить."
    store.add_journal_entry("work_item_cancelled", "Задача отменена командой владельца", work_item_id=item["id"])
    return f"Задача «{item.get('title', '')}» отменена. Её невыполненные шаги больше не запустятся."


def stop_text(store: Any) -> str:
    """Emergency stop: disable the work cycle and pause every running task."""
    result = store.kill_switch()
    store.add_journal_entry("work_cycle_kill_switch", f"Цикл остановлен командой /stop; приостановлено задач: {result['paused_items']}")
    return f"Цикл остановлен. Приостановлено задач: {result['paused_items']}. Включить снова можно в дашборде."


_STEP_MARKS = {"done": "✓", "failed": "✗", "held": "⏸", "blocked": "⛔", "cancelled": "—"}


def project_text(store: Any, channel: str, session_id: str, prefix: str) -> str:
    """Bind this chat session to one open task by its number from /tasks."""
    prefix = (prefix or "").strip().lower()
    if len(prefix) < _MIN_PREFIX:
        return "Укажите номер задачи из /tasks, например: /project 1a2b3c4d"
    matches = [
        item for item in store.list_work_items(limit=200)
        if item.get("status") in _OPEN_STATUSES and item["id"].lower().startswith(prefix)
    ]
    if not matches:
        return "Открытой задачи с таким номером нет. Проверьте номер в /tasks."
    if len(matches) > 1:
        return "Номер не однозначен. Укажите больше символов из /tasks."
    store.bind_session_project(channel, session_id, matches[0]["id"])
    return f"Задача «{matches[0].get('title', '')}» выбрана для этого чата. Ход: /progress"


def progress_text(store: Any, channel: str, session_id: str) -> str:
    """Status and steps of the task bound to this chat session; no step parameters are shown."""
    work_item_id = store.session_project_id(channel, session_id)
    item = store.get_work_item(work_item_id) if work_item_id else None
    if item is None:
        return "Задача для этого чата не выбрана. Список: /tasks, выбор: /project <номер>"
    status = _STATUS_LABELS.get(item.get("status", ""), item.get("status", ""))
    lines = [
        f"«{item.get('title', '')}» — {status}",
        f"Шагов использовано: {item.get('steps_used', 0)} из {item.get('step_budget', 0)}",
    ]
    steps = item.get("steps") or []
    if not steps:
        lines.append("Шагов пока нет.")
    for step in steps:
        mark = _STEP_MARKS.get(step.get("status", ""), "…")
        lines.append(f"{mark} {step.get('position', '')}. {step.get('title', '')}")
    return "\n".join(lines)


def session_command_text(store: Any, name: str, channel: str, args: str, session_id: str) -> str:
    if name == "project":
        return project_text(store, channel, session_id, args)
    if name == "progress":
        return progress_text(store, channel, session_id)
    raise ValueError(f"Unknown session command: {name}")


def task_command_text(store: Any, name: str, args: str) -> str:
    if name == "tasks":
        return tasks_text(store)
    if name == "pause":
        return pause_text(store, args)
    if name == "resume":
        return resume_text(store, args)
    if name == "stop":
        return stop_text(store)
    if name == "retry":
        return retry_text(store, args)
    if name == "cancel":
        return cancel_text(store, args)
    raise ValueError(f"Unknown task command: {name}")
