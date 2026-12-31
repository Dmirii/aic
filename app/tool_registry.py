"""Proposable tools for the model (stage 2, item 5): one list, one gate.

A model answer that passes `parse_tool_call` becomes a planned step, validated by the same
`ConnectorRegistry.check_step` as any other step, and then waits for the policy gate
(`SQLiteStore.authorize_step`). Sends and writes to other places are not proposable here:
the model can ask for a read or a draft, never for a send.
"""

from __future__ import annotations

import json
from typing import Any

from .connectors import ConnectorRegistry
from .database import SQLiteStore
from .tool_call import ToolCall, ToolCallError, ToolSpec, parse_tool_call
from .trusted_apps import describe

PROPOSABLE_TOOLS: dict[str, ToolSpec] = {
    "web.search": ToolSpec("web.search", {"query": "str", "max_results": "int"}, frozenset({"query"})),
    "draft.write_internal": ToolSpec("draft.write_internal", {}),
    "journal.write": ToolSpec("journal.write", {}),
    # Owner's trusted programs only (roadmap 18). `args` is one line of plain tokens, split on spaces.
    "app.run": ToolSpec("app.run", {"app": "str", "args": "str"}, frozenset({"app"})),
}


def propose_step(
    store: SQLiteStore,
    connectors: ConnectorRegistry,
    work_item_id: str,
    raw_answer: str,
) -> dict[str, Any]:
    """Turn one model answer into a planned step. Raises ToolCallError with a fixed code on refusal."""

    call: ToolCall = parse_tool_call(raw_answer, PROPOSABLE_TOOLS)
    try:
        canonical = connectors.check_step(call.name, call.arguments or None)
    except ValueError:
        raise ToolCallError("bad_arguments") from None
    params_json = json.dumps(canonical, ensure_ascii=False) if canonical else None
    if call.name == "app.run":
        # The approval shows the exact command line the owner is agreeing to.
        title = "Запуск программы: " + describe(canonical["app"], canonical["args"])
    else:
        title = f"Предложение модели: {call.name}"
    item = store.add_work_step(work_item_id, title[:200], call.name, params_json)
    if item is None or not item.get("steps"):
        raise ToolCallError("item_not_found")
    return item["steps"][-1]  # the step just added is the last one
