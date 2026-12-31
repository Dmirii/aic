"""Structured tool-call contract for the model (roadmap stage 2, items 4-5).

The model answers with one JSON object: {"tool": "<name>", "arguments": {...}}.
This module only parses and checks that answer. It executes nothing: a valid call is
a proposal that still goes through the policy gate (`SQLiteStore.authorize_step`).
Anything else is refused with a fixed code, so the step fails instead of running.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

# Only tools with a fixed argument list can be proposed. Each argument is a type name.
_TYPES = {"str": str, "int": int, "bool": bool}
_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.S)


class ToolCallError(ValueError):
    """Refused tool call. ``code`` is a fixed word; the model's text never goes to the journal."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ToolSpec:
    name: str
    arguments: Mapping[str, str]  # argument name -> "str" | "int" | "bool"
    required: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict[str, Any]


def parse_tool_call(raw: str, tools: Mapping[str, ToolSpec]) -> ToolCall:
    """Return a checked ToolCall or raise ToolCallError. Accepts the bare object or one fenced block."""

    text = (raw or "").strip()
    fenced = _FENCE_RE.match(text)
    if fenced:
        text = fenced.group(1).strip()
    if not text.startswith("{"):
        raise ToolCallError("not_json")
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        raise ToolCallError("not_json") from None
    if not isinstance(data, dict) or set(data) != {"tool", "arguments"}:
        raise ToolCallError("bad_shape")
    name, arguments = data["tool"], data["arguments"]
    if not isinstance(name, str) or name not in tools:
        raise ToolCallError("unknown_tool")
    if not isinstance(arguments, dict):
        raise ToolCallError("bad_arguments")
    spec = tools[name]
    if set(arguments) - set(spec.arguments):
        raise ToolCallError("bad_arguments")
    if not spec.required <= set(arguments):
        raise ToolCallError("bad_arguments")
    for key, value in arguments.items():
        expected = _TYPES[spec.arguments[key]]
        # bool is a subclass of int in Python: an int argument must not accept true/false.
        if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
            raise ToolCallError("bad_arguments")
    return ToolCall(name=name, arguments=dict(arguments))
