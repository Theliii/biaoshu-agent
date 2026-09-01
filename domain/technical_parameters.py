"""Persisted technical-parameter extraction models."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .requirements import EvidenceReference


class TechnicalParameterItemRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parameter_id: str
    project_id: str
    technical_parameter_run_id: str
    document_id: str
    name: str
    expected_value: str | float | int | None = None
    operator: str | None = None
    unit: str | None = None
    category: str | None = None
    normalized_text: str
    evidence: list[EvidenceReference]
    confidence: float = Field(ge=0, le=1)
    needs_review: bool = True

    @field_validator(
        "parameter_id",
        "project_id",
        "technical_parameter_run_id",
        "document_id",
        "name",
        "normalized_text",
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @field_validator("evidence")
    @classmethod
    def _require_evidence(cls, value: list[EvidenceReference]) -> list[EvidenceReference]:
        if not value:
            raise ValueError("evidence must not be empty")
        return value


__all__ = ["TechnicalParameterItemRecord"]
