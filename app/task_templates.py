"""Internal task templates for `/goal` planning (phase 4).

A template is the only shape of plan AIC may propose: fixed steps from the
registered step kinds, fixed connectors, and a default time. The model may pick a
template and fill in the time or weekdays, but the code validates every value.
Templates are read from `templates/tasks/*.json` in this repository; there is no
external catalogue.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .task_policy import EXECUTABLE_KINDS

DEFAULT_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates" / "tasks"

_ID_RE = re.compile(r"[a-z][a-z0-9_]{2,47}")
_TIME_RE = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")
_TOP_KEYS = frozenset({"id", "title", "keywords", "schedule_default_time", "default_topic", "generic", "steps"})
# A step may use {goal_topic}; the planner fills it from the model's topic or from default_topic.
_MAX_STEPS = 10


@dataclass(frozen=True)
class TemplateStep:
    title: str
    action_kind: str
    params: dict[str, Any] | None


@dataclass(frozen=True)
class TaskTemplate:
    template_id: str
    title: str
    keywords: tuple[str, ...]
    schedule_default_time: str | None
    steps: tuple[TemplateStep, ...]
    default_topic: str | None = None
    generic: bool = False  # a shared shape for any goal; the rules fallback tries it last


def _parse_template(data: Any, source: str) -> TaskTemplate:
    if not isinstance(data, dict):
        raise ValueError(f"{source}: a template must be a JSON object.")
    unknown = set(data) - _TOP_KEYS
    if unknown:
        raise ValueError(f"{source}: unknown fields {sorted(unknown)}.")
    template_id = data.get("id")
    if not isinstance(template_id, str) or not _ID_RE.fullmatch(template_id):
        raise ValueError(f"{source}: id must be a short lowercase identifier.")
    title = data.get("title")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 120:
        raise ValueError(f"{source}: title must be 1-120 characters.")
    keywords = data.get("keywords")
    if (
        not isinstance(keywords, list)
        or not 1 <= len(keywords) <= 20
        or not all(isinstance(k, str) and 1 <= len(k) <= 40 and k == k.lower() for k in keywords)
    ):
        raise ValueError(f"{source}: keywords must be 1-20 lowercase strings.")
    default_time = data.get("schedule_default_time")
    if default_time is not None and (not isinstance(default_time, str) or not _TIME_RE.fullmatch(default_time)):
        raise ValueError(f"{source}: schedule_default_time must be HH:MM.")
    topic = data.get("default_topic")
    if topic is not None and (not isinstance(topic, str) or not 1 <= len(topic.strip()) <= 120 or "{" in topic or "}" in topic):
        raise ValueError(f"{source}: default_topic must be 1-120 characters without braces.")
    generic = data.get("generic", False)
    if not isinstance(generic, bool):
        raise ValueError(f"{source}: generic must be true or false.")
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not 1 <= len(raw_steps) <= _MAX_STEPS:
        raise ValueError(f"{source}: a template needs 1-{_MAX_STEPS} steps.")
    steps = []
    for raw in raw_steps:
        if not isinstance(raw, dict):
            raise ValueError(f"{source}: each step must be a JSON object.")
        step_title = raw.get("title")
        kind = raw.get("action_kind")
        params = raw.get("params")
        if not isinstance(step_title, str) or not 1 <= len(step_title.strip()) <= 120:
            raise ValueError(f"{source}: step title must be 1-120 characters.")
        if kind not in EXECUTABLE_KINDS:
            raise ValueError(f"{source}: action {kind!r} has no handler.")
        if params is not None and not isinstance(params, dict):
            raise ValueError(f"{source}: step params must be an object.")
        steps.append(TemplateStep(step_title.strip(), kind, params))
    return TaskTemplate(
        template_id,
        title.strip(),
        tuple(keywords),
        default_time,
        tuple(steps),
        topic.strip() if isinstance(topic, str) else None,
        generic,
    )


def load_templates(directory: Path | str = DEFAULT_TEMPLATES_DIR) -> dict[str, TaskTemplate]:
    """Load and validate every template. A broken file stops startup instead of being skipped."""

    templates: dict[str, TaskTemplate] = {}
    for path in sorted(Path(directory).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError(f"{path.name}: invalid JSON.") from None
        template = _parse_template(data, path.name)
        if template.template_id in templates:
            raise ValueError(f"{path.name}: duplicate template id {template.template_id!r}.")
        templates[template.template_id] = template
    return templates
