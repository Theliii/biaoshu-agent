"""Document parsing domain schemas."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class DocumentFileType(StrEnum):
    PDF = "pdf"
    DOCX = "docx"


class DocumentStatus(StrEnum):
    UPLOADED = "uploaded"
    PARSING = "parsing"
    OCR_REQUIRED = "ocr_required"
    OCR_PENDING = "ocr_pending"
    OCR_RUNNING = "ocr_running"
    PARSED = "parsed"
    FAILED = "failed"
    DELETED = "deleted"


class ParseTaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class RequirementRunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class ScoringRunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class TechnicalParameterRunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class AnalysisRunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class AnalysisRunStage(StrEnum):
    REQUIREMENT_EXTRACTION = "REQUIREMENT_EXTRACTION"
    SCORING_EXTRACTION = "SCORING_EXTRACTION"
    TECHNICAL_PARAMETER_EXTRACTION = "TECHNICAL_PARAMETER_EXTRACTION"
    RESPONSE_MATRIX_INITIALIZATION = "RESPONSE_MATRIX_INITIALIZATION"
    VALIDATION = "VALIDATION"


class AnalysisRunStageStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class ScoringResultStatus(StrEnum):
    OK = "ok"
    PARTIAL = "partial"
    FAILED = "failed"


class ScoringResultItemStatus(StrEnum):
    VALID = "valid"
    NEEDS_REVIEW = "needs_review"


class ParseErrorType(StrEnum):
    VALIDATION_ERROR = "VALIDATION_ERROR"
    UNSUPPORTED_FILE_TYPE = "UNSUPPORTED_FILE_TYPE"
    EMPTY_FILE = "EMPTY_FILE"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    SECURITY_CHECK_FAILED = "SECURITY_CHECK_FAILED"
    PARSER_UNAVAILABLE = "PARSER_UNAVAILABLE"
    PARSER_ERROR = "PARSER_ERROR"
    OCR_REQUIRED = "OCR_REQUIRED"
    NO_TEXT_EXTRACTED = "NO_TEXT_EXTRACTED"
    POLICY_DENIED = "POLICY_DENIED"


class BoundingBox(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x0: float
    y0: float
    x1: float
    y1: float

    @field_validator("x0", "y0", "x1", "y1")
    @classmethod
    def _finite(cls, value: float) -> float:
        if value != value or value in {float("inf"), float("-inf")}:
            raise ValueError("bounding box coordinates must be finite")
        return value


class ParsedTableCell(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_index: int = Field(ge=0)
    column_index: int = Field(ge=0)
    text: str
    row_span: int = Field(default=1, ge=1)
    column_span: int = Field(default=1, ge=1)
    bounding_box: BoundingBox | None = None

    @field_validator("text")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        return value.strip()


class ParsedTable(BaseModel):
    model_config = ConfigDict(extra="forbid")

    table_id: str
    page_number: int = Field(ge=1)
    rows: list[list[str]]
    cells: list[ParsedTableCell]
    bounding_box: BoundingBox | None = None

    @field_validator("table_id")
    @classmethod
    def _non_empty_table_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("table_id must not be empty")
        return value.strip()


class ParsedDocumentBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str
    page_number: int = Field(ge=1)
    block_id: str
    block_type: str
    text: str
    bounding_box: BoundingBox | None = None
    parser_name: str
    parser_version: str
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("document_id", "block_id", "block_type", "parser_name", "parser_version")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @field_validator("text")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        return value.strip()


class DocumentRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str
    project_id: str
    filename: str
    mime_type: str
    file_type: DocumentFileType
    storage_path: str
    checksum: str
    size_bytes: int = Field(ge=0)
    status: DocumentStatus
    page_count: int = Field(default=0, ge=0)
    parser_name: str | None = None
    parser_version: str | None = None


class ParseTaskRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    document_id: str
    project_id: str
    status: ParseTaskStatus
    idempotency_key: str
    attempt_count: int = Field(ge=0)
    error_type: ParseErrorType | None = None
    error_message: str | None = None
    retryable: bool = False
    parser_name: str | None = None
    parser_version: str | None = None


class OcrTaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class OcrPageText(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_number: int = Field(ge=1)
    text: str

    @field_validator("text")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        return value.strip()


class OcrRecognitionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str
    pages: list[OcrPageText]
    blocks: list[ParsedDocumentBlock]
    provider_name: str
    provider_version: str
    request_id: str | None = None

    @field_validator("document_id", "provider_name", "provider_version")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class OcrTaskRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    document_id: str
    project_id: str
    source_parse_task_id: str
    status: OcrTaskStatus
    idempotency_key: str
    attempt_count: int = Field(ge=0)
    error_code: str | None = None
    error_message: str | None = None
    retryable: bool = False
    provider_name: str | None = None
    provider_version: str | None = None
    result_json: dict[str, Any] | None = None
    lease_owner: str | None = None
    lease_expires_at: str | None = None
    execution_context_json: dict[str, Any] | None = None

    @field_validator(
        "task_id",
        "document_id",
        "project_id",
        "source_parse_task_id",
        "idempotency_key",
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class OcrTaskView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    document_id: str
    project_id: str
    source_parse_task_id: str
    status: OcrTaskStatus
    idempotency_key: str
    attempt_count: int = Field(ge=0)
    error_code: str | None = None
    error_message: str | None = None
    retryable: bool = False
    provider_name: str | None = None
    provider_version: str | None = None
    created_at: str
    updated_at: str
    result_json: dict[str, Any] | None = None
    lease_owner: str | None = None
    lease_expires_at: str | None = None
    execution_context_json: dict[str, Any] | None = None

    @field_validator(
        "task_id",
        "document_id",
        "project_id",
        "source_parse_task_id",
        "idempotency_key",
        "created_at",
        "updated_at",
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class RequirementRunRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    project_id: str
    document_id: str
    operation_name: str
    idempotency_key: str
    request_fingerprint: str
    status: RequirementRunStatus
    result_json: dict[str, object] | None = None
    error_code: str | None = None
    error_message: str | None = None

    @field_validator(
        "run_id",
        "project_id",
        "document_id",
        "operation_name",
        "idempotency_key",
        "request_fingerprint",
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class RequirementRunView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    project_id: str
    document_id: str
    status: RequirementRunStatus
    error_code: str | None = None
    error_message: str | None = None
    created_at: str
    updated_at: str
    result_json: dict[str, object] | None = None

    @field_validator("run_id", "project_id", "document_id", "created_at", "updated_at")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class ScoringRunRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    project_id: str
    document_id: str
    requirement_run_id: str
    operation_name: str
    idempotency_key: str
    request_fingerprint: str
    status: ScoringRunStatus
    result_json: dict[str, object] | None = None
    error_code: str | None = None
    error_message: str | None = None

    @field_validator(
        "run_id",
        "project_id",
        "document_id",
        "requirement_run_id",
        "operation_name",
        "idempotency_key",
        "request_fingerprint",
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class ScoringRunView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    requirement_run_id: str
    document_id: str
    status: ScoringRunStatus
    error_code: str | None = None
    error_message: str | None = None
    created_at: str
    updated_at: str
    result_json: dict[str, object] | None = None

    @field_validator("run_id", "requirement_run_id", "document_id", "created_at", "updated_at")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class ScoringResultView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scoring_run_id: str
    requirement_run_id: str
    document_id: str
    status: ScoringRunStatus
    error_code: str | None = None
    error_message: str | None = None
    created_at: str
    updated_at: str
    result_json: dict[str, object] | None = None

    @field_validator(
        "scoring_run_id",
        "requirement_run_id",
        "document_id",
        "created_at",
        "updated_at",
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class TechnicalParameterRunRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    project_id: str
    document_id: str
    operation_name: str
    idempotency_key: str
    request_fingerprint: str
    status: TechnicalParameterRunStatus
    result_json: dict[str, object] | None = None
    error_code: str | None = None
    error_message: str | None = None

    @field_validator(
        "run_id",
        "project_id",
        "document_id",
        "operation_name",
        "idempotency_key",
        "request_fingerprint",
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class TechnicalParameterRunView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    project_id: str
    document_id: str
    status: TechnicalParameterRunStatus
    error_code: str | None = None
    error_message: str | None = None
    created_at: str
    updated_at: str
    result_json: dict[str, object] | None = None

    @field_validator("run_id", "project_id", "document_id", "created_at", "updated_at")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class AnalysisRunStageRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: AnalysisRunStage
    status: AnalysisRunStageStatus
    error_code: str | None = None
    error_message: str | None = None
    requirement_run_id: str | None = None
    technical_parameter_run_id: str | None = None
    scoring_run_ids: list[str] | None = None
    scoring_item_count: int | None = Field(default=None, ge=0)
    canonical_scoring_item_count: int | None = Field(default=None, ge=0)
    matrix_item_count: int | None = Field(default=None, ge=0)
    validation_item_count: int | None = Field(default=None, ge=0)


class AnalysisRunRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    project_id: str
    document_id: str
    operation_name: str
    idempotency_key: str
    request_fingerprint: str
    status: AnalysisRunStatus
    stages: list[AnalysisRunStageRecord]
    result_json: dict[str, object] | None = None
    error_code: str | None = None
    error_message: str | None = None
    execution_context_json: dict[str, Any] | None = None

    @field_validator(
        "run_id",
        "project_id",
        "document_id",
        "operation_name",
        "idempotency_key",
        "request_fingerprint",
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class AnalysisRunView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    project_id: str
    document_id: str
    status: AnalysisRunStatus
    stages: list[AnalysisRunStageRecord]
    error_code: str | None = None
    error_message: str | None = None
    created_at: str
    updated_at: str
    result_json: dict[str, object] | None = None
    execution_context_json: dict[str, Any] | None = None

    @field_validator("run_id", "project_id", "document_id", "created_at", "updated_at")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


SCORING_RUBRIC_VERSION = "scoring-rubric-v1"
"""Version of the scoring rule set enforced by `ScoringResult`.

The rules covered by this version are the ones the repository actually grounds:
`score_value` is a positive integer taken from the cited tender text, every item
carries at least one verified `source_ref` and one required evidence entry, an
item may appear only once per `(item_name, category, score_value, first quote)`,
and `summary` is recomputed from the validated items. Bump this constant whenever
those rules change so that the request fingerprint changes with them.
"""


class ScoringResultSourceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str
    page_number: int = Field(ge=1)
    block_id: str
    quote: str

    @field_validator("document_id", "block_id", "quote")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class ScoringResultItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_name: str
    category: str
    score_value: int = Field(gt=0)
    status: ScoringResultItemStatus
    explanation: str
    required_evidence: list[str]
    source_refs: list[ScoringResultSourceRef]

    @field_validator("item_name", "category", "explanation")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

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
    def _non_empty_source_refs(
        cls, value: list[ScoringResultSourceRef]
    ) -> list[ScoringResultSourceRef]:
        if not value:
            raise ValueError("source_refs must not be empty")
        return value


class ScoringResultSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_count: int = Field(ge=0)
    total_score: int = Field(ge=0)


class ScoringResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result_version: str = "scoring-result-v1"
    rubric_version: str = SCORING_RUBRIC_VERSION
    scoring_run_id: str
    requirement_run_id: str
    document_id: str
    status: ScoringResultStatus
    items: list[ScoringResultItem]
    summary: ScoringResultSummary
    error_code: str | None = None
    error_message: str | None = None

    @field_validator(
        "result_version",
        "rubric_version",
        "scoring_run_id",
        "requirement_run_id",
        "document_id",
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @model_validator(mode="after")
    def _validate_summary(self) -> ScoringResult:
        if self.status is ScoringResultStatus.FAILED:
            if self.items:
                raise ValueError("failed scoring results must not contain items")
            if self.summary.total_score != 0:
                raise ValueError("failed scoring results must have zero total_score")
            if self.summary.item_count != 0:
                raise ValueError("failed scoring results must have zero item_count")
            if self.error_code is None:
                raise ValueError("failed scoring results must include error_code")
            if self.error_message is None:
                raise ValueError("failed scoring results must include error_message")
            return self

        item_count = len(self.items)
        total_score = sum(item.score_value for item in self.items)
        if self.summary.item_count != item_count:
            raise ValueError("summary.item_count must match the number of items")
        if self.summary.total_score != total_score:
            raise ValueError("summary.total_score must match the item score sum")

        seen_keys: set[tuple[str, str, int, str]] = set()
        for item in self.items:
            key = (
                item.item_name.casefold(),
                item.category.casefold(),
                item.score_value,
                item.source_refs[0].quote,
            )
            if key in seen_keys:
                raise ValueError("scoring items must not contain duplicates")
            seen_keys.add(key)

        if self.status is ScoringResultStatus.OK:
            if self.error_code is not None:
                raise ValueError("ok scoring results must not include error_code")
            if self.error_message is not None:
                raise ValueError("ok scoring results must not include error_message")
            return self

        if not self.items:
            raise ValueError("partial scoring results must contain at least one item")
        if self.error_code is None:
            raise ValueError("partial scoring results must include error_code")
        if self.error_message is None:
            raise ValueError("partial scoring results must include error_message")
        return self


class DocumentUploadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    filename: str
    mime_type: str
    content: bytes
    idempotency_key: str | None = None

    @field_validator("project_id", "filename", "mime_type")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class ParseDocumentRequest(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    document_id: str
    file_path: Path
    file_type: DocumentFileType


class ParseDocumentResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str
    page_count: int = Field(ge=0)
    blocks: list[ParsedDocumentBlock]
    tables: list[ParsedTable] = Field(default_factory=list)
    parser_name: str
    parser_version: str

    @field_validator("document_id", "parser_name", "parser_version")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()
