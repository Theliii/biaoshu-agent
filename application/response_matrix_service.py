"""Application services for persisted requirements and response matrices."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import uuid4

from domain import (
    AUDIT_ACTOR_UNAUTHENTICATED,
    EvidenceReference,
    MatrixResponseStatus,
    RequirementItemRecord,
    RequirementReviewStatus,
    ResponseMatrixItem,
    ResponseMatrixReviewRecord,
    RuleEvaluationContext,
    RuleResult,
    TechnicalParameterItemRecord,
    TechnicalParameterRuleFact,
    aggregate_rule_status,
    derive_requirement_attributes,
    evaluate_response_rules,
    validate_review_transition,
)
from infrastructure.document_repository import DocumentRepository

REQUIREMENT_TITLE_MAX_LENGTH = 120
EVIDENCE_QUOTE_MAX_LENGTH = 400

# No authentication layer exists in this repository yet, so a reviewer identity cannot be
# derived from the request. Reviews are attributed to this explicit placeholder instead of
# an invented user, and README.md records that a production deployment must add real
# authentication and authorization before the review trail means anything.
REVIEWER_ID_UNAUTHENTICATED = AUDIT_ACTOR_UNAUTHENTICATED
_PARAMETER_NAME_TRIM_CHARS = " \t|/、:：，,。;；-—()（）"
_PARAMETER_NAME_TRIM_SUFFIXES: tuple[str, ...] = (
    "必须",
    "应当",
    "应",
    "须",
    "需",
    "为",
    "是",
    "达到",
    "要求",
)


class ResponseMatrixItemNotFoundError(LookupError):
    """Raised when a matrix item does not exist inside the requested project."""


class EvidenceSourceNotFoundError(ValueError):
    """Raised when a selected evidence block does not exist in the project."""


class ReviewNotAllowedError(ValueError):
    """Raised when a review decision is blocked by the current item state."""


@dataclass(frozen=True, slots=True)
class EvidenceSelection:
    """A caller-selected source block, resolved against the project's own blocks.

    Only the locator is accepted from the caller. The quote is read from the stored
    block, so a request cannot attach a fabricated quote to a real block id.
    """

    document_id: str
    page_number: int
    block_id: str


@dataclass(frozen=True, slots=True)
class ResponseMatrixService:
    repository: DocumentRepository

    def list_items(
        self,
        *,
        project_id: str,
        review_status: str | None = None,
        validation_status: str | None = None,
    ) -> list[ResponseMatrixItem]:
        items = self._canonical_matrix_items(project_id=project_id)
        return [
            item
            for item in items
            if (review_status is None or item.review_status.value == review_status)
            and (validation_status is None or item.validation_status.value == validation_status)
        ]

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
            items.append(
                self._requirement_record(
                    raw=raw,
                    project_id=project_id,
                    run_id=run_id,
                    document_id=document_id,
                )
            )
        return self.repository.replace_requirement_items(
            project_id=project_id, requirement_run_id=run_id, document_id=document_id, items=items
        )

    def create_matrix(self, *, project_id: str) -> list[ResponseMatrixItem]:
        """Create a matrix row per requirement, leaving existing rows untouched."""
        requirements = self._canonical_requirement_items(project_id=project_id)
        existing = self._canonical_matrix_item_map(project_id=project_id)
        technical_parameters = self._canonical_technical_parameter_items(project_id=project_id)
        result: list[ResponseMatrixItem] = []
        for requirement in requirements:
            requirement_key = _requirement_canonical_key(requirement)
            current = existing.get(requirement_key)
            if current is not None:
                result.append(current)
                continue
            created = self.repository.insert_response_matrix_item_if_absent(
                _associate_technical_parameter(
                    item=ResponseMatrixItem(
                        matrix_item_id=f"matrix_{uuid4().hex}",
                        project_id=project_id,
                        requirement_id=requirement.requirement_id,
                    ),
                    requirement=requirement,
                    technical_parameters=technical_parameters,
                )
            )
            existing[requirement_key] = created
            result.append(created)
        return result

    def get_item(self, *, project_id: str, matrix_item_id: str) -> ResponseMatrixItem:
        item = self.repository.get_response_matrix_item(
            project_id=project_id, matrix_item_id=matrix_item_id
        )
        if item is None:
            raise ResponseMatrixItemNotFoundError("response matrix item was not found")
        return item

    def update_response(
        self,
        *,
        project_id: str,
        matrix_item_id: str,
        expected_version: int,
        response_text: str | None = None,
        evidence: Sequence[EvidenceSelection] | None = None,
    ) -> ResponseMatrixItem:
        """Edit the authoring fields of one item.

        ``requirement_id`` and ``project_id`` are never taken from the caller, and
        evidence is re-resolved from stored blocks, so an edit cannot re-point an item at
        another requirement or another project's source text.
        """
        item = self.get_item(project_id=project_id, matrix_item_id=matrix_item_id)
        changes: dict[str, object] = {}
        if response_text is not None:
            changes["response_text"] = response_text.strip()
        if evidence is not None:
            changes["evidence"] = self._resolve_evidence(project_id=project_id, selections=evidence)
        if changes:
            # Any authoring change invalidates the previous verdict: rules must run again
            # before the item can be reviewed.
            changes["validation_status"] = MatrixResponseStatus.DRAFT
            changes["rule_results"] = []
        return self.repository.update_response_matrix_item(
            item.model_copy(update=changes), expected_version=expected_version
        )

    def validate(self, *, project_id: str) -> list[ResponseMatrixItem]:
        """Re-run every deterministic rule for the project's matrix.

        The write is skipped when the verdict is unchanged, so repeated validation is
        idempotent down to the optimistic-lock version.
        """
        requirements = self._canonical_requirement_items(project_id=project_id)
        requirements_by_id = {
            requirement.requirement_id: requirement for requirement in requirements
        }
        technical_parameters = self._canonical_technical_parameter_items(project_id=project_id)
        technical_parameter_facts = _technical_parameter_facts(technical_parameters)
        existing = self._canonical_matrix_item_map(project_id=project_id)
        active, deleted = self.repository.list_document_ids_by_status(project_id=project_id)
        context = RuleEvaluationContext(
            active_document_ids=active,
            deleted_document_ids=deleted,
            technical_parameters=technical_parameter_facts,
        )
        results: list[ResponseMatrixItem] = []
        for requirement in requirements:
            item = existing.get(_requirement_canonical_key(requirement))
            if item is None:
                continue
            current_requirement = requirements_by_id.get(item.requirement_id)
            if current_requirement is None:
                continue
            associated_item = _associate_technical_parameter(
                item=item,
                requirement=current_requirement,
                technical_parameters=technical_parameters,
            )
            rule_results = list(
                evaluate_response_rules(
                    requirement=current_requirement,
                    item=associated_item,
                    context=context,
                )
            )
            status = aggregate_rule_status(rule_results)
            if (
                item.technical_parameter_id == associated_item.technical_parameter_id
                and item.rule_results == rule_results
                and item.validation_status is status
            ):
                results.append(item)
                continue
            updated = self.repository.update_response_matrix_item(
                associated_item.model_copy(
                    update={
                        "rule_results": rule_results,
                        "validation_status": status,
                    }
                ),
                expected_version=item.version,
            )
            existing[_requirement_canonical_key(current_requirement)] = updated
            results.append(updated)
        return results

    def validation_of(self, *, project_id: str, matrix_item_id: str) -> list[RuleResult]:
        item = self.get_item(project_id=project_id, matrix_item_id=matrix_item_id)
        return list(item.rule_results)

    def review(
        self,
        *,
        project_id: str,
        matrix_item_id: str,
        review_status: RequirementReviewStatus,
        expected_version: int,
        request_id: str,
        review_comment: str | None = None,
        reviewer_id: str,
    ) -> tuple[ResponseMatrixItem, ResponseMatrixReviewRecord]:
        item = self.get_item(project_id=project_id, matrix_item_id=matrix_item_id)
        previous = item.review_status
        validate_review_transition(previous=previous, new=review_status)
        if review_status is RequirementReviewStatus.APPROVED:
            self._guard_approval(item)
        comment = _normalize_comment(review_comment)
        updated = self.repository.update_response_matrix_item(
            item.model_copy(
                update={
                    "review_status": review_status,
                    "review_comment": comment,
                    "reviewer_id": reviewer_id,
                }
            ),
            expected_version=expected_version,
        )
        record = self.repository.insert_response_matrix_review(
            ResponseMatrixReviewRecord(
                review_id=f"review_{uuid4().hex}",
                project_id=project_id,
                matrix_item_id=matrix_item_id,
                previous_status=previous,
                new_status=review_status,
                reviewer_id=reviewer_id,
                review_comment=comment,
                request_id=request_id,
            )
        )
        return updated, record

    def list_review_history(
        self, *, project_id: str, matrix_item_id: str
    ) -> list[ResponseMatrixReviewRecord]:
        self.get_item(project_id=project_id, matrix_item_id=matrix_item_id)
        return self.repository.list_response_matrix_reviews(
            project_id=project_id, matrix_item_id=matrix_item_id
        )

    def _canonical_matrix_items(self, *, project_id: str) -> list[ResponseMatrixItem]:
        requirements = self._canonical_requirement_items(project_id=project_id)
        requirements_by_id = {
            requirement.requirement_id: requirement for requirement in requirements
        }
        technical_parameters = self._canonical_technical_parameter_items(project_id=project_id)
        items_by_key = self._canonical_matrix_item_map(
            project_id=project_id,
            requirements_by_id=requirements_by_id,
            technical_parameters=technical_parameters,
        )
        result: list[ResponseMatrixItem] = []
        for requirement in requirements:
            item = items_by_key.get(_requirement_canonical_key(requirement))
            if item is not None:
                result.append(item)
        return result

    def _canonical_matrix_item_map(
        self,
        *,
        project_id: str,
        requirements_by_id: dict[str, RequirementItemRecord] | None = None,
        technical_parameters: Sequence[TechnicalParameterItemRecord] | None = None,
    ) -> dict[tuple[str, ...], ResponseMatrixItem]:
        requirements = (
            requirements_by_id
            if requirements_by_id is not None
            else {
                requirement.requirement_id: requirement
                for requirement in self._canonical_requirement_items(project_id=project_id)
            }
        )
        params = (
            list(technical_parameters)
            if technical_parameters is not None
            else self._canonical_technical_parameter_items(project_id=project_id)
        )
        items_by_key: dict[tuple[str, ...], ResponseMatrixItem] = {}
        for item in self.repository.list_response_matrix_items(project_id=project_id):
            requirement = requirements.get(item.requirement_id)
            if requirement is None:
                continue
            key = _requirement_canonical_key(requirement)
            if key in items_by_key:
                continue
            items_by_key[key] = _associate_technical_parameter(
                item=item,
                requirement=requirement,
                technical_parameters=params,
            )
        return items_by_key

    def _canonical_requirement_items(self, *, project_id: str) -> list[RequirementItemRecord]:
        return _deduplicate_requirements(
            self.repository.list_requirement_items(project_id=project_id)
        )

    def _canonical_technical_parameter_items(
        self, *, project_id: str
    ) -> list[TechnicalParameterItemRecord]:
        return _deduplicate_technical_parameters(
            self.repository.list_technical_parameter_items(project_id=project_id)
        )

    def _guard_approval(self, item: ResponseMatrixItem) -> None:
        if not item.response_text.strip():
            raise ReviewNotAllowedError("an empty response cannot be approved")
        if item.validation_status is not MatrixResponseStatus.PASS:
            raise ReviewNotAllowedError("an item must pass rule validation before approval")

    def _requirement_record(
        self,
        *,
        raw: dict[str, object],
        project_id: str,
        run_id: str,
        document_id: str,
    ) -> RequirementItemRecord:
        text = str(raw["requirement_text"])
        derived = derive_requirement_attributes(text)
        refs = raw.get("source_refs", [])
        if not isinstance(refs, list):
            raise ValueError("source_refs must be a list")
        evidence = [EvidenceReference.model_validate(ref) for ref in refs]
        if any(reference.document_id != document_id for reference in evidence):
            raise ValueError("requirement evidence references a foreign document")
        return RequirementItemRecord(
            requirement_id=str(raw.get("requirement_id", f"req_{uuid4().hex}")),
            project_id=project_id,
            requirement_run_id=run_id,
            document_id=document_id,
            requirement_type=str(raw["requirement_type"]),
            title=text[:REQUIREMENT_TITLE_MAX_LENGTH],
            normalized_text=text,
            mandatory=derived.mandatory,
            parameter_name=derived.parameter_name,
            expected_value=derived.expected_value,
            operator=derived.operator,
            unit=derived.unit,
            evidence=evidence,
            confidence=float(str(raw.get("confidence", 0))),
            review_status=(
                RequirementReviewStatus.NEEDS_REVIEW
                if raw.get("needs_review")
                else RequirementReviewStatus.DRAFT
            ),
        )

    def _resolve_evidence(
        self, *, project_id: str, selections: Sequence[EvidenceSelection]
    ) -> list[EvidenceReference]:
        resolved: list[EvidenceReference] = []
        for selection in selections:
            block = self.repository.get_block(
                project_id=project_id,
                document_id=selection.document_id,
                page_number=selection.page_number,
                block_id=selection.block_id,
            )
            if block is None or not block.text.strip():
                raise EvidenceSourceNotFoundError(
                    "evidence source block was not found in this project"
                )
            resolved.append(
                EvidenceReference(
                    document_id=block.document_id,
                    page_number=block.page_number,
                    block_id=block.block_id,
                    quote=block.text.strip()[:EVIDENCE_QUOTE_MAX_LENGTH],
                )
            )
        return resolved


def _normalize_comment(value: str | None) -> str | None:
    if value is None:
        return None
    comment = value.strip()
    return comment or None


def _technical_parameter_facts(
    technical_parameters: Sequence[TechnicalParameterItemRecord],
) -> dict[str, TechnicalParameterRuleFact]:
    return {
        parameter.parameter_id: TechnicalParameterRuleFact(
            parameter_id=parameter.parameter_id,
            document_id=parameter.document_id,
            name=parameter.name,
            expected_value=parameter.expected_value,
            operator=parameter.operator,
            unit=parameter.unit,
            evidence=tuple(parameter.evidence),
            needs_review=parameter.needs_review,
        )
        for parameter in technical_parameters
    }


def _associate_technical_parameter(
    *,
    item: ResponseMatrixItem,
    requirement: RequirementItemRecord,
    technical_parameters: Sequence[TechnicalParameterItemRecord],
) -> ResponseMatrixItem:
    if item.technical_parameter_id is not None:
        if any(
            parameter.parameter_id == item.technical_parameter_id
            for parameter in technical_parameters
        ):
            return item
    matches = [
        parameter
        for parameter in technical_parameters
        if _technical_parameter_matches_requirement(parameter=parameter, requirement=requirement)
    ]
    if len(matches) != 1:
        return item
    return item.model_copy(update={"technical_parameter_id": matches[0].parameter_id})


def _technical_parameter_matches_requirement(
    *,
    parameter: TechnicalParameterItemRecord,
    requirement: RequirementItemRecord,
) -> bool:
    if parameter.project_id != requirement.project_id:
        return False
    if requirement.parameter_name is not None and (
        _normalized_parameter_name(parameter.name)
        != _normalized_parameter_name(requirement.parameter_name)
    ):
        return False
    if requirement.expected_value is not None and _normalized_value(
        parameter.expected_value
    ) != _normalized_value(requirement.expected_value):
        return False
    if requirement.operator is not None and parameter.operator != requirement.operator:
        return False
    if requirement.unit is not None and parameter.unit != requirement.unit:
        return False
    return (
        requirement.parameter_name is not None
        or requirement.expected_value is not None
        or requirement.operator is not None
        or requirement.unit is not None
    )


def _deduplicate_requirements(
    requirements: Sequence[RequirementItemRecord],
) -> list[RequirementItemRecord]:
    deduped: dict[tuple[str, ...], RequirementItemRecord] = {}
    ordered_keys: list[tuple[str, ...]] = []
    for requirement in requirements:
        key = _requirement_canonical_key(requirement)
        if key in deduped:
            continue
        deduped[key] = requirement
        ordered_keys.append(key)
    return [deduped[key] for key in ordered_keys]


def _deduplicate_technical_parameters(
    technical_parameters: Sequence[TechnicalParameterItemRecord],
) -> list[TechnicalParameterItemRecord]:
    deduped: dict[tuple[str, ...], TechnicalParameterItemRecord] = {}
    ordered_keys: list[tuple[str, ...]] = []
    for parameter in technical_parameters:
        key = _technical_parameter_canonical_key(parameter)
        if key in deduped:
            continue
        deduped[key] = parameter
        ordered_keys.append(key)
    return [deduped[key] for key in ordered_keys]


def _requirement_canonical_key(requirement: RequirementItemRecord) -> tuple[str, ...]:
    return (
        _normalized_text(requirement.requirement_type),
        _normalized_text(requirement.normalized_text),
        "1" if requirement.mandatory else "0",
        _normalized_text(requirement.parameter_name),
        _normalized_value(requirement.expected_value) or "",
        _normalized_text(requirement.operator),
        _normalized_text(requirement.unit),
    )


def _technical_parameter_canonical_key(
    parameter: TechnicalParameterItemRecord,
) -> tuple[str, ...]:
    return (
        _normalized_text(parameter.name),
        _normalized_value(parameter.expected_value) or "",
        _normalized_text(parameter.operator),
        _normalized_text(parameter.unit),
        _normalized_text(parameter.category),
        _normalized_text(parameter.normalized_text),
    )


def _normalized_text(value: str | None) -> str:
    if value is None:
        return ""
    return " ".join(value.split()).casefold()


def _normalized_value(value: str | float | int | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _normalized_parameter_name(value: str) -> str:
    name = value.strip(_PARAMETER_NAME_TRIM_CHARS)
    for suffix in _PARAMETER_NAME_TRIM_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            name = name[: -len(suffix)]
            break
    return name.strip(_PARAMETER_NAME_TRIM_CHARS).casefold()


__all__ = [
    "EVIDENCE_QUOTE_MAX_LENGTH",
    "REVIEWER_ID_UNAUTHENTICATED",
    "EvidenceSelection",
    "EvidenceSourceNotFoundError",
    "ResponseMatrixItemNotFoundError",
    "ResponseMatrixService",
    "ReviewNotAllowedError",
]
