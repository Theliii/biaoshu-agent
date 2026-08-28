"""Deterministic requirement attribute derivation and response-matrix rule checks.

Nothing here calls a model. Section 9 of AGENTS.md reserves number, range and
completeness checks for ordinary code, so every verdict below is produced by a pure
function over already-persisted records. Uncertainty is expressed as
``RuleStatus.NEEDS_REVIEW``; a rule never guesses ``PASS``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from .requirements import (
    MatrixResponseStatus,
    RequirementItemRecord,
    ResponseMatrixItem,
    RuleCode,
    RuleResult,
    RuleStatus,
)

# A response shorter than this cannot be judged by rules alone, so it is escalated
# instead of being accepted.
MIN_VERIFIABLE_RESPONSE_LENGTH = 8

# Markers that make a tender clause binding. A clause carrying any of them is treated as
# mandatory, which only ever adds checks: a false positive escalates, it never approves.
_MANDATORY_MARKERS: tuple[str, ...] = (
    "必须",
    "应当",
    "不得",
    "严禁",
    "禁止",
    "废标",
    "一票否决",
    "否决",
    "强制",
)

# Absolute or commercial commitments that a rule engine is not allowed to accept on its
# own. AGENTS.md forbids this system from making legal or commercial commitments, so
# these always end in a human decision.
_CLAIM_MARKERS: tuple[str, ...] = (
    "完全满足",
    "全部满足",
    "优于",
    "承诺",
    "保证",
    "100%",
    "无条件",
    "永久",
    "最优",
    "行业领先",
    "唯一",
)

_OPERATOR_ALIASES: Mapping[str, str] = {
    "≥": ">=",
    "≤": "<=",
    ">=": ">=",
    "<=": "<=",
    ">": ">",
    "<": "<",
    "=": "=",
    "不低于": ">=",
    "不小于": ">=",
    "不少于": ">=",
    "不高于": "<=",
    "不大于": "<=",
    "不超过": "<=",
}

_PARAMETER_PATTERN = re.compile(
    r"(?P<name>[^，,。；;：:]{1,24}?)\s*"
    r"(?P<operator>≥|≤|>=|<=|>|<|=|不低于|不小于|不少于|不高于|不大于|不超过)\s*"
    r"(?P<value>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>[%A-Za-z\u4e00-\u9fff]{0,8})"
)

# Separators and modal verbs that sit between a parameter label and its bound. They belong
# to the sentence, not to the parameter name.
_NAME_TRIM_CHARS = " \t|/、:：，,。;；-—()（）"
_NAME_TRIM_SUFFIXES: tuple[str, ...] = (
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

_MESSAGES: Mapping[tuple[RuleCode, RuleStatus], str] = {
    (RuleCode.MANDATORY_RESPONSE_REQUIRED, RuleStatus.NOT_APPLICABLE): (
        "requirement is not marked mandatory"
    ),
    (RuleCode.MANDATORY_RESPONSE_REQUIRED, RuleStatus.FAIL): (
        "mandatory requirement has no response"
    ),
    (RuleCode.MANDATORY_RESPONSE_REQUIRED, RuleStatus.NEEDS_REVIEW): (
        "mandatory response is too short to verify by rules"
    ),
    (RuleCode.MANDATORY_RESPONSE_REQUIRED, RuleStatus.PASS): (
        "mandatory requirement has a response"
    ),
    (RuleCode.EVIDENCE_REQUIRED, RuleStatus.NOT_APPLICABLE): (
        "no response text to support with evidence yet"
    ),
    (RuleCode.EVIDENCE_REQUIRED, RuleStatus.FAIL): "response has no evidence reference",
    (RuleCode.EVIDENCE_REQUIRED, RuleStatus.NEEDS_REVIEW): (
        "evidence does not reference the requirement source document"
    ),
    (RuleCode.EVIDENCE_REQUIRED, RuleStatus.PASS): (
        "response cites evidence from the requirement source document"
    ),
    (RuleCode.TECHNICAL_PARAMETER_COMPLETE, RuleStatus.NOT_APPLICABLE): (
        "requirement declares no technical parameter"
    ),
    (RuleCode.TECHNICAL_PARAMETER_COMPLETE, RuleStatus.FAIL): (
        "technical parameter requirement has no response"
    ),
    (RuleCode.TECHNICAL_PARAMETER_COMPLETE, RuleStatus.NEEDS_REVIEW): (
        "response does not restate the expected parameter value or unit"
    ),
    (RuleCode.TECHNICAL_PARAMETER_COMPLETE, RuleStatus.PASS): (
        "response restates the expected parameter value and unit"
    ),
    (RuleCode.DELETED_SOURCE_INVALID, RuleStatus.NOT_APPLICABLE): (
        "response references no evidence document"
    ),
    (RuleCode.DELETED_SOURCE_INVALID, RuleStatus.FAIL): (
        "a referenced source document was deleted"
    ),
    (RuleCode.DELETED_SOURCE_INVALID, RuleStatus.NEEDS_REVIEW): (
        "a referenced source document could not be confirmed"
    ),
    (RuleCode.DELETED_SOURCE_INVALID, RuleStatus.PASS): (
        "every referenced source document is still available"
    ),
    (RuleCode.UNSUPPORTED_CLAIM_REQUIRES_REVIEW, RuleStatus.NOT_APPLICABLE): (
        "no response text to assess for commitments"
    ),
    (RuleCode.UNSUPPORTED_CLAIM_REQUIRES_REVIEW, RuleStatus.FAIL): (
        "commitment claim has no supporting evidence"
    ),
    (RuleCode.UNSUPPORTED_CLAIM_REQUIRES_REVIEW, RuleStatus.NEEDS_REVIEW): (
        "commitment claim must be confirmed by a reviewer"
    ),
    (RuleCode.UNSUPPORTED_CLAIM_REQUIRES_REVIEW, RuleStatus.PASS): (
        "response states no absolute commitment"
    ),
}


@dataclass(frozen=True, slots=True)
class DerivedRequirementAttributes:
    """Attributes a rule engine can read off a requirement clause without a model."""

    mandatory: bool
    parameter_name: str | None
    expected_value: str | float | int | None
    operator: str | None
    unit: str | None


@dataclass(frozen=True, slots=True)
class RuleEvaluationContext:
    """Document lifecycle facts the rules need, resolved by the caller."""

    active_document_ids: frozenset[str]
    deleted_document_ids: frozenset[str]


def derive_requirement_attributes(text: str) -> DerivedRequirementAttributes:
    """Derive mandatory/parameter attributes from a requirement clause."""
    normalized = text.strip()
    mandatory = any(marker in normalized for marker in _MANDATORY_MARKERS)
    match = _PARAMETER_PATTERN.search(normalized)
    if match is None:
        return DerivedRequirementAttributes(
            mandatory=mandatory,
            parameter_name=None,
            expected_value=None,
            operator=None,
            unit=None,
        )
    raw_value = match.group("value")
    value: float | int = float(raw_value) if "." in raw_value else int(raw_value)
    unit = match.group("unit").strip() or None
    return DerivedRequirementAttributes(
        mandatory=mandatory,
        parameter_name=_clean_parameter_name(match.group("name")),
        expected_value=value,
        operator=_OPERATOR_ALIASES[match.group("operator")],
        unit=unit,
    )


def _clean_parameter_name(raw: str) -> str | None:
    name = raw.strip(_NAME_TRIM_CHARS)
    for suffix in _NAME_TRIM_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            name = name[: -len(suffix)]
            break
    name = name.strip(_NAME_TRIM_CHARS)
    return name or None


def evaluate_response_rules(
    *,
    requirement: RequirementItemRecord,
    item: ResponseMatrixItem,
    context: RuleEvaluationContext,
) -> tuple[RuleResult, ...]:
    """Run every rule against one response matrix item, in a stable order."""
    response_text = item.response_text.strip()
    return (
        _mandatory_response_required(requirement=requirement, response_text=response_text),
        _evidence_required(requirement=requirement, item=item, response_text=response_text),
        _technical_parameter_complete(requirement=requirement, response_text=response_text),
        _deleted_source_invalid(requirement=requirement, item=item, context=context),
        _unsupported_claim_requires_review(item=item, response_text=response_text),
    )


def aggregate_rule_status(results: Sequence[RuleResult]) -> MatrixResponseStatus:
    """Fold rule verdicts into the item level validation status.

    A single FAIL decides the item. Anything uncertain, including "every rule was
    inapplicable", becomes NEEDS_REVIEW so an item is never auto-PASSed without at
    least one rule actually confirming something.
    """
    statuses = {result.status for result in results}
    if RuleStatus.FAIL in statuses:
        return MatrixResponseStatus.FAIL
    if RuleStatus.NEEDS_REVIEW in statuses:
        return MatrixResponseStatus.NEEDS_REVIEW
    if RuleStatus.PASS not in statuses:
        return MatrixResponseStatus.NEEDS_REVIEW
    return MatrixResponseStatus.PASS


def _result(rule_code: RuleCode, status: RuleStatus) -> RuleResult:
    return RuleResult(rule_code=rule_code, status=status, message=_MESSAGES[(rule_code, status)])


def _mandatory_response_required(
    *, requirement: RequirementItemRecord, response_text: str
) -> RuleResult:
    code = RuleCode.MANDATORY_RESPONSE_REQUIRED
    if not requirement.mandatory:
        return _result(code, RuleStatus.NOT_APPLICABLE)
    if not response_text:
        return _result(code, RuleStatus.FAIL)
    if len(response_text) < MIN_VERIFIABLE_RESPONSE_LENGTH:
        return _result(code, RuleStatus.NEEDS_REVIEW)
    return _result(code, RuleStatus.PASS)


def _evidence_required(
    *,
    requirement: RequirementItemRecord,
    item: ResponseMatrixItem,
    response_text: str,
) -> RuleResult:
    code = RuleCode.EVIDENCE_REQUIRED
    if not response_text:
        return _result(code, RuleStatus.NOT_APPLICABLE)
    if not item.evidence:
        return _result(code, RuleStatus.FAIL)
    if not any(evidence.document_id == requirement.document_id for evidence in item.evidence):
        return _result(code, RuleStatus.NEEDS_REVIEW)
    return _result(code, RuleStatus.PASS)


def _technical_parameter_complete(
    *, requirement: RequirementItemRecord, response_text: str
) -> RuleResult:
    code = RuleCode.TECHNICAL_PARAMETER_COMPLETE
    if requirement.parameter_name is None and requirement.expected_value is None:
        return _result(code, RuleStatus.NOT_APPLICABLE)
    if not response_text:
        return _result(code, RuleStatus.FAIL)
    expected = _format_expected_value(requirement.expected_value)
    if expected is not None and expected not in response_text:
        return _result(code, RuleStatus.NEEDS_REVIEW)
    if requirement.unit is not None and requirement.unit not in response_text:
        return _result(code, RuleStatus.NEEDS_REVIEW)
    return _result(code, RuleStatus.PASS)


def _deleted_source_invalid(
    *,
    requirement: RequirementItemRecord,
    item: ResponseMatrixItem,
    context: RuleEvaluationContext,
) -> RuleResult:
    code = RuleCode.DELETED_SOURCE_INVALID
    referenced = _referenced_document_ids(requirement=requirement, item=item)
    if referenced & context.deleted_document_ids:
        return _result(code, RuleStatus.FAIL)
    if referenced - context.active_document_ids:
        return _result(code, RuleStatus.NEEDS_REVIEW)
    if not item.evidence:
        return _result(code, RuleStatus.NOT_APPLICABLE)
    return _result(code, RuleStatus.PASS)


def _unsupported_claim_requires_review(
    *, item: ResponseMatrixItem, response_text: str
) -> RuleResult:
    code = RuleCode.UNSUPPORTED_CLAIM_REQUIRES_REVIEW
    if not response_text:
        return _result(code, RuleStatus.NOT_APPLICABLE)
    if not any(marker in response_text for marker in _CLAIM_MARKERS):
        return _result(code, RuleStatus.PASS)
    if not item.evidence:
        return _result(code, RuleStatus.FAIL)
    return _result(code, RuleStatus.NEEDS_REVIEW)


def _referenced_document_ids(
    *, requirement: RequirementItemRecord, item: ResponseMatrixItem
) -> frozenset[str]:
    ids: set[str] = {requirement.document_id}
    ids.update(evidence.document_id for evidence in item.evidence)
    return frozenset(ids)


def _format_expected_value(value: str | float | int | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def rule_results_for_codes(
    results: Iterable[RuleResult],
) -> Mapping[RuleCode, RuleResult]:
    """Index rule results by code for callers that need a single verdict."""
    return {result.rule_code: result for result in results}
