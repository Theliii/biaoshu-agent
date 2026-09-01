"""Persisted requirement and response-matrix domain models."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

# A review comment is human prose about a decision, not document text, so it is bounded
# rather than free: the cap keeps a pasted tender chapter out of the review history.
REVIEW_COMMENT_MAX_LENGTH = 2000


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


class RuleStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class RuleCode(StrEnum):
    MANDATORY_RESPONSE_REQUIRED = "mandatory_response_required"
    EVIDENCE_REQUIRED = "evidence_required"
    TECHNICAL_PARAMETER_COMPLETE = "technical_parameter_complete"
    DELETED_SOURCE_INVALID = "deleted_source_invalid"
    UNSUPPORTED_CLAIM_REQUIRES_REVIEW = "unsupported_claim_requires_review"


class ReviewAgentRunStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class ReviewSuggestionAction(StrEnum):
    NEEDS_REVIEW = "NEEDS_REVIEW"
    REJECTED = "REJECTED"
    HUMAN_REVIEW = "HUMAN_REVIEW"


class ReviewSuggestionReasonCode(StrEnum):
    MISSING_MANDATORY_RESPONSE_TEXT = "missing_mandatory_response_text"
    RESPONSE_MISSING_EVIDENCE = "response_missing_evidence"
    DELETED_OR_UNAVAILABLE_EVIDENCE_SOURCE = "deleted_or_unavailable_evidence_source"
    INCOMPLETE_TECHNICAL_PARAMETER = "incomplete_technical_parameter"
    VALIDATION_FAIL = "validation_fail"
    VALIDATION_NEEDS_REVIEW = "validation_needs_review"
    VALIDATION_NOT_RUN = "validation_not_run"
    UNSUPPORTED_COMMITMENT_WITHOUT_EVIDENCE = "unsupported_commitment_without_evidence"


class InvalidReviewTransitionError(ValueError):
    """Raised when a review status change is not part of the allowed state machine."""


# DRAFT is the authoring state and NEEDS_REVIEW the only gate into a decision, so an
# item can never be approved without having been submitted. An APPROVED item may be
# reopened for review but not silently dropped back to DRAFT, and a REJECTED item must
# go back through authoring before it can be submitted again.
REVIEW_TRANSITIONS: Mapping[RequirementReviewStatus, frozenset[RequirementReviewStatus]] = {
    RequirementReviewStatus.DRAFT: frozenset({RequirementReviewStatus.NEEDS_REVIEW}),
    RequirementReviewStatus.NEEDS_REVIEW: frozenset(
        {RequirementReviewStatus.APPROVED, RequirementReviewStatus.REJECTED}
    ),
    RequirementReviewStatus.APPROVED: frozenset({RequirementReviewStatus.NEEDS_REVIEW}),
    RequirementReviewStatus.REJECTED: frozenset({RequirementReviewStatus.DRAFT}),
}


def validate_review_transition(
    *,
    previous: RequirementReviewStatus,
    new: RequirementReviewStatus,
) -> RequirementReviewStatus:
    """Return ``new`` when the transition is allowed, otherwise raise."""
    if new not in REVIEW_TRANSITIONS[previous]:
        raise InvalidReviewTransitionError(
            f"review status cannot move from {previous.value} to {new.value}"
        )
    return new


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


class RuleResult(BaseModel):
    """One deterministic rule verdict.

    ``message`` is chosen from a fixed table in ``domain.requirement_rules``; it never
    embeds document text, response text or provider output.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    rule_code: RuleCode
    status: RuleStatus
    message: str = Field(min_length=1, max_length=200)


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
    technical_parameter_id: str | None = None
    response_text: str = ""
    response_status: MatrixResponseStatus = MatrixResponseStatus.DRAFT
    evidence: list[EvidenceReference] = Field(default_factory=list)
    validation_status: MatrixResponseStatus = MatrixResponseStatus.DRAFT
    rule_results: list[RuleResult] = Field(default_factory=list)
    review_status: RequirementReviewStatus = RequirementReviewStatus.DRAFT
    review_comment: str | None = Field(default=None, max_length=REVIEW_COMMENT_MAX_LENGTH)
    reviewer_id: str | None = None
    # Incremented on every persisted change and used as the optimistic-lock token, so two
    # concurrent reviewers cannot both write a decision on top of the same read.
    version: int = Field(default=1, ge=1)


class ResponseMatrixReviewRecord(BaseModel):
    """One immutable entry in the review history of a response matrix item."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    review_id: str
    project_id: str
    matrix_item_id: str
    previous_status: RequirementReviewStatus
    new_status: RequirementReviewStatus
    reviewer_id: str
    review_comment: str | None = Field(default=None, max_length=REVIEW_COMMENT_MAX_LENGTH)
    request_id: str
    created_at: str | None = None


class ReviewSuggestionRecord(BaseModel):
    """One deterministic reviewer checklist entry produced for a matrix item."""

    model_config = ConfigDict(extra="forbid")

    suggestion_id: str
    review_agent_run_id: str
    project_id: str
    matrix_item_id: str
    reason_code: ReviewSuggestionReasonCode
    suggested_action: ReviewSuggestionAction
    message: str = Field(min_length=1, max_length=300)
    evidence_refs: list[EvidenceReference] = Field(default_factory=list)
    validation_rule_code: RuleCode | None = None
    validation_rule_status: RuleStatus | None = None
    created_at: str | None = None

    @field_validator(
        "suggestion_id",
        "review_agent_run_id",
        "project_id",
        "matrix_item_id",
        "message",
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value


class ReviewAgentRunRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    project_id: str
    operation_name: str
    idempotency_key: str
    request_fingerprint: str
    status: ReviewAgentRunStatus
    result_json: dict[str, object] | None = None
    error_code: str | None = None
    error_message: str | None = None
    execution_context_json: dict[str, object] | None = None

    @field_validator(
        "run_id", "project_id", "operation_name", "idempotency_key", "request_fingerprint"
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value


class ReviewAgentRunView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    project_id: str
    status: ReviewAgentRunStatus
    error_code: str | None = None
    error_message: str | None = None
    created_at: str
    updated_at: str
    result_json: dict[str, object] | None = None
    execution_context_json: dict[str, object] | None = None

    @field_validator("run_id", "project_id", "created_at", "updated_at")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value
