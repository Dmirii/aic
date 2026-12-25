"""`/goal` entry point shared by the API and, later, the channels.

Outcomes:
- awaiting_approval: a task `aic` was created; it waits for the owner's decision on its whole plan.
- proposal: a block is missing (or no template fits); a gap proposal was recorded.
- proposal_limit_reached: the daily gap-proposal limit is used up; nothing was created.

A goal never starts work on its own: every plan from here needs the owner's approval.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from .goal_planner import check_plan, plan_goal
from .task_templates import TaskTemplate

GOAL_MAX_CHARS = 400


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
    plan = plan_goal(goal, templates, model)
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
