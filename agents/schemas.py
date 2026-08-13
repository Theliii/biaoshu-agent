"""Schemas for scoring extraction agents."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from domain import ExecutionContext


class ScoringAgentErrorCode(StrEnum):
    INVALID_JSON = "INVALID_JSON"
    INVALID_SCHEMA = "INVALID_SCHEMA"
    TIMEOUT = "TIMEOUT"
    RETRY_EXHAUSTED = "RETRY_EXHAUSTED"
    POLICY_DENIED = "POLICY_DENIED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    INVALID_REFERENCE = "INVALID_REFERENCE"
    DUPLICATE_ITEM = "DUPLICATE_ITEM"
    MISSING_SCORE = "MISSING_SCORE"


class ScoringRunStatus(StrEnum):
    OK = "OK"
    PARTIAL = "PARTIAL"
    FAILED_VALIDATION = "FAILED_VALIDATION"
    RETRY_EXHAUSTED = "RETRY_EXHAUSTED"
    POLICY_DENIED = "POLICY_DENIED"
    INVALID_JSON = "INVALID_JSON"
    INVALID_SCHEMA = "INVALID_SCHEMA"
    TIMEOUT = "TIMEOUT"


class SourceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str
    page_number: int
    block_id: str
    quote: str

    @field_validator("document_id", "block_id", "quote")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @field_validator("page_number")
    @classmethod
    def _positive_page(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("page_number must be positive")
        return value


class TableReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str
    page_number: int
    block_id: str
    quote: str
    table_name: str | None = None

    @field_validator("document_id", "block_id", "quote")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @field_validator("page_number")
    @classmethod
    def _positive_page(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("page_number must be positive")
        return value


class DocumentBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str
    page_number: int
    block_id: str
    text: str
    block_type: str = "text"

    @field_validator("document_id", "block_id", "text", "block_type")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @field_validator("page_number")
    @classmethod
    def _positive_page(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("page_number must be positive")
        return value


class ScoreItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_name: str
    category: str
    max_score: int
    scoring_rule: str
    required_evidence: list[str]
    source_refs: list[SourceRef]
    confidence: float = Field(ge=0.0, le=1.0)
    needs_review: bool
    validation_errors: list[str] = Field(default_factory=list)

    @field_validator("item_name", "category", "scoring_rule")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @field_validator("max_score")
    @classmethod
    def _positive_score(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("max_score must be positive")
        return value

    @field_validator("required_evidence")
    @classmethod
    def _non_empty_evidence(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("required_evidence must not be empty")
        cleaned = [item.strip() for item in value if item and item.strip()]
        if len(cleaned) != len(value):
            raise ValueError("required_evidence must not contain empty values")
        return cleaned

    @field_validator("source_refs")
    @classmethod
    def _non_empty_source_refs(cls, value: list[SourceRef]) -> list[SourceRef]:
        if not value:
            raise ValueError("source_refs must not be empty")
        return value


class ScoringOutputEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ScoreItem]


class ScoringAgentInput(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    project_id: str
    document_id: str
    section_ids: list[str]
    blocks: list[DocumentBlock]
    table_references: list[TableReference] = Field(default_factory=list)
    execution_context: ExecutionContext
    model_name: str
    prompt_version: str
    timeout_seconds: float = 30.0
    max_retries: int = 2

    @field_validator("project_id", "document_id", "model_name", "prompt_version")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @field_validator("section_ids")
    @classmethod
    def _non_empty_sections(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("section_ids must not be empty")
        cleaned = [section_id.strip() for section_id in value if section_id and section_id.strip()]
        if len(cleaned) != len(value):
            raise ValueError("section_ids must not contain empty values")
        return cleaned

    @field_validator("blocks")
    @classmethod
    def _non_empty_blocks(cls, value: list[DocumentBlock]) -> list[DocumentBlock]:
        if not value:
            raise ValueError("blocks must not be empty")
        return value

    @field_validator("timeout_seconds")
    @classmethod
    def _positive_timeout(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("timeout_seconds must be positive")
        return value

    @field_validator("max_retries")
    @classmethod
    def _retry_bounds(cls, value: int) -> int:
        if value < 0:
            raise ValueError("max_retries must be non-negative")
        return value


class ScoringRunMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_name: str
    prompt_version: str
    status: ScoringRunStatus
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int = 0
    retry_count: int = 0
    error_code: ScoringAgentErrorCode | None = None


class ScoringAgentResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ScoreItem]
    metadata: ScoringRunMetadata
    validation_errors: list[str] = Field(default_factory=list)
