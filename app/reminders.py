"""Reminders (stage 2 tool `reminder.create`): a one-off task with one step that sends the text back.

The time is local and exact: the model proposes "ГГГГ-ММ-ДД ЧЧ:ММ" and code checks it (in the future, within a
year). The reminder is a normal task: it shows in /tasks, and /cancel <id> cancels it. It goes to the channel
the request came from; a request without a channel is refused, so nothing is sent nowhere.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

REMINDER_MAX_CHARS = 300
REMINDER_MAX_DAYS = 366
TIME_FORMAT = "%Y-%m-%d %H:%M"
SEND_KIND = "reminder.send"


class ReminderError(ValueError):
    """A fixed code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def check_reminder(params: Any, now: datetime | None = None) -> dict[str, str]:
    """Validate and normalise the model's parameters. Raises ValueError (planning time)."""

    if not isinstance(params, dict) or set(params) - {"text", "at"} or not {"text", "at"} <= set(params):
        raise ValueError("Reminder needs text and at.")
    text = params["text"]
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > REMINDER_MAX_CHARS or "\x00" in text:
        raise ValueError("Reminder text is empty or too long.")
    at = params["at"]
    if not isinstance(at, str):
        raise ValueError("Reminder time must be 'YYYY-MM-DD HH:MM'.")
    try:
        due = datetime.strptime(at.strip(), TIME_FORMAT)
    except ValueError:
        raise ValueError("Reminder time must be 'YYYY-MM-DD HH:MM'.") from None
    current = (now or datetime.now().astimezone()).replace(tzinfo=None)
    if due <= current:
        raise ValueError("Reminder time must be in the future.")
    if due > current + timedelta(days=REMINDER_MAX_DAYS):
        raise ValueError("Reminder time is too far ahead.")
    return {"text": text.strip(), "at": due.strftime(TIME_FORMAT)}


def create_reminder(store: Any, params: dict[str, Any], origin: dict[str, Any] | None) -> dict[str, Any]:
    """Create the reminder task in the channel the request came from. Raises ReminderError."""

    if origin is None or not origin.get("reply_channel"):
        raise ReminderError("reminder_no_channel")
    try:
        checked = check_reminder(params)
    except ValueError:
        raise ReminderError("reminder_refused") from None
    due = datetime.strptime(checked["at"], TIME_FORMAT)
    item = store.create_work_item(
        f"Напоминание: {checked['text'][:60]}",
        checked["text"],
        origin="user",
        requested_level=2,
        step_budget=1,
        reply_channel=origin.get("reply_channel"),
        reply_session=origin.get("reply_session"),
    )
    store.add_work_step(item["id"], "Отправить напоминание", SEND_KIND, json.dumps({"text": checked["text"]}, ensure_ascii=False))
    store.set_work_schedule(item["id"], due.strftime("%H:%M"), None, [due.date().isoformat()])
    return item
