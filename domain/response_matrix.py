"""Response matrix domain objects and invariants."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from agents import SourceRef


class ResponseStatus(StrEnum):
    SATISFIED = "SATISFIED"
    PARTIAL = "PARTIAL"
    MISSING = "MISSING"
    CONFLICT = "CONFLICT"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


@dataclass(frozen=True, slots=True)
class ResponseMatrixRow:
    row_id: str
    item_name: str
    category: str
    max_score: int
    scoring_rule: str
    status: ResponseStatus
    decision_reason: str
    tender_source_refs: tuple[SourceRef, ...]
    company_source_refs: tuple[SourceRef, ...]

    def __post_init__(self) -> None:
        if not self.row_id.strip():
            raise ValueError("row_id must not be empty")
        if not self.item_name.strip():
            raise ValueError("item_name must not be empty")
        if not self.category.strip():
            raise ValueError("category must not be empty")
        if self.max_score <= 0:
            raise ValueError("max_score must be positive")
        if not self.scoring_rule.strip():
            raise ValueError("scoring_rule must not be empty")
        if not self.decision_reason.strip():
            raise ValueError("decision_reason must not be empty")
        if not self.tender_source_refs:
            raise ValueError("every row must cite tender source refs")
        if self.status is ResponseStatus.SATISFIED and not self.company_source_refs:
            raise ValueError("SATISFIED rows must cite company source refs")
        if (
            self.status in {ResponseStatus.PARTIAL, ResponseStatus.CONFLICT}
            and not self.company_source_refs
        ):
            raise ValueError("PARTIAL and CONFLICT rows must cite company source refs")

    @property
    def source_refs(self) -> tuple[SourceRef, ...]:
        return self.tender_source_refs + self.company_source_refs
