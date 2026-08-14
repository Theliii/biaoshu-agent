"""LangGraph-compatible requirement extraction node."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from enum import StrEnum
from typing import Protocol, TypedDict

from pydantic import BaseModel, ConfigDict, ValidationError

from agents import (
    DocumentBlock,
    RequirementAgent,
    RequirementAgentInput,
    RequirementAgentResult,
    RequirementItem,
    RequirementParseError,
    RequirementParseErrorCode,
    RequirementValidationIssue,
    TableReference,
)
from application import RuntimeSecurityConfig, validate_task_security
from providers import ProviderError, ProviderRegistry, ProviderTimeoutError


class RequirementNodeStatus(StrEnum):
    completed = "completed"
    invalid_state = "invalid_state"
    policy_denied = "policy_denied"
    retry_exhausted = "retry_exhausted"
    invalid_json = "invalid_json"
    invalid_schema = "invalid_schema"
    no_valid_requirements = "no_valid_requirements"


class RequirementNodeErrorCode(StrEnum):
    INVALID_STATE = "INVALID_STATE"
    POLICY_DENIED = "POLICY_DENIED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    TIMEOUT = "TIMEOUT"
    INVALID_JSON = "INVALID_JSON"
    INVALID_SCHEMA = "INVALID_SCHEMA"
    NO_VALID_REQUIREMENTS = "NO_VALID_REQUIREMENTS"


class RequirementRunMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    model_name: str
    prompt_version: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int = 0


class RequirementNodeSourceRef(TypedDict):
    document_id: str
    page_number: int
    block_id: str
    quote: str


class RequirementNodeRequirement(TypedDict):
    requirement_id: str
    requirement_text: str
    requirement_type: str
    source_refs: list[RequirementNodeSourceRef]
    confidence: float
    needs_review: bool
    validation_errors: list[str]


class RequirementNodeValidationIssue(TypedDict):
    code: str
    message: str
    item_index: int | None
    source_ref: RequirementNodeSourceRef | None
    retryable: bool


class RequirementNodeRunMetadata(TypedDict):
    model_name: str
    prompt_version: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    latency_ms: int


class RequirementNodeDelta(TypedDict):
    requirements: list[RequirementNodeRequirement]
    validation_issues: list[RequirementNodeValidationIssue]
    status: str
    error_code: str | None
    run_metadata: RequirementNodeRunMetadata


class RequirementAgentLike(Protocol):
    def extract(self, agent_input: RequirementAgentInput) -> RequirementAgentResult: ...


def extract_requirement_node(
    state: dict[str, object],
    *,
    provider_registry: ProviderRegistry,
    runtime_security_config: RuntimeSecurityConfig,
    source_blocks: list[DocumentBlock],
    source_table_references: list[TableReference] | None = None,
    dns_resolver: Callable[[str, int | None], Sequence[str]] | None = None,
    requirement_agent: RequirementAgentLike | None = None,
) -> RequirementNodeDelta:
    """Run requirement extraction and return a minimal state delta."""

    source_table_references = source_table_references or []
    agent_input, invalid_state_delta = _build_agent_input(
        state=state,
        source_blocks=source_blocks,
        source_table_references=source_table_references,
    )
    if invalid_state_delta is not None:
        return invalid_state_delta
    assert agent_input is not None

    security_result = validate_task_security(
        config=runtime_security_config,
        context=agent_input.execution_context,
        dns_resolver=dns_resolver,
    )
    if not security_result.allowed:
        return _error_delta(
            status=RequirementNodeStatus.policy_denied,
            error_code=RequirementNodeErrorCode.POLICY_DENIED,
            agent_input=agent_input,
            validation_issues=tuple(
                _validation_issue(
                    code=violation.code.value,
                    message=violation.message,
                )
                for violation in security_result.violations
            ),
        )

    active_agent = requirement_agent or RequirementAgent(provider_registry=provider_registry)
    try:
        result = active_agent.extract(agent_input)
    except ProviderTimeoutError:
        return _error_delta(
            status=RequirementNodeStatus.retry_exhausted,
            error_code=RequirementNodeErrorCode.TIMEOUT,
            agent_input=agent_input,
            validation_issues=(
                _validation_issue(
                    code=RequirementNodeErrorCode.TIMEOUT.value,
                    message="requirement extraction provider timed out.",
                ),
            ),
        )
    except ProviderError:
        return _error_delta(
            status=RequirementNodeStatus.retry_exhausted,
            error_code=RequirementNodeErrorCode.PROVIDER_UNAVAILABLE,
            agent_input=agent_input,
            validation_issues=(
                _validation_issue(
                    code=RequirementNodeErrorCode.PROVIDER_UNAVAILABLE.value,
                    message="requirement extraction provider is unavailable.",
                ),
            ),
        )
    except RequirementParseError as exc:
        validation_issues = exc.validation_issues or (
            _validation_issue(
                code=exc.code.value,
                message="requirement response parsing failed.",
            ),
        )
        return _error_delta(
            status=_status_for_parse_error(exc.code),
            error_code=RequirementNodeErrorCode[exc.code.name]
            if exc.code.name in RequirementNodeErrorCode.__members__
            else exc.code.value,
            agent_input=agent_input,
            validation_issues=validation_issues,
        )

    return _success_delta(result)


def _build_agent_input(
    *,
    state: dict[str, object],
    source_blocks: list[DocumentBlock],
    source_table_references: list[TableReference],
) -> tuple[RequirementAgentInput | None, RequirementNodeDelta | None]:
    try:
        agent_input = RequirementAgentInput.model_validate(
            {
                "execution_context": state.get("execution_context"),
                "project_id": state.get("project_id"),
                "document_id": state.get("document_id"),
                "section_ids": state.get("section_ids"),
                "blocks": tuple(source_blocks),
                "table_references": tuple(source_table_references),
                "model_name": state.get("model_name"),
                "prompt_version": state.get("prompt_version"),
                "timeout_seconds": state.get("timeout_seconds", 30.0),
                "max_retries": state.get("max_retries", 2),
                "max_output_tokens": state.get("max_output_tokens", 4096),
            }
        )
    except ValidationError:
        return None, _error_delta(
            status=RequirementNodeStatus.invalid_state,
            error_code=RequirementNodeErrorCode.INVALID_STATE,
            agent_input=None,
            state=state,
            validation_issues=(
                _validation_issue(
                    code=RequirementNodeErrorCode.INVALID_STATE.value,
                    message="requirement node state validation failed.",
                ),
            ),
        )
    return agent_input, None


def _success_delta(result: RequirementAgentResult) -> RequirementNodeDelta:
    return RequirementNodeDelta(
        requirements=[_requirement_item(item) for item in result.requirements],
        validation_issues=[_validation_issue_payload(issue) for issue in result.validation_issues],
        status=RequirementNodeStatus.completed.value,
        error_code=None,
        run_metadata=_run_metadata(
            model_name=result.model_name,
            prompt_version=result.prompt_version,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            total_tokens=result.total_tokens,
            latency_ms=result.latency_ms,
        ),
    )


def _error_delta(
    *,
    status: RequirementNodeStatus,
    error_code: RequirementNodeErrorCode | str,
    agent_input: RequirementAgentInput | None,
    validation_issues: tuple[RequirementValidationIssue, ...],
    state: dict[str, object] | None = None,
) -> RequirementNodeDelta:
    model_name = ""
    prompt_version = ""
    if agent_input is not None:
        model_name = agent_input.model_name
        prompt_version = agent_input.prompt_version
    elif state is not None:
        model_name = str(state.get("model_name") or "")
        prompt_version = str(state.get("prompt_version") or "")

    return RequirementNodeDelta(
        requirements=[],
        validation_issues=[_validation_issue_payload(issue) for issue in validation_issues],
        status=status.value,
        error_code=(
            error_code.value
            if isinstance(error_code, RequirementNodeErrorCode)
            else error_code
        ),
        run_metadata=_run_metadata(
            model_name=model_name,
            prompt_version=prompt_version,
        ),
    )


def _validation_issue(*, code: str, message: str) -> RequirementValidationIssue:
    return RequirementValidationIssue(
        code=code,
        message=message,
        item_index=None,
        source_ref=None,
        retryable=False,
    )


def _validation_issue_payload(
    issue: RequirementValidationIssue,
) -> RequirementNodeValidationIssue:
    source_ref = issue.source_ref
    return {
        "code": issue.code,
        "message": issue.message,
        "item_index": issue.item_index,
        "source_ref": _source_ref_payload(source_ref) if source_ref is not None else None,
        "retryable": issue.retryable,
    }


def _requirement_item(item: RequirementItem) -> RequirementNodeRequirement:
    return {
        "requirement_id": item.requirement_id,
        "requirement_text": item.requirement_text,
        "requirement_type": item.requirement_type.value,
        "source_refs": [_source_ref_payload(source_ref) for source_ref in item.source_refs],
        "confidence": item.confidence,
        "needs_review": item.needs_review,
        "validation_errors": list(item.validation_errors),
    }


def _source_ref_payload(source_ref: object) -> RequirementNodeSourceRef:
    if hasattr(source_ref, "model_dump"):
        dumped = source_ref.model_dump(mode="json")
        return {
            "document_id": str(dumped["document_id"]),
            "page_number": int(dumped["page_number"]),
            "block_id": str(dumped["block_id"]),
            "quote": str(dumped["quote"]),
        }
    raise TypeError("source_ref must support model_dump()")


def _run_metadata(
    *,
    model_name: str,
    prompt_version: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    latency_ms: int = 0,
) -> RequirementNodeRunMetadata:
    return {
        "model_name": model_name,
        "prompt_version": prompt_version,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "latency_ms": latency_ms,
    }


def _status_for_parse_error(code: RequirementParseErrorCode) -> RequirementNodeStatus:
    status_name = code.value.lower()
    if status_name in RequirementNodeStatus.__members__:
        return RequirementNodeStatus[status_name]
    return RequirementNodeStatus.no_valid_requirements


__all__ = ["extract_requirement_node"]
