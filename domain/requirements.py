"""Persisted requirement and response-matrix domain models."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RequirementReviewStatus(StrEnum):
    DRAFT = "DRAFT"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class MatrixResponseStatus(StrEnum):
    DRAFT = "DRAFT"
    PASS = "PASS"
    FAIL = "FAIL"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class EvidenceReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    document_id: str
    page_number: int = Field(ge=1)
    block_id: str
    quote: str

    @field_validator("document_id", "block_id", "quote")
    @classmethod
    def non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("evidence fields must not be empty")
        return value


class RequirementItemRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requirement_id: str
    project_id: str
    requirement_run_id: str
    document_id: str
    requirement_type: str
    title: str
    normalized_text: str
    mandatory: bool = False
    category: str | None = None
    parameter_name: str | None = None
    expected_value: str | float | int | None = None
    operator: str | None = None
    unit: str | None = None
    evidence: list[EvidenceReference]
    confidence: float = Field(ge=0, le=1)
    review_status: RequirementReviewStatus = RequirementReviewStatus.DRAFT


class ResponseMatrixItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matrix_item_id: str
    project_id: str
    requirement_id: str
    response_text: str = ""
    response_status: MatrixResponseStatus = MatrixResponseStatus.DRAFT
    evidence: list[EvidenceReference] = Field(default_factory=list)
    validation_status: MatrixResponseStatus = MatrixResponseStatus.DRAFT
    validation_messages: list[str] = Field(default_factory=list)
    review_status: RequirementReviewStatus = RequirementReviewStatus.DRAFT
