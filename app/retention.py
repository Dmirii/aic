from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RetentionPlan(BaseModel):
    """Owner-selected, preview-first retention windows; None means leave unchanged."""

    model_config = ConfigDict(extra="forbid", strict=True)

    chat_days: int | None = Field(default=None, ge=1, le=3650)
    journal_days: int | None = Field(default=None, ge=1, le=3650)
    audit_days: int | None = Field(default=None, ge=1, le=3650)
    terminal_task_days: int | None = Field(default=None, ge=1, le=3650)

    @model_validator(mode="after")
    def at_least_one_category(self) -> "RetentionPlan":
        if not any(value is not None for value in self.model_dump().values()):
            raise ValueError("Choose at least one retention category.")
        return self

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump()
