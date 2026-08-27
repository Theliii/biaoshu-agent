"""Application services for persisted requirements and response matrices."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from domain import (
    EvidenceReference,
    MatrixResponseStatus,
    RequirementItemRecord,
    RequirementReviewStatus,
    ResponseMatrixItem,
)
from infrastructure.document_repository import DocumentRepository


@dataclass(frozen=True, slots=True)
class ResponseMatrixService:
    repository: DocumentRepository

    def persist_extraction_result(
        self, *, project_id: str, run_id: str, document_id: str, result: dict[str, object]
    ) -> list[RequirementItemRecord]:
        raw_items = result.get("requirements", [])
        if not isinstance(raw_items, list):
            raise ValueError("requirements must be a list")
        items: list[RequirementItemRecord] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                raise ValueError("requirement item must be an object")
            refs = raw.get("source_refs", [])
            item = RequirementItemRecord(
                requirement_id=str(raw.get("requirement_id", f"req_{uuid4().hex}")),
                project_id=project_id,
                requirement_run_id=run_id,
                document_id=document_id,
                requirement_type=str(raw["requirement_type"]),
                title=str(raw["requirement_text"])[:120],
                normalized_text=str(raw["requirement_text"]),
                mandatory=bool(raw.get("mandatory", False)),
                category=str(raw.get("category")) if raw.get("category") else None,
                parameter_name=(
                    str(raw.get("parameter_name")) if raw.get("parameter_name") else None
                ),
                expected_value=raw.get("expected_value"),
                operator=str(raw.get("operator")) if raw.get("operator") else None,
                unit=str(raw.get("unit")) if raw.get("unit") else None,
                evidence=[EvidenceReference.model_validate(ref) for ref in refs],
                confidence=float(raw.get("confidence", 0)),
                review_status=(
                    RequirementReviewStatus.NEEDS_REVIEW
                    if raw.get("needs_review")
                    else RequirementReviewStatus.DRAFT
                ),
            )
            items.append(item)
        return self.repository.replace_requirement_items(
            project_id=project_id, requirement_run_id=run_id, document_id=document_id, items=items
        )

    def create_matrix(self, *, project_id: str) -> list[ResponseMatrixItem]:
        result = []
        for requirement in self.repository.list_requirement_items(project_id=project_id):
            existing = self.repository.list_response_matrix_items(project_id=project_id)
            current = next(
                (item for item in existing if item.requirement_id == requirement.requirement_id),
                None,
            )
            result.append(
                current
                or self.repository.upsert_response_matrix_item(
                    ResponseMatrixItem(
                        matrix_item_id=f"matrix_{uuid4().hex}",
                        project_id=project_id,
                        requirement_id=requirement.requirement_id,
                    )
                )
            )
        return result

    def update_item(
        self,
        *,
        project_id: str,
        matrix_item_id: str,
        response_text: str | None = None,
        review_status: RequirementReviewStatus | None = None,
    ) -> ResponseMatrixItem:
        item = self.repository.get_response_matrix_item(
            project_id=project_id, matrix_item_id=matrix_item_id
        )
        if item is None:
            raise LookupError("response matrix item was not found")
        changes = {}
        if response_text is not None:
            changes["response_text"] = response_text.strip()
        if review_status is not None:
            if review_status is RequirementReviewStatus.APPROVED and not item.response_text.strip():
                raise ValueError("empty response cannot be approved")
            changes["review_status"] = review_status
        return self.repository.upsert_response_matrix_item(item.model_copy(update=changes))

    def validate(self, *, project_id: str) -> list[ResponseMatrixItem]:
        results = []
        requirements = {
            item.requirement_id: item
            for item in self.repository.list_requirement_items(project_id=project_id)
        }
        for item in self.repository.list_response_matrix_items(project_id=project_id):
            requirement = requirements[item.requirement_id]
            messages: list[str] = []
            if requirement.mandatory and not item.response_text.strip():
                messages.append("mandatory requirement has no response")
            if item.response_text.strip() and not item.evidence:
                messages.append("response has no evidence")
            status = MatrixResponseStatus.PASS if not messages else MatrixResponseStatus.FAIL
            if item.response_text.strip() and not item.evidence:
                status = MatrixResponseStatus.NEEDS_REVIEW
            results.append(
                self.repository.upsert_response_matrix_item(
                    item.model_copy(
                        update={
                            "validation_status": status,
                            "validation_messages": messages,
                        }
                    )
                )
            )
        return results
