from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, ValidationError

from .database import _portable_source_ref, _redact_export_value


ProfileText = Annotated[StrictStr, Field(min_length=1, max_length=500)]
ProfileKey = Annotated[StrictStr, Field(min_length=1, max_length=80)]
MemoryTag = Annotated[StrictStr, Field(min_length=1, max_length=80)]


class PortableProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    goals: list[ProfileText] = Field(default_factory=list, max_length=40)
    constraints: list[ProfileText] = Field(default_factory=list, max_length=80)
    preferences: dict[ProfileKey, ProfileText] = Field(default_factory=dict, max_length=40)


class PortableMemoryRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: StrictStr = Field(min_length=1, max_length=100)
    kind: StrictStr = Field(min_length=1, max_length=50)
    content: StrictStr = Field(min_length=1, max_length=8000)
    provenance_type: Literal["owner_statement", "model_inference", "external_source"]
    source_ref: StrictStr | None = Field(default=None, max_length=1000)
    status: Literal["candidate", "confirmed", "stale", "revoked"]
    confidence: StrictFloat = Field(ge=0.0, le=1.0)
    privacy_class: Literal["public", "private", "sensitive"]
    tags: list[MemoryTag] = Field(default_factory=list, max_length=32)
    created_at: StrictStr = Field(min_length=1, max_length=100)
    updated_at: StrictStr = Field(min_length=1, max_length=100)
    verified_at: StrictStr | None = Field(default=None, max_length=100)
    source_ref_redacted: StrictBool


class PortableKnowledgeRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: StrictInt = Field(ge=1)
    title: StrictStr = Field(min_length=1, max_length=200)
    content: StrictStr = Field(min_length=1, max_length=12000)
    source_type: Literal[
        "owner_note", "local_file", "primary_source", "external_search", "search_api", "web_api"
    ]
    source_ref: StrictStr | None = Field(default=None, max_length=1000)
    status: Literal["candidate", "verified", "stale", "revoked"]
    storage_permission: Literal["allowed", "temporary", "unknown", "not_applicable"]
    created_at: StrictStr = Field(min_length=1, max_length=100)
    updated_at: StrictStr = Field(min_length=1, max_length=100)
    verified_at: StrictStr | None = Field(default=None, max_length=100)
    source_ref_redacted: StrictBool


class PortableScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_chat_history: Literal["excluded"]
    audit_events: Literal["excluded"]
    daily_journal: Literal["excluded"]
    task_queue: Literal["excluded"]
    credentials: StrictStr = Field(max_length=200)
    sensitive_memory_included: StrictBool
    external_content_without_confirmed_storage_rights: Literal["excluded"]


class PortableExclusions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sensitive_memory_entries: int = Field(ge=0)
    restricted_knowledge_entries: int = Field(ge=0)


class PortableRedactions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    recognized_content_redactions: int = Field(ge=0)
    source_references: int = Field(ge=0)


class PortableBundleV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["aic.portable.bundle"]
    version: Literal[1]
    exported_at: StrictStr = Field(min_length=1, max_length=100)
    profile: PortableProfile
    profile_updated_at: StrictStr | None = Field(default=None, max_length=100)
    memory: list[PortableMemoryRecord] = Field(max_length=500)
    knowledge: list[PortableKnowledgeRecord] = Field(max_length=500)
    scope: PortableScope
    exclusions: PortableExclusions
    redactions: PortableRedactions


@dataclass(frozen=True, slots=True)
class PreparedPortableImport:
    profile: dict[str, Any]
    memory: tuple[dict[str, Any], ...]
    knowledge: tuple[dict[str, Any], ...]
    excluded_sensitive_memory: int
    excluded_restricted_knowledge: int
    recognized_redactions: int
    redacted_source_references: int

    def store_payload(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "memory": list(self.memory),
            "knowledge": list(self.knowledge),
        }

    def preview_summary(self) -> dict[str, Any]:
        return {
            "profile_fields": sorted(self.profile),
            "memory_candidates": len(self.memory),
            "sensitive_memory_included": sum(item["privacy_class"] == "sensitive" for item in self.memory),
            "knowledge_candidates": len(self.knowledge),
            "sensitive_memory_excluded": self.excluded_sensitive_memory,
            "restricted_knowledge_excluded": self.excluded_restricted_knowledge,
            "recognized_redactions": self.recognized_redactions,
            "source_references_sanitized": self.redacted_source_references,
        }


class PortableBundleError(ValueError):
    """The portable file is malformed or outside the explicitly supported schema."""


def prepare_portable_import(bundle: Any, *, include_sensitive: bool = False) -> PreparedPortableImport:
    try:
        parsed = PortableBundleV1.model_validate(bundle)
    except ValidationError as exc:
        # Avoid returning Pydantic's input echoes: a malformed bundle may contain private data.
        raise PortableBundleError("Bundle is invalid or contains unsupported fields.") from exc

    profile, redactions = _redact_export_value(parsed.profile.model_dump())
    memory: list[dict[str, Any]] = []
    knowledge: list[dict[str, Any]] = []
    excluded_sensitive = 0
    excluded_restricted = 0
    sanitized_refs = 0

    for record in parsed.memory:
        if record.privacy_class == "sensitive" and not include_sensitive:
            excluded_sensitive += 1
            continue
        safe_ref, ref_was_redacted = _portable_source_ref(record.source_ref)
        safe_ref, ref_redactions = _redact_export_value(safe_ref)
        safe_kind, kind_redactions = _redact_export_value(record.kind)
        safe_content, content_redactions = _redact_export_value(record.content)
        safe_tags, tag_redactions = _redact_export_value(record.tags)
        memory.append(
            {
                "kind": safe_kind,
                "content": safe_content,
                "provenance_type": record.provenance_type,
                "source_ref": safe_ref,
                "confidence": record.confidence,
                "privacy_class": record.privacy_class,
                "tags": safe_tags,
            }
        )
        redactions += kind_redactions + content_redactions + tag_redactions + ref_redactions
        sanitized_refs += int(ref_was_redacted or record.source_ref_redacted)

    for record in parsed.knowledge:
        is_external = record.source_type in {"primary_source", "external_search", "search_api", "web_api"}
        if record.storage_permission in {"temporary", "unknown"} or (
            is_external and record.storage_permission != "allowed"
        ):
            excluded_restricted += 1
            continue
        safe_ref, ref_was_redacted = _portable_source_ref(record.source_ref)
        safe_ref, ref_redactions = _redact_export_value(safe_ref)
        safe_title, title_redactions = _redact_export_value(record.title)
        safe_content, content_redactions = _redact_export_value(record.content)
        knowledge.append(
            {
                "title": safe_title,
                "content": safe_content,
                "source_type": record.source_type,
                "source_ref": safe_ref,
                "storage_permission": record.storage_permission,
            }
        )
        redactions += title_redactions + content_redactions + ref_redactions
        sanitized_refs += int(ref_was_redacted or record.source_ref_redacted)

    return PreparedPortableImport(
        profile=profile,
        memory=tuple(memory),
        knowledge=tuple(knowledge),
        excluded_sensitive_memory=excluded_sensitive,
        excluded_restricted_knowledge=excluded_restricted,
        recognized_redactions=redactions,
        redacted_source_references=sanitized_refs,
    )
