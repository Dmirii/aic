"""Pure policy rules for owner-approved global tasks.

This module decides whether a planned step may run. It performs no I/O, calls
no model and executes nothing. Unknown actions are denied, and changes to AIC
itself (skills, models, connectors, safety boundaries) are only ever proposed.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, IntEnum


class TaskLevel(IntEnum):
    """Maximum autonomy a global task may be granted by the owner."""

    DRAFT = 1  # internal drafts, notes, journal; nothing external changes
    CONFIRMED_ACTION = 2  # reads of approved sources and actions that need explicit approval
    BOUNDED_AUTOMATION = 3  # narrow, repeatable processes with limits and a kill switch


class Decision(str, Enum):
    ALLOW = "allow"  # inside the approved scope: runs without stopping the model turn
    OWNER_APPROVAL = "owner_approval"  # pause this step until the owner decides
    PROPOSE_ONLY = "propose_only"  # AIC may draft a proposal, never apply it
    DENY = "deny"  # outside policy, unknown or above the approved level


@dataclass(frozen=True)
class ActionRule:
    min_level: int
    per_action_approval: bool = False
    summary: str = ""


# Action kinds are fixed identifiers. Any kind not listed here is denied.
ACTION_RULES: dict[str, ActionRule] = {
    "draft.write_internal": ActionRule(TaskLevel.DRAFT, summary="Write internal drafts and notes"),
    "journal.write": ActionRule(TaskLevel.DRAFT, summary="Append to the local journal"),
    "memory.propose": ActionRule(TaskLevel.DRAFT, summary="Propose unverified memory candidates"),
    "memory.task_write": ActionRule(TaskLevel.DRAFT, summary="Save a verified fact in this task's memory"),
    # Owner decision 2026-12-31: every run needs its own approval, which shows the exact command line.
    "app.run": ActionRule(
        TaskLevel.CONFIRMED_ACTION,
        per_action_approval=True,
        summary="Run a trusted program from the owner's list, in this task's folder",
    ),
    "file.write_task": ActionRule(
        TaskLevel.CONFIRMED_ACTION, summary="Write a text file only inside this task's folder in the AIC folder"
    ),
    "source.read_connector": ActionRule(
        TaskLevel.CONFIRMED_ACTION, summary="Read an approved read-only connector; raw result kept 30 days"
    ),
    "web.search": ActionRule(
        TaskLevel.CONFIRMED_ACTION, summary="Public web search through registered connectors; raw result kept 30 days"
    ),
    "reminder.create": ActionRule(
        TaskLevel.CONFIRMED_ACTION, summary="Create a reminder that is sent back to the channel the request came from"
    ),
    "reminder.send": ActionRule(
        TaskLevel.CONFIRMED_ACTION, summary="Send a reminder to the owner in the channel the request came from"
    ),
    "web.read": ActionRule(
        TaskLevel.CONFIRMED_ACTION, summary="Read one public web page (text only); the page is external data, kept 30 days"
    ),
    "external.send_message": ActionRule(
        TaskLevel.CONFIRMED_ACTION, summary="Send to an allowlisted recipient through a channel connector"
    ),
    "connector.call": ActionRule(
        TaskLevel.CONFIRMED_ACTION,
        summary="Any registered connector action: reads and searches run inside the approved scope; sends need approval",
    ),
    "external.publish": ActionRule(
        TaskLevel.CONFIRMED_ACTION, summary="Publish content within approved scope"
    ),
    "spend.any": ActionRule(TaskLevel.CONFIRMED_ACTION, summary="Spending within approved scope"),
    "automation.run_recurring": ActionRule(
        TaskLevel.BOUNDED_AUTOMATION, summary="Run an approved recurring process"
    ),
}

# Kinds with a handler in app/work_cycle.py. Others are held. Connector kinds are
# read-only: the connector registry has no write vocabulary.
EXECUTABLE_KINDS: frozenset[str] = frozenset(
    {
        "draft.write_internal",
        "journal.write",
        "memory.propose",
        "memory.task_write",
        "web.search",
        "web.read",
        "reminder.create",
        "reminder.send",
        "source.read_connector",
        "external.send_message",
        "connector.call",
        "file.write_task",
        "app.run",
    }
)

# Changes to AIC itself are never executed by the task loop.
SELF_CHANGE_KINDS: frozenset[str] = frozenset(
    {
        "self.change_skill",
        "self.change_model",
        "self.change_connector",
        "self.change_policy",
        "self.change_code",
    }
)


def is_known_action(kind: str) -> bool:
    return kind in ACTION_RULES or kind in SELF_CHANGE_KINDS


def decide(
    kind: str,
    approved_level: int,
    action_approved: bool = False,
    owner_self_send: bool = False,
    role: str | None = None,
    allowlisted_send: bool = False,
    read_external: bool = False,
) -> Decision:
    """Return the policy decision for one planned step.

    ``approved_level`` is 0 until the owner approves the global task's scope.
    ``action_approved`` is true only for a one-time owner approval of this step.
    ``owner_self_send`` is true for a message to the owner's own Telegram account while
    the owner setting allows it; such a message needs only draft-level task scope.
    ``role`` is the declared role of a connector.call step. Reads and searches run inside
    the approved scope; a send, or a step with no known role, needs one-time approval.
    ``read_external`` is true when the task already read external text (a web page, a letter,
    a search result). Then a send to a recipient outside the owner's self-send setting and the
    mail allowlist needs one-time approval (owner decision 2026-12-31). Sends to the owner and
    to the allowlist keep their waiver: the list limits who gets the text.
    """

    if kind in SELF_CHANGE_KINDS:
        return Decision.PROPOSE_ONLY
    rule = ACTION_RULES.get(kind)
    if rule is None:
        return Decision.DENY
    if approved_level <= 0:
        return Decision.OWNER_APPROVAL  # the task scope itself is not approved yet
    min_level = rule.min_level
    needs_approval = rule.per_action_approval
    if kind == "connector.call":
        needs_approval = role not in ("read", "search")
    # The owner's self-send setting covers both message steps: the legacy send step and the
    # connector.call send step (role "send") that the shared task path uses.
    to_self = owner_self_send and (kind == "external.send_message" or (kind == "connector.call" and role == "send"))
    # A mail step to an allowlisted recipient is sent by the owner's list, not per letter (2026-12-29).
    to_list = allowlisted_send and kind == "connector.call" and role == "send"
    if to_self or to_list:
        min_level = TaskLevel.DRAFT
        needs_approval = False
    is_send = kind == "external.send_message" or (kind == "connector.call" and role == "send")
    if read_external and is_send and not (to_self or to_list):
        # After external text, only a send outside the owner's own account and allowlist needs approval.
        needs_approval = True
    if approved_level < min_level:
        return Decision.DENY  # the task was approved for a lower level
    if needs_approval and not action_approved:
        return Decision.OWNER_APPROVAL
    return Decision.ALLOW
