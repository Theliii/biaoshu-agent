"""Document parsing domain schemas."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class DocumentFileType(StrEnum):
    PDF = "pdf"
    DOCX = "docx"


class DocumentStatus(StrEnum):
    UPLOADED = "uploaded"
    PARSING = "parsing"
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
