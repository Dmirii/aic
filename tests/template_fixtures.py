"""Test-only template fixtures. They are not shipped in templates/tasks.

The planner tests check template choice, time and weekdays. They need a stand-in
template that says what it is about, not a real currency flow.
"""

from pathlib import Path

from app.task_templates import DEFAULT_TEMPLATES_DIR, TaskTemplate, _parse_template, load_templates

RATE_PROBE = {
    "id": "rate_probe",
    "title": "Заглушка для проверки выбора шаблона",
    "keywords": ["курс", "доллар", "usd"],
    "schedule_default_time": "09:00",
    "steps": [{"title": "Записать в журнал", "action_kind": "journal.write", "params": None}],
}


def fixture_templates() -> dict[str, TaskTemplate]:
    """The shipped generic template plus one stand-in template for rate phrasings."""

    templates = {
        template_id: template
        for template_id, template in load_templates(DEFAULT_TEMPLATES_DIR).items()
        if template.generic
    }
    templates["rate_probe"] = _parse_template(RATE_PROBE, "rate_probe (test fixture)")
    return templates


class PlanningModel:
    """Stands in for the local model in tests (AIC plans only through the model).

    The planner's question is answered with the fixed `choice`; any other chat is passed to
    `inner` (for example a drafting fake), so one object can serve planning and drafting.
    """

    def __init__(self, choice: dict, inner: object | None = None) -> None:
        self.choice = choice
        self.inner = inner

    def model_available(self) -> bool:
        return True

    def chat(self, messages):
        import json

        if "Ты выбираешь один шаблон задачи" in messages[0]["content"]:
            return json.dumps(self.choice, ensure_ascii=False)
        if self.inner is not None:
            return self.inner.chat(messages)
        return ""

    def close(self) -> None:
        pass
