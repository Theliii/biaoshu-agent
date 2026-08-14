"""Requirement extraction schemas and value objects."""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from domain import ExecutionContext

from .schemas import DocumentBlock, SourceRef, TableReference

REQUIREMENT_MAX_TIMEOUT_SECONDS = 60.0
REQUIREMENT_MAX_RETRIES = 3
REQUIREMENT_MAX_OUTPUT_TOKENS = 4096


class RequirementType(StrEnum):
    qualification = "qualification"
    technical = "technical"
    commercial = "commercial"
    delivery = "delivery"
    service = "service"
    compliance = "compliance"
    scoring = "scoring"
    other = "other"


def _strip_non_empty(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty")
    return cleaned


class RequirementOutputItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    requirement_text: str
    requirement_type: RequirementType
    source_refs: tuple[SourceRef, ...]
    confidence: float = Field(ge=0.0, le=1.0)
    needs_review: bool

    @field_validator("requirement_text")
    @classmethod
    def _clean_requirement_text(cls, value: str) -> str:
        return _strip_non_empty(value, "requirement_text")

    @field_validator("source_refs")
    @classmethod
    def _require_source_refs(cls, value: tuple[SourceRef, ...]) -> tuple[SourceRef, ...]:
        if not value:
            raise ValueError("source_refs must not be empty")
        return value


class RequirementItem(RequirementOutputItem):
    requirement_id: str
    validation_errors: tuple[str, ...] = Field(default_factory=tuple)

    @field_validator("requirement_id")
    @classmethod
    def _clean_requirement_id(cls, value: str) -> str:
        return _strip_non_empty(value, "requirement_id")

    @field_validator("validation_errors")
    @classmethod
    def _clean_validation_errors(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(error.strip() for error in value if error and error.strip())
        if len(cleaned) != len(value):
            raise ValueError("validation_errors must not contain empty values")
        return cleaned


class RequirementValidationIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    message: str
    item_index: int | None = None
    source_ref: SourceRef | None = None
    retryable: bool = False

    @field_validator("code", "message")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        return _strip_non_empty(value, "value")

    @field_validator("item_index")
    @classmethod
    def _check_item_index(cls, value: int | None) -> int | None:
        if value is not None and value < 0:
            raise ValueError("item_index must be non-negative")
        return value


class RequirementOutputEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    requirements: tuple[RequirementOutputItem, ...]


class RequirementAgentInput(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid", frozen=True)

    execution_context: ExecutionContext
    project_id: str
    document_id: str
    section_ids: tuple[str, ...]
    blocks: tuple[DocumentBlock, ...]
    table_references: tuple[TableReference, ...] = Field(default_factory=tuple)
    model_name: str
    prompt_version: str
    timeout_seconds: float = 30.0
    max_retries: int = 2
    max_output_tokens: int = 4096

    @field_validator("project_id", "document_id", "model_name", "prompt_version")
    @classmethod
    def _clean_required_text(cls, value: str) -> str:
        return _strip_non_empty(value, "value")

    @field_validator("section_ids", mode="before")
    @classmethod
    def _dedupe_section_ids(cls, value: object) -> tuple[str, ...]:
        if value is None:
            raise ValueError("section_ids must not be null")
        if isinstance(value, (str, bytes)):
            raise ValueError("section_ids must be an iterable of strings")
        if not isinstance(value, Iterable):
            raise ValueError("section_ids must be an iterable of strings")

        seen: set[str] = set()
        cleaned: list[str] = []
        for section_id in value:
            if not isinstance(section_id, str):
                raise ValueError("section_ids must contain only strings")
            normalized = section_id.strip()
            if not normalized:
                raise ValueError("section_ids must not contain empty values")
            if normalized not in seen:
                seen.add(normalized)
                cleaned.append(normalized)
        return tuple(cleaned)

    @field_validator("blocks")
    @classmethod
    def _require_blocks(cls, value: tuple[DocumentBlock, ...]) -> tuple[DocumentBlock, ...]:
        if not value:
            raise ValueError("blocks must not be empty")
        return value

    @field_validator("timeout_seconds")
    @classmethod
    def _positive_timeout(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("timeout_seconds must be positive")
        if value > REQUIREMENT_MAX_TIMEOUT_SECONDS:
            raise ValueError(
                f"timeout_seconds must be less than or equal to {REQUIREMENT_MAX_TIMEOUT_SECONDS}"
            )
        return value

    @field_validator("max_retries")
    @classmethod
    def _non_negative_retries(cls, value: int) -> int:
        if value < 0:
            raise ValueError("max_retries must be non-negative")
        if value > REQUIREMENT_MAX_RETRIES:
            raise ValueError(f"max_retries must be less than or equal to {REQUIREMENT_MAX_RETRIES}")
        return value

    @field_validator("max_output_tokens")
    @classmethod
    def _positive_output_tokens(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("max_output_tokens must be positive")
        if value > REQUIREMENT_MAX_OUTPUT_TOKENS:
            raise ValueError(
                "max_output_tokens must be less than or equal to "
                f"{REQUIREMENT_MAX_OUTPUT_TOKENS}"
            )
        return value

    @model_validator(mode="after")
    def _validate_block_document_alignment(self) -> RequirementAgentInput:
        if self.execution_context.project_id != self.project_id:
            raise ValueError("execution_context.project_id must match project_id")
        if any(block.document_id != self.document_id for block in self.blocks):
            raise ValueError("blocks must all belong to the same document_id")
        if any(
            table_reference.document_id != self.document_id
            for table_reference in self.table_references
        ):
            raise ValueError("table_references must all belong to the same document_id")
        return self


class RequirementAgentResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    requirements: tuple[RequirementItem, ...]
    validation_issues: tuple[RequirementValidationIssue, ...] = Field(default_factory=tuple)
    prompt_version: str
    model_name: str
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    latency_ms: int = Field(default=0, ge=0)

    @field_validator("prompt_version", "model_name")
    @classmethod
    def _clean_required_text(cls, value: str) -> str:
        return _strip_non_empty(value, "value")


__all__ = [
    "RequirementAgentInput",
    "RequirementAgentResult",
    "RequirementItem",
    "RequirementOutputEnvelope",
    "RequirementOutputItem",
    "REQUIREMENT_MAX_OUTPUT_TOKENS",
    "REQUIREMENT_MAX_RETRIES",
    "REQUIREMENT_MAX_TIMEOUT_SECONDS",
    "RequirementType",
    "RequirementValidationIssue",
]
