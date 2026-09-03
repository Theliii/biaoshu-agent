"""Application service for requirement extraction from parsed document blocks."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from time import monotonic, sleep
from typing import TYPE_CHECKING
from uuid import uuid4

from agents import (
    DocumentBlock,
    RequirementAgentInput,
    RequirementParseError,
    RequirementParseErrorCode,
    TableReference,
)
from application.security_validation import RuntimeSecurityConfig, SecurityValidationError
from domain import ExecutionContext
from domain.document import ParsedDocumentBlock, RequirementRunRecord, RequirementRunStatus
from infrastructure.document_repository import (
    RUN_LEASE_SECONDS_DEFAULT,
    RUN_MAX_ATTEMPTS_DEFAULT,
    DocumentRepository,
    RunLeaseLostError,
)
from providers import ProviderError, ProviderRegistry, ProviderTimeoutError

from .response_matrix_service import ResponseMatrixService

if TYPE_CHECKING:
    from workflow.requirements_node import RequirementAgentLike


REQUIREMENT_EXTRACTION_OPERATION = "extract_requirements"
REQUIREMENT_RECOVERY_EXHAUSTED_ERROR_CODE = "requirement_recovery_exhausted"
REQUIREMENT_RECOVERY_EXHAUSTED_MESSAGE = (
    "requirement extraction did not finish after repeated recovery attempts"
)

# Fallbacks for a deployment that does not name its requirement provider explicitly. The
# assembled service overrides both from configuration, and the HTTP layer reads them off
# the service instead of accepting them from a request body: a client must not be able to
# select the model or prompt a project's documents are sent to.
REQUIREMENT_MODEL_NAME_DEFAULT = "requirement-extraction"
REQUIREMENT_PROMPT_VERSION_DEFAULT = "requirements-v1"


@dataclass(frozen=True, slots=True)
class RequirementExtractionService:
    document_repository: DocumentRepository
    provider_registry: ProviderRegistry
    runtime_security_config: RuntimeSecurityConfig
    dns_resolver: Callable[[str, int | None], Sequence[str]] | None = None
    requirement_agent: RequirementAgentLike | None = None
    response_matrix_service: ResponseMatrixService | None = None
    model_name: str = REQUIREMENT_MODEL_NAME_DEFAULT
    prompt_version: str = REQUIREMENT_PROMPT_VERSION_DEFAULT
    lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT
    max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT

    def extract_requirements(
        self,
        *,
        project_id: str,
        document_id: str,
        execution_context: ExecutionContext,
        source_blocks: Sequence[ParsedDocumentBlock],
        model_name: str | None = None,
        prompt_version: str | None = None,
        section_ids: Sequence[str] | None = None,
        source_table_references: Sequence[TableReference] | None = None,
        idempotency_key: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        max_output_tokens: int = 4096,
    ) -> dict[str, object]:
        resolved_section_ids = (
            tuple(section_ids)
            if section_ids is not None
            else tuple(block.block_id for block in source_blocks)
        )
        agent_source_blocks = [
            DocumentBlock(
                document_id=block.document_id,
                page_number=block.page_number,
                block_id=block.block_id,
                text=block.text,
                block_type=block.block_type,
            )
            for block in source_blocks
        ]
        agent_source_table_references = tuple(source_table_references or ())
        agent_input = RequirementAgentInput.model_validate(
            {
                "execution_context": execution_context,
                "project_id": project_id,
                "document_id": document_id,
                "section_ids": resolved_section_ids,
                "blocks": tuple(agent_source_blocks),
                "table_references": agent_source_table_references,
                "model_name": model_name or self.model_name,
                "prompt_version": prompt_version or self.prompt_version,
                "timeout_seconds": timeout_seconds,
                "max_retries": max_retries,
                "max_output_tokens": max_output_tokens,
            }
        )
        request_fingerprint = _build_request_fingerprint(
            execution_context=execution_context,
            project_id=project_id,
            document_id=document_id,
            section_ids=agent_input.section_ids,
            blocks=agent_input.blocks,
            table_references=agent_input.table_references,
            model_name=agent_input.model_name,
            prompt_version=agent_input.prompt_version,
            timeout_seconds=agent_input.timeout_seconds,
            max_retries=agent_input.max_retries,
            max_output_tokens=agent_input.max_output_tokens,
        )
        effective_idempotency_key = (
            _normalize_idempotency_key(idempotency_key)
            if idempotency_key is not None
            else request_fingerprint
        )
        run_record = self.document_repository.insert_requirement_run_if_absent(
            RequirementRunRecord(
                run_id=_run_id(),
                project_id=project_id,
                document_id=document_id,
                operation_name=REQUIREMENT_EXTRACTION_OPERATION,
                idempotency_key=effective_idempotency_key,
                request_fingerprint=request_fingerprint,
                status=RequirementRunStatus.PENDING,
            )
        )
        if run_record.request_fingerprint != request_fingerprint:
            raise ValueError(
                "idempotency_key was already used for a different requirement extraction request"
            )
        if run_record.status is RequirementRunStatus.COMPLETED:
            if run_record.result_json is None:
                raise RuntimeError("completed requirement run is missing its result payload")
            return run_record.result_json
        if run_record.status is RequirementRunStatus.FAILED:
            if run_record.result_json is not None:
                return run_record.result_json
            raise RuntimeError("failed requirement run is missing its result payload")
        lease_owner = _lease_owner()
        if self.document_repository.claim_requirement_run(
            project_id=project_id,
            operation_name=REQUIREMENT_EXTRACTION_OPERATION,
            idempotency_key=effective_idempotency_key,
            request_fingerprint=request_fingerprint,
            lease_owner=lease_owner,
            lease_seconds=self.lease_seconds,
        ):
            return self._run_requirement_extraction(
                agent_input=agent_input,
                project_id=project_id,
                document_id=document_id,
                request_fingerprint=request_fingerprint,
                idempotency_key=effective_idempotency_key,
                lease_owner=lease_owner,
            )
        return self._wait_for_requirement_run(
            agent_input=agent_input,
            project_id=project_id,
            request_fingerprint=request_fingerprint,
            idempotency_key=effective_idempotency_key,
            deadline=monotonic() + max(timeout_seconds, 1.0),
        )

    def _run_requirement_extraction(
        self,
        *,
        agent_input: RequirementAgentInput,
        project_id: str,
        document_id: str,
        request_fingerprint: str,
        idempotency_key: str,
        lease_owner: str,
    ) -> dict[str, object]:
        from workflow import extract_requirement_node

        try:
            result = extract_requirement_node(
                {
                    "execution_context": agent_input.execution_context,
                    "project_id": project_id,
                    "document_id": document_id,
                    "section_ids": agent_input.section_ids,
                    "model_name": agent_input.model_name,
                    "prompt_version": agent_input.prompt_version,
                    "timeout_seconds": agent_input.timeout_seconds,
                    "max_retries": agent_input.max_retries,
                    "max_output_tokens": agent_input.max_output_tokens,
                },
                provider_registry=self.provider_registry,
                runtime_security_config=self.runtime_security_config,
                source_blocks=list(agent_input.blocks),
                source_table_references=list(agent_input.table_references),
                dns_resolver=self.dns_resolver,
                requirement_agent=self.requirement_agent,
            )
        except Exception as exc:
            error_code, error_message = _map_requirement_failure(exc)
            failure_result = _failure_result_json(
                agent_input=agent_input,
                error_code=error_code,
                error_message=error_message,
            )
            try:
                self.document_repository.mark_requirement_run_failed(
                    project_id=project_id,
                    operation_name=REQUIREMENT_EXTRACTION_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    error_code=error_code,
                    error_message=error_message,
                    result_json=failure_result,
                    lease_owner=lease_owner,
                )
            except RunLeaseLostError:
                # The lease was taken over while this attempt was running, so the run
                # already belongs to another worker. Surface the original failure.
                pass
            raise

        if self.response_matrix_service is not None:
            current_run = self.document_repository.get_requirement_run(
                project_id=project_id,
                operation_name=REQUIREMENT_EXTRACTION_OPERATION,
                idempotency_key=idempotency_key,
            )
            if current_run is None:
                raise RuntimeError("requirement run disappeared before persistence")
            self.response_matrix_service.persist_extraction_result(
                project_id=project_id,
                run_id=current_run.run_id,
                document_id=document_id,
                result=dict(result),
            )
        completed_run = self.document_repository.mark_requirement_run_completed(
            project_id=project_id,
            operation_name=REQUIREMENT_EXTRACTION_OPERATION,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            result_json=dict(result),
            lease_owner=lease_owner,
        )
        if completed_run.result_json is None:
            raise RuntimeError("completed requirement run is missing its result payload")
        return completed_run.result_json

    def _wait_for_requirement_run(
        self,
        *,
        agent_input: RequirementAgentInput,
        project_id: str,
        request_fingerprint: str,
        idempotency_key: str,
        deadline: float,
    ) -> dict[str, object]:
        while True:
            current_run = self.document_repository.get_requirement_run(
                project_id=project_id,
                operation_name=REQUIREMENT_EXTRACTION_OPERATION,
                idempotency_key=idempotency_key,
            )
            if current_run is None:
                raise RuntimeError("requirement run disappeared during idempotency wait")
            if current_run.request_fingerprint != request_fingerprint:
                raise ValueError(
                    "idempotency_key was already used for a different "
                    "requirement extraction request"
                )
            if current_run.status is RequirementRunStatus.COMPLETED:
                if current_run.result_json is None:
                    raise RuntimeError("completed requirement run is missing its result payload")
                return current_run.result_json
            if current_run.status is RequirementRunStatus.FAILED:
                if current_run.result_json is not None:
                    return current_run.result_json
                raise RuntimeError("failed requirement run is missing its result payload")
            if current_run.status is RequirementRunStatus.PENDING:
                pending_owner = _lease_owner()
                if self.document_repository.claim_requirement_run(
                    project_id=project_id,
                    operation_name=REQUIREMENT_EXTRACTION_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    lease_owner=pending_owner,
                    lease_seconds=self.lease_seconds,
                ):
                    return self._run_requirement_extraction(
                        agent_input=agent_input,
                        project_id=project_id,
                        document_id=agent_input.document_id,
                        request_fingerprint=request_fingerprint,
                        idempotency_key=idempotency_key,
                        lease_owner=pending_owner,
                    )
            elif current_run.status is RequirementRunStatus.RUNNING:
                recovery_owner = _lease_owner()
                if self.document_repository.takeover_requirement_run(
                    project_id=project_id,
                    operation_name=REQUIREMENT_EXTRACTION_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    lease_owner=recovery_owner,
                    lease_seconds=self.lease_seconds,
                    max_attempts=self.max_attempts,
                ):
                    return self._run_requirement_extraction(
                        agent_input=agent_input,
                        project_id=project_id,
                        document_id=agent_input.document_id,
                        request_fingerprint=request_fingerprint,
                        idempotency_key=idempotency_key,
                        lease_owner=recovery_owner,
                    )
                if self.document_repository.fail_requirement_run_after_exhausted_recovery(
                    project_id=project_id,
                    operation_name=REQUIREMENT_EXTRACTION_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    error_code=REQUIREMENT_RECOVERY_EXHAUSTED_ERROR_CODE,
                    error_message=REQUIREMENT_RECOVERY_EXHAUSTED_MESSAGE,
                    result_json=_failure_result_json(
                        agent_input=agent_input,
                        error_code=REQUIREMENT_RECOVERY_EXHAUSTED_ERROR_CODE,
                        error_message=REQUIREMENT_RECOVERY_EXHAUSTED_MESSAGE,
                    ),
                    max_attempts=self.max_attempts,
                ):
                    continue
            if monotonic() >= deadline:
                raise TimeoutError("requirement extraction is still running")
            sleep(0.1)


def _normalize_idempotency_key(value: str) -> str:
    key = value.strip()
    if not key:
        raise ValueError("idempotency_key must not be empty")
    return key


def _run_id() -> str:
    return f"reqrun_{uuid4().hex}"


def _lease_owner() -> str:
    return f"worker_{uuid4().hex}"


def _failure_result_json(
    *,
    agent_input: RequirementAgentInput,
    error_code: str,
    error_message: str,
) -> dict[str, object]:
    return {
        "requirements": [],
        "validation_issues": [],
        "status": RequirementRunStatus.FAILED.value,
        "error_code": error_code,
        "error_message": error_message,
        "run_metadata": {
            "model_name": agent_input.model_name,
            "prompt_version": agent_input.prompt_version,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "latency_ms": 0,
        },
    }


def _map_requirement_failure(exc: BaseException) -> tuple[str, str]:
    if isinstance(exc, (TimeoutError, ProviderTimeoutError)):
        return "provider_timeout", "Requirement extraction timed out."
    if isinstance(exc, ProviderError):
        return "provider_unavailable", "Requirement extraction provider is unavailable."
    if isinstance(exc, SecurityValidationError):
        return "policy_denied", "Requirement extraction was denied by policy."
    if isinstance(exc, RequirementParseError):
        return _map_requirement_parse_failure(exc.code)
    return "requirement_extraction_failed", "Requirement extraction failed."


def _map_requirement_parse_failure(code: RequirementParseErrorCode) -> tuple[str, str]:
    mappings: dict[RequirementParseErrorCode, tuple[str, str]] = {
        RequirementParseErrorCode.INVALID_JSON: (
            "invalid_json",
            "Requirement extraction response was invalid JSON.",
        ),
        RequirementParseErrorCode.INVALID_SCHEMA: (
            "invalid_schema",
            "Requirement extraction response failed schema validation.",
        ),
        RequirementParseErrorCode.INVALID_SOURCE_REF: (
            "invalid_source_reference",
            "Requirement extraction response contained invalid source references.",
        ),
        RequirementParseErrorCode.EMPTY_REQUIREMENT: (
            "empty_requirement",
            "Requirement extraction response contained an empty requirement.",
        ),
        RequirementParseErrorCode.DUPLICATE_REQUIREMENT: (
            "duplicate_requirement",
            "Requirement extraction response contained duplicate requirements.",
        ),
        RequirementParseErrorCode.NO_VALID_REQUIREMENTS: (
            "no_valid_requirements",
            "Requirement extraction response produced no valid requirements.",
        ),
    }
    return mappings.get(code, ("requirement_validation_failed", "Requirement extraction failed."))


def _build_request_fingerprint(
    *,
    execution_context: ExecutionContext,
    project_id: str,
    document_id: str,
    section_ids: Sequence[str],
    blocks: Sequence[DocumentBlock],
    table_references: Sequence[TableReference],
    model_name: str,
    prompt_version: str,
    timeout_seconds: float,
    max_retries: int,
    max_output_tokens: int,
) -> str:
    payload = {
        "project_id": project_id,
        "document_id": document_id,
        "section_ids": list(section_ids),
        "blocks": [block.model_dump(mode="json") for block in blocks],
        "table_references": [
            table_reference.model_dump(mode="json") for table_reference in table_references
        ],
        "model_name": model_name,
        "prompt_version": prompt_version,
        "timeout_seconds": timeout_seconds,
        "max_retries": max_retries,
        "max_output_tokens": max_output_tokens,
        "execution_context": {
            "project_id": execution_context.project_id,
            "mode": execution_context.mode.value,
            "data_level": execution_context.data_level.value,
            "allowed_providers": [
                provider.value for provider in execution_context.allowed_providers
            ],
            "network_egress_policy": execution_context.network_egress_policy.value,
            "tracing_policy": execution_context.tracing_policy.value,
            "export_approval_policy": execution_context.export_approval_policy.value,
            "retention_days": execution_context.retention_policy.days,
        },
    }
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()


__all__ = [
    "REQUIREMENT_MODEL_NAME_DEFAULT",
    "REQUIREMENT_PROMPT_VERSION_DEFAULT",
    "RequirementExtractionService",
]
