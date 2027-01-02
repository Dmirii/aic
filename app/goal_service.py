"""`/goal` entry point shared by the API and, later, the channels.

Outcomes:
- awaiting_approval: a task `aic` was created; it waits for the owner's decision on its whole plan.
- proposal: a block is missing (or no template fits); a gap proposal was recorded.
- proposal_limit_reached: the daily gap-proposal limit is used up; nothing was created.

A goal never starts work on its own: every plan from here needs the owner's approval.
"""

from __future__ import annotations

from contextvars import ContextVar
import json
from datetime import datetime
from typing import Any

from .goal_planner import check_plan, plan_goal_detailed
from .task_templates import TaskTemplate

GOAL_MAX_CHARS = 400


def describe_goal_result(result: dict[str, Any]) -> str:
    """Short owner-facing text for a `/goal` outcome. Plain text, no internal codes."""

    status = result.get("status")
    if status == "awaiting_approval":
        short = str(result.get("work_item_id", ""))[:8]
        steps = "\n".join(f"{number}. {title}" for number, title in enumerate(result.get("steps", []), 1))
        if not steps:
            steps = "Шаги Айк составит сам в ходе работы, в пределах одобренного уровня."

        return (
            f"Задача «{result.get('title', '')}» создана и ждёт вашего решения.\n"
            f"Расписание: {result.get('schedule_label') or 'разовый запуск'}\n"
            f"Шаги:\n{steps}\n"
            f"Одобрить: /approve {short}\n"
            f"Отменить: /reject {short}\n"
            "Ничего не выполнится, пока вы не одобрите план."
        )
    if status == "proposal":
        missing = "\n".join(f"— {entry}" for entry in result.get("missing", []))
        return f"Для этой цели не хватает блока, задача не создана.\nПредложение записано:\n{missing}"
    if status == "proposal_limit_reached":
        return str(result.get("message", "На сегодня предложения закончились."))
    return "Не удалось составить план."


def decide_goal_plan(store: Any, prefix: str, approve: bool) -> str:
    """Owner's decision on a `/goal` plan, given in the same channel. Plans are matched by id prefix."""

    prefix = (prefix or "").strip().lower()
    if len(prefix) < 6:
        return "Укажите номер задачи из ответа /goal, например: /approve 1a2b3c4d"
    matches = [
        item for item in store.list_work_items(status="awaiting_approval", limit=200)
        if item["id"].lower().startswith(prefix)
    ]
    if not matches:
        return "Задача с таким номером не ждёт решения. Проверьте номер в ответе /goal."
    if len(matches) > 1:
        return "Номер не однозначен. Укажите больше символов из ответа /goal."
    item = store.get_work_item(matches[0]["id"])
    approvals = [a for a in (item or {}).get("pending_approvals", []) if a.get("kind") == "task_scope"]
    if not approvals:
        return "Для этой задачи нет ожидающего решения."
    store.decide_owner_approval(approvals[0]["id"], approve)
    title = item.get("title", "")
    if approve:
        return f"Задача «{title}» одобрена. Шаги будут выполняться в пределах одобренного уровня."
    return f"Задача «{title}» отклонена. Она не будет выполняться."


LOOP_STEP_BUDGET = 10  # steps the model may propose for one loop goal before the task pauses


def _loop_goal(store: Any, goal: str) -> dict[str, Any]:
    """A goal without a template: a loop-mode task that waits for the owner's approval of its scope."""

    item = store.create_work_item(
        goal[:80],
        goal,
        origin="aic",
        requested_level=2,
        step_budget=LOOP_STEP_BUDGET,
        owner_approval_required=True,
        reply_channel=reply_target_var.get()[0],
        reply_session=reply_target_var.get()[1],
        execution="loop",
    )
    store.request_work_item_scope(item["id"])
    return {
        "status": "awaiting_approval",
        "work_item_id": item["id"],
        "title": goal[:80],
        "requested_level": 2,
        "schedule_label": None,
        "steps": [],
        "source": "loop",
    }


def _propose(store: Any, goal: str, template_id: str | None, missing: list[str], gap_limit: int) -> dict[str, Any]:
    local_date = datetime.now().astimezone().date().isoformat()
    proposal = store.create_gap_proposal(
        goal, template_id, missing, limit=gap_limit, local_date=local_date
    )
    if proposal is None:
        return {
            "status": "proposal_limit_reached",
            "missing": missing,
            "message": "На сегодня предложения закончились (лимит AIC_GAP_PROPOSAL_DAILY_LIMIT).",
        }
    return {"status": "proposal", "proposal_id": proposal["id"], "missing": missing}


def goal_reply_text(handler: Any, goal: str) -> str:
    """Channel-facing reply for `/goal`. Never raises and never shows internal details."""

    goal = (goal or "").strip()
    if not goal:
        return "Напишите цель после команды, например: /goal курс USD/RUB по вторникам"
    try:
        result = handler(goal)
    except ValueError as exc:
        return str(exc)
    except Exception:  # noqa: BLE001
        return "Не удалось составить план. Попробуйте позже."
    return describe_goal_result(result)


# Where the current `/goal` came from: (channel "chat" | "telegram" | "mailru" | None, chat session or None).
# The command router sets it for every command; the planner stores it on the task.
reply_target_var: ContextVar[tuple[str | None, str | None]] = ContextVar("reply_target", default=(None, None))


def submit_goal(
    store: Any,
    registry: Any,
    templates: dict[str, TaskTemplate],
    goal: str,
    *,
    model: Any = None,
    gap_limit: int,
) -> dict[str, Any]:
    goal = (goal or "").strip()
    if not goal or len(goal) > GOAL_MAX_CHARS:
        raise ValueError(f"Цель: от 1 до {GOAL_MAX_CHARS} символов.")
    plan, no_template = plan_goal_detailed(goal, templates, model, registry=registry)
    if plan is None and no_template:
        # v14 (roadmap stage 2): the model found no template, so it plans the steps inside the task loop.
        return _loop_goal(store, goal)
    if plan is None:
        return _propose(store, goal, None, ["Нет шаблона, подходящего под эту цель."], gap_limit)
    steps, missing, level = check_plan(plan, registry)
    if missing:
        return _propose(store, goal, plan.template.template_id, missing, gap_limit)

    item = store.create_work_item(
        plan.template.title,
        goal,
        origin="aic",
        requested_level=level,
        step_budget=len(steps) + 2,
        owner_approval_required=True,
        reply_channel=reply_target_var.get()[0],
        reply_session=reply_target_var.get()[1],
    )
    for step in steps:
        store.add_work_step(item["id"], step["title"], step["action_kind"], json.dumps(step["params"], ensure_ascii=False))
    if plan.time is not None:
        store.set_work_schedule(item["id"], plan.time, plan.weekdays, None)
    updated = store.request_work_item_scope(item["id"])
    return {
        "status": "awaiting_approval",
        "work_item_id": item["id"],
        "title": plan.template.title,
        "requested_level": level,
        "schedule_label": (updated or {}).get("schedule_label"),
        "steps": [step["title"] for step in steps],
        "source": plan.source,
    }
