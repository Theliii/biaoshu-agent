"""Deterministic reviewer checklist generation for response-matrix items."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from uuid import uuid4

from domain import ExecutionContext
from domain.context import execution_context_to_json
from domain.requirements import (
    EvidenceReference,
    MatrixResponseStatus,
    ResponseMatrixItem,
    ReviewAgentRunRecord,
    ReviewAgentRunStatus,
    ReviewAgentRunView,
    ReviewSuggestionAction,
    ReviewSuggestionReasonCode,
    ReviewSuggestionRecord,
    RuleCode,
    RuleResult,
    RuleStatus,
)
from domain.technical_parameters import TechnicalParameterItemRecord
from infrastructure.document_repository import DocumentRepository

REVIEW_AGENT_OPERATION = "run_review_agent"
REVIEW_AGENT_RULE_VERSION = "review-agent-rules-v1"


class ReviewAgentError(RuntimeError):
    """Raised when the local review assistant cannot produce a run safely."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class ReviewAgentService:
    document_repository: DocumentRepository

    def run_review_agent(
        self,
        *,
        project_id: str,
        execution_context: ExecutionContext,
        idempotency_key: str | None = None,
    ) -> tuple[ReviewAgentRunRecord, list[ReviewSuggestionRecord]]:
        request_fingerprint = _build_request_fingerprint(
            project_id=project_id,
            execution_context=execution_context,
        )
        effective_idempotency_key = (
            _normalize_idempotency_key(idempotency_key)
            if idempotency_key is not None
            else f"auto:{uuid4().hex}"
        )
        run = self.document_repository.insert_review_agent_run_if_absent(
            ReviewAgentRunRecord(
                run_id=_run_id(),
                project_id=project_id,
                operation_name=REVIEW_AGENT_OPERATION,
                idempotency_key=effective_idempotency_key,
                request_fingerprint=request_fingerprint,
                status=ReviewAgentRunStatus.PENDING,
                execution_context_json=execution_context_to_json(execution_context),
            )
        )
        if run.request_fingerprint != request_fingerprint:
            raise ValueError(
                "idempotency_key was already used for a different review agent request"
            )
        if run.status in {ReviewAgentRunStatus.COMPLETED, ReviewAgentRunStatus.FAILED}:
            return run, self.document_repository.list_review_suggestions(
                project_id=project_id,
                review_agent_run_id=run.run_id,
            )

        self.document_repository.mark_review_agent_run_running(
            project_id=project_id,
            operation_name=REVIEW_AGENT_OPERATION,
            idempotency_key=effective_idempotency_key,
            request_fingerprint=request_fingerprint,
        )
        try:
            matrix_items = self.document_repository.list_response_matrix_items(
                project_id=project_id
            )
            technical_parameter_items = {
                item.parameter_id: item
                for item in self.document_repository.list_technical_parameter_items(
                    project_id=project_id
                )
            }
            active_document_ids, deleted_document_ids = (
                self.document_repository.list_document_ids_by_status(project_id=project_id)
            )
            suggestions = _build_suggestions(
                project_id=project_id,
                review_agent_run_id=run.run_id,
                matrix_items=matrix_items,
                technical_parameter_items=technical_parameter_items,
                active_document_ids=active_document_ids,
                deleted_document_ids=deleted_document_ids,
            )
            stored_suggestions = self.document_repository.replace_review_suggestions(
                project_id=project_id,
                review_agent_run_id=run.run_id,
                suggestions=suggestions,
            )
            completed = self.document_repository.mark_review_agent_run_completed(
                project_id=project_id,
                operation_name=REVIEW_AGENT_OPERATION,
                idempotency_key=effective_idempotency_key,
                request_fingerprint=request_fingerprint,
                result_json={
                    "rule_version": REVIEW_AGENT_RULE_VERSION,
                    "matrix_item_count": len(matrix_items),
                    "suggestion_count": len(stored_suggestions),
                },
            )
        except ValueError as exc:
            failed = self.document_repository.mark_review_agent_run_failed(
                project_id=project_id,
                operation_name=REVIEW_AGENT_OPERATION,
                idempotency_key=effective_idempotency_key,
                request_fingerprint=request_fingerprint,
                error_code="review_agent_request_invalid",
                error_message="review agent request is invalid",
                result_json={"rule_version": REVIEW_AGENT_RULE_VERSION},
            )
            raise ReviewAgentError(
                failed.error_code or "review_agent_request_invalid",
                failed.error_message or "review agent request is invalid",
            ) from exc
        return completed, stored_suggestions

    def get_review_agent_run(self, *, project_id: str, run_id: str) -> ReviewAgentRunView:
        run = self.document_repository.get_review_agent_run_by_run_id(
            project_id=project_id,
            run_id=run_id,
        )
        if run is None:
            raise ValueError("review agent run was not found")
        return run

    def list_review_suggestions(
        self, *, project_id: str, review_agent_run_id: str | None = None
    ) -> list[ReviewSuggestionRecord]:
        return self.document_repository.list_review_suggestions(
            project_id=project_id,
            review_agent_run_id=review_agent_run_id,
        )


def _build_suggestions(
    *,
    project_id: str,
    review_agent_run_id: str,
    matrix_items: list[ResponseMatrixItem],
    technical_parameter_items: dict[str, TechnicalParameterItemRecord],
    active_document_ids: frozenset[str],
    deleted_document_ids: frozenset[str],
) -> list[ReviewSuggestionRecord]:
    suggestions: list[ReviewSuggestionRecord] = []
    for item in matrix_items:
        item_suggestions = _suggestions_from_matrix_state(
            project_id=project_id,
            review_agent_run_id=review_agent_run_id,
            item=item,
            technical_parameter_items=technical_parameter_items,
            active_document_ids=active_document_ids,
            deleted_document_ids=deleted_document_ids,
        )
        item_suggestions.extend(
            _suggestions_for_validation_status(
                project_id=project_id,
                review_agent_run_id=review_agent_run_id,
                item=item,
                offset=len(suggestions) + len(item_suggestions),
            )
        )
        for result in item.rule_results:
            if result.status not in {RuleStatus.FAIL, RuleStatus.NEEDS_REVIEW}:
                continue
            suggestion = _suggestion_for_rule_result(
                project_id=project_id,
                review_agent_run_id=review_agent_run_id,
                item=item,
                result=result,
                index=len(suggestions) + len(item_suggestions),
            )
            if suggestion is not None:
                item_suggestions.append(suggestion)
        suggestions.extend(_dedupe_suggestions(item_suggestions))
    return suggestions


def _suggestions_from_matrix_state(
    *,
    project_id: str,
    review_agent_run_id: str,
    item: ResponseMatrixItem,
    technical_parameter_items: dict[str, TechnicalParameterItemRecord],
    active_document_ids: frozenset[str],
    deleted_document_ids: frozenset[str],
) -> list[ReviewSuggestionRecord]:
    suggestions: list[ReviewSuggestionRecord] = []
    response_text = item.response_text.strip()
    if not response_text:
        suggestions.append(
            _suggestion(
                project_id=project_id,
                review_agent_run_id=review_agent_run_id,
                item=item,
                index=0,
                reason_code=ReviewSuggestionReasonCode.MISSING_MANDATORY_RESPONSE_TEXT,
                action=ReviewSuggestionAction.REJECTED,
                message="response text is missing",
                evidence_refs=[],
                validation_rule_code=None,
                validation_rule_status=None,
            )
        )
    if not item.evidence:
        suggestions.append(
            _suggestion(
                project_id=project_id,
                review_agent_run_id=review_agent_run_id,
                item=item,
                index=len(suggestions),
                reason_code=ReviewSuggestionReasonCode.RESPONSE_MISSING_EVIDENCE,
                action=ReviewSuggestionAction.NEEDS_REVIEW,
                message="response lacks evidence references",
                evidence_refs=[],
                validation_rule_code=None,
                validation_rule_status=None,
            )
        )
    if item.evidence and _has_unavailable_evidence(
        item=item,
        active_document_ids=active_document_ids,
        deleted_document_ids=deleted_document_ids,
    ):
        suggestions.append(
            _suggestion(
                project_id=project_id,
                review_agent_run_id=review_agent_run_id,
                item=item,
                index=len(suggestions),
                reason_code=ReviewSuggestionReasonCode.DELETED_OR_UNAVAILABLE_EVIDENCE_SOURCE,
                action=ReviewSuggestionAction.REJECTED,
                message="evidence source is unavailable",
                evidence_refs=list(item.evidence),
                validation_rule_code=None,
                validation_rule_status=None,
            )
        )
    if item.technical_parameter_id is not None:
        parameter = technical_parameter_items.get(item.technical_parameter_id)
        if parameter is None or _technical_parameter_is_incomplete(parameter):
            suggestions.append(
                _suggestion(
                    project_id=project_id,
                    review_agent_run_id=review_agent_run_id,
                    item=item,
                    index=len(suggestions),
                    reason_code=ReviewSuggestionReasonCode.INCOMPLETE_TECHNICAL_PARAMETER,
                    action=ReviewSuggestionAction.NEEDS_REVIEW,
                    message="linked technical parameter is incomplete",
                    evidence_refs=list(item.evidence),
                    validation_rule_code=None,
                    validation_rule_status=None,
                )
            )
    if response_text and _looks_like_unsupported_commitment(response_text):
        suggestions.append(
            _suggestion(
                project_id=project_id,
                review_agent_run_id=review_agent_run_id,
                item=item,
                index=len(suggestions),
                reason_code=ReviewSuggestionReasonCode.UNSUPPORTED_COMMITMENT_WITHOUT_EVIDENCE,
                action=ReviewSuggestionAction.HUMAN_REVIEW,
                message="response text contains an unsupported commitment",
                evidence_refs=list(item.evidence),
                validation_rule_code=None,
                validation_rule_status=None,
            )
        )
    return suggestions


def _suggestions_for_validation_status(
    *,
    project_id: str,
    review_agent_run_id: str,
    item: ResponseMatrixItem,
    offset: int,
) -> list[ReviewSuggestionRecord]:
    if item.validation_status not in {
        MatrixResponseStatus.FAIL,
        MatrixResponseStatus.NEEDS_REVIEW,
    }:
        return []
    matching_rule = _first_rule_with_status(item.rule_results, item.validation_status)
    if matching_rule is None:
        return []
    reason_code = (
        ReviewSuggestionReasonCode.VALIDATION_FAIL
        if item.validation_status is MatrixResponseStatus.FAIL
        else ReviewSuggestionReasonCode.VALIDATION_NEEDS_REVIEW
    )
    action = (
        ReviewSuggestionAction.REJECTED
        if item.validation_status is MatrixResponseStatus.FAIL
        else ReviewSuggestionAction.NEEDS_REVIEW
    )
    status = (
        RuleStatus.FAIL
        if item.validation_status is MatrixResponseStatus.FAIL
        else RuleStatus.NEEDS_REVIEW
    )
    return [
        _suggestion(
            project_id=project_id,
            review_agent_run_id=review_agent_run_id,
            item=item,
            index=offset,
            reason_code=reason_code,
            action=action,
            message=(
                "response matrix item failed deterministic validation"
                if item.validation_status is MatrixResponseStatus.FAIL
                else "response matrix item needs reviewer decision"
            ),
            evidence_refs=_rule_evidence_refs(item=item, rule_code=matching_rule.rule_code)
            if matching_rule is not None
            else [],
            validation_rule_code=None if matching_rule is None else matching_rule.rule_code,
            validation_rule_status=status,
        )
    ]


def _suggestion_for_rule_result(
    *,
    project_id: str,
    review_agent_run_id: str,
    item: ResponseMatrixItem,
    result: RuleResult,
    index: int,
) -> ReviewSuggestionRecord | None:
    mapping = _RULE_REASON_ACTIONS.get(result.rule_code)
    if mapping is None:
        return None
    reason_code, action = mapping
    if (
        result.rule_code is RuleCode.MANDATORY_RESPONSE_REQUIRED
        and result.status is RuleStatus.NEEDS_REVIEW
    ):
        reason_code = ReviewSuggestionReasonCode.VALIDATION_NEEDS_REVIEW
        action = ReviewSuggestionAction.NEEDS_REVIEW
    if result.rule_code is RuleCode.UNSUPPORTED_CLAIM_REQUIRES_REVIEW:
        action = ReviewSuggestionAction.HUMAN_REVIEW
    return _suggestion(
        project_id=project_id,
        review_agent_run_id=review_agent_run_id,
        item=item,
        index=index,
        reason_code=reason_code,
        action=action,
        message=result.message,
        evidence_refs=_rule_evidence_refs(item=item, rule_code=result.rule_code),
        validation_rule_code=result.rule_code,
        validation_rule_status=result.status,
    )


_RULE_REASON_ACTIONS: dict[RuleCode, tuple[ReviewSuggestionReasonCode, ReviewSuggestionAction]] = {
    RuleCode.MANDATORY_RESPONSE_REQUIRED: (
        ReviewSuggestionReasonCode.MISSING_MANDATORY_RESPONSE_TEXT,
        ReviewSuggestionAction.REJECTED,
    ),
    RuleCode.EVIDENCE_REQUIRED: (
        ReviewSuggestionReasonCode.RESPONSE_MISSING_EVIDENCE,
        ReviewSuggestionAction.NEEDS_REVIEW,
    ),
    RuleCode.TECHNICAL_PARAMETER_COMPLETE: (
        ReviewSuggestionReasonCode.INCOMPLETE_TECHNICAL_PARAMETER,
        ReviewSuggestionAction.NEEDS_REVIEW,
    ),
    RuleCode.DELETED_SOURCE_INVALID: (
        ReviewSuggestionReasonCode.DELETED_OR_UNAVAILABLE_EVIDENCE_SOURCE,
        ReviewSuggestionAction.REJECTED,
    ),
    RuleCode.UNSUPPORTED_CLAIM_REQUIRES_REVIEW: (
        ReviewSuggestionReasonCode.UNSUPPORTED_COMMITMENT_WITHOUT_EVIDENCE,
        ReviewSuggestionAction.HUMAN_REVIEW,
    ),
}


def _first_rule_with_status(
    rule_results: list[RuleResult],
    validation_status: MatrixResponseStatus,
) -> RuleResult | None:
    expected = (
        RuleStatus.FAIL
        if validation_status is MatrixResponseStatus.FAIL
        else RuleStatus.NEEDS_REVIEW
    )
    for result in rule_results:
        if result.status is expected:
            return result
    return None


def _rule_evidence_refs(
    *, item: ResponseMatrixItem, rule_code: RuleCode
) -> list[EvidenceReference]:
    if rule_code in {
        RuleCode.DELETED_SOURCE_INVALID,
        RuleCode.EVIDENCE_REQUIRED,
        RuleCode.UNSUPPORTED_CLAIM_REQUIRES_REVIEW,
    }:
        return list(item.evidence)
    return []


def _dedupe_suggestions(suggestions: list[ReviewSuggestionRecord]) -> list[ReviewSuggestionRecord]:
    seen: set[tuple[str, ReviewSuggestionReasonCode]] = set()
    deduped: list[ReviewSuggestionRecord] = []
    for suggestion in suggestions:
        key = (suggestion.matrix_item_id, suggestion.reason_code)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(suggestion)
    return deduped


def _technical_parameter_is_incomplete(parameter: TechnicalParameterItemRecord) -> bool:
    return (
        parameter.expected_value is None
        or parameter.operator is None
        or parameter.unit is None
        or parameter.needs_review
    )


def _has_unavailable_evidence(
    *,
    item: ResponseMatrixItem,
    active_document_ids: frozenset[str],
    deleted_document_ids: frozenset[str],
) -> bool:
    for evidence in item.evidence:
        if evidence.document_id in deleted_document_ids:
            return True
        if evidence.document_id not in active_document_ids:
            return True
    return False


def _looks_like_unsupported_commitment(response_text: str) -> bool:
    normalized = response_text.strip()
    if not normalized:
        return False
    return any(
        marker in normalized
        for marker in (
            "完全满足",
            "全部满足",
            "满足全部",
            "承诺",
            "保证",
        )
    )


def _suggestion(
    *,
    project_id: str,
    review_agent_run_id: str,
    item: ResponseMatrixItem,
    index: int,
    reason_code: ReviewSuggestionReasonCode,
    action: ReviewSuggestionAction,
    message: str,
    evidence_refs: list[EvidenceReference],
    validation_rule_code: RuleCode | None,
    validation_rule_status: RuleStatus | None,
) -> ReviewSuggestionRecord:
    return ReviewSuggestionRecord(
        suggestion_id=_suggestion_id(
            review_agent_run_id=review_agent_run_id,
            matrix_item_id=item.matrix_item_id,
            reason_code=reason_code,
            index=index,
        ),
        review_agent_run_id=review_agent_run_id,
        project_id=project_id,
        matrix_item_id=item.matrix_item_id,
        reason_code=reason_code,
        suggested_action=action,
        message=message,
        evidence_refs=evidence_refs,
        validation_rule_code=validation_rule_code,
        validation_rule_status=validation_rule_status,
    )


def _build_request_fingerprint(*, project_id: str, execution_context: ExecutionContext) -> str:
    payload = {
        "operation_name": REVIEW_AGENT_OPERATION,
        "rule_version": REVIEW_AGENT_RULE_VERSION,
        "project_id": project_id,
        "execution_context": _execution_context_fingerprint_payload(execution_context),
    }
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()


def _execution_context_fingerprint_payload(context: ExecutionContext) -> dict[str, object]:
    payload = execution_context_to_json(context)
    payload.pop("request_id", None)
    return payload


def _normalize_idempotency_key(value: str) -> str:
    key = value.strip()
    if not key:
        raise ValueError("idempotency_key must not be empty")
    return key


def _run_id() -> str:
    return f"reviewagentrun_{uuid4().hex}"


def _suggestion_id(
    *,
    review_agent_run_id: str,
    matrix_item_id: str,
    reason_code: ReviewSuggestionReasonCode,
    index: int,
) -> str:
    raw = f"{review_agent_run_id}:{matrix_item_id}:{reason_code.value}:{index}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"reviewsuggestion_{digest}"


__all__ = [
    "REVIEW_AGENT_OPERATION",
    "REVIEW_AGENT_RULE_VERSION",
    "ReviewAgentError",
    "ReviewAgentService",
]
