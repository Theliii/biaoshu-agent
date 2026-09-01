"""Application service for project-scoped technical-parameter extraction."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from time import monotonic, sleep
from uuid import uuid4

from agents import (
    DocumentBlock,
    TableReference,
    TechnicalParameterAgent,
    TechnicalParameterAgentErrorCode,
    TechnicalParameterAgentInput,
    TechnicalParameterAgentResult,
)
from application.security_validation import (
    RuntimeSecurityConfig,
    SecurityValidationError,
    validate_task_security,
)
from domain import ExecutionContext
from domain.document import (
    ParsedDocumentBlock,
    TechnicalParameterRunRecord,
    TechnicalParameterRunStatus,
    TechnicalParameterRunView,
)
from domain.requirements import EvidenceReference
from domain.technical_parameters import TechnicalParameterItemRecord
from infrastructure.document_repository import (
    RUN_LEASE_SECONDS_DEFAULT,
    RUN_MAX_ATTEMPTS_DEFAULT,
    DocumentRepository,
    RunLeaseLostError,
)
from providers import ProviderError, ProviderRegistry, ProviderTimeoutError

TECHNICAL_PARAMETER_EXTRACTION_OPERATION = "extract_technical_parameters"
TECHNICAL_PARAMETER_MODEL_NAME_DEFAULT = "technical-parameter-extraction"
TECHNICAL_PARAMETER_PROMPT_VERSION_DEFAULT = "technical-parameters-v1"
TECHNICAL_PARAMETER_RECOVERY_EXHAUSTED_ERROR_CODE = "technical_parameter_recovery_exhausted"
TECHNICAL_PARAMETER_RECOVERY_EXHAUSTED_MESSAGE = (
    "technical parameter extraction did not finish after repeated recovery attempts"
)
TECHNICAL_PARAMETER_EVIDENCE_QUOTE_MAX_LENGTH = 400


class TechnicalParameterExtractionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class TechnicalParameterExtractionService:
    document_repository: DocumentRepository
    provider_registry: ProviderRegistry
    runtime_security_config: RuntimeSecurityConfig
    technical_parameter_agent: TechnicalParameterAgent | None = None
    model_name: str = TECHNICAL_PARAMETER_MODEL_NAME_DEFAULT
    prompt_version: str = TECHNICAL_PARAMETER_PROMPT_VERSION_DEFAULT
    lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT
    max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT

    def extract_technical_parameters(
        self,
        *,
        project_id: str,
        document_id: str,
        execution_context: ExecutionContext,
        source_blocks: Sequence[ParsedDocumentBlock],
        source_table_references: Sequence[TableReference] | None = None,
        section_ids: Sequence[str] | None = None,
        idempotency_key: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        max_output_tokens: int = 4096,
    ) -> dict[str, object]:
        validate_task_security(
            config=self.runtime_security_config,
            context=execution_context,
        ).raise_if_denied()
        resolved_section_ids = (
            tuple(section_ids)
            if section_ids is not None
            else tuple(block.block_id for block in source_blocks)
        )
        agent_input = TechnicalParameterAgentInput.model_validate(
            {
                "execution_context": execution_context,
                "project_id": project_id,
                "document_id": document_id,
                "section_ids": resolved_section_ids,
                "blocks": [
                    DocumentBlock(
                        document_id=block.document_id,
                        page_number=block.page_number,
                        block_id=block.block_id,
                        text=block.text,
                        block_type=block.block_type,
                    )
                    for block in source_blocks
                ],
                "table_references": tuple(source_table_references or ()),
                "model_name": self.model_name,
                "prompt_version": self.prompt_version,
                "timeout_seconds": timeout_seconds,
                "max_retries": max_retries,
                "max_output_tokens": max_output_tokens,
            }
        )
        request_fingerprint = _build_request_fingerprint(agent_input=agent_input)
        effective_idempotency_key = (
            _normalize_idempotency_key(idempotency_key)
            if idempotency_key is not None
            else request_fingerprint
        )
        run_record = self.document_repository.insert_technical_parameter_run_if_absent(
            TechnicalParameterRunRecord(
                run_id=_run_id(),
                project_id=project_id,
                document_id=document_id,
                operation_name=TECHNICAL_PARAMETER_EXTRACTION_OPERATION,
                idempotency_key=effective_idempotency_key,
                request_fingerprint=request_fingerprint,
                status=TechnicalParameterRunStatus.PENDING,
            )
        )
        if run_record.request_fingerprint != request_fingerprint:
            raise ValueError(
                "idempotency_key was already used for a different "
                "technical parameter extraction request"
            )
        if run_record.status is TechnicalParameterRunStatus.COMPLETED:
            if run_record.result_json is None:
                raise RuntimeError(
                    "completed technical parameter run is missing its result payload"
                )
            return run_record.result_json
        if run_record.status is TechnicalParameterRunStatus.FAILED:
            if run_record.result_json is not None:
                return run_record.result_json
            raise RuntimeError("failed technical parameter run is missing its result payload")
        lease_owner = _lease_owner()
        if self.document_repository.claim_technical_parameter_run(
            project_id=project_id,
            operation_name=TECHNICAL_PARAMETER_EXTRACTION_OPERATION,
            idempotency_key=effective_idempotency_key,
            request_fingerprint=request_fingerprint,
            lease_owner=lease_owner,
            lease_seconds=self.lease_seconds,
        ):
            return self._run_extraction(
                agent_input=agent_input,
                project_id=project_id,
                document_id=document_id,
                request_fingerprint=request_fingerprint,
                idempotency_key=effective_idempotency_key,
                lease_owner=lease_owner,
            )
        return self._wait_for_run(
            agent_input=agent_input,
            project_id=project_id,
            request_fingerprint=request_fingerprint,
            idempotency_key=effective_idempotency_key,
            deadline=monotonic() + max(timeout_seconds, 1.0),
        )

    def get_technical_parameter_run(
        self,
        *,
        project_id: str,
        run_id: str,
    ) -> TechnicalParameterRunView:
        view = self.document_repository.get_technical_parameter_run_by_run_id(
            project_id=project_id,
            run_id=run_id,
        )
        if view is None:
            raise ValueError("technical parameter run was not found")
        return view

    def list_technical_parameters(self, *, project_id: str) -> list[TechnicalParameterItemRecord]:
        return self.document_repository.list_technical_parameter_items(project_id=project_id)

    def _run_extraction(
        self,
        *,
        agent_input: TechnicalParameterAgentInput,
        project_id: str,
        document_id: str,
        request_fingerprint: str,
        idempotency_key: str,
        lease_owner: str,
    ) -> dict[str, object]:
        agent = self.technical_parameter_agent or TechnicalParameterAgent(
            provider_registry=self.provider_registry
        )
        try:
            result = agent.extract(agent_input)
            if result.metadata.error_code is not None and not result.parameters:
                code, message = _map_agent_failure(result.metadata.error_code)
                raise TechnicalParameterExtractionError(code, message)
            result = _result_with_backend_quotes(result=result, agent_input=agent_input)
        except Exception as exc:
            error_code, error_message = _map_failure(exc)
            failure_result = _failure_result_json(
                agent_input=agent_input,
                error_code=error_code,
                error_message=error_message,
            )
            try:
                self.document_repository.mark_technical_parameter_run_failed(
                    project_id=project_id,
                    operation_name=TECHNICAL_PARAMETER_EXTRACTION_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    error_code=error_code,
                    error_message=error_message,
                    result_json=failure_result,
                    lease_owner=lease_owner,
                )
            except RunLeaseLostError:
                pass
            raise
        current_run = self.document_repository.get_technical_parameter_run(
            project_id=project_id,
            operation_name=TECHNICAL_PARAMETER_EXTRACTION_OPERATION,
            idempotency_key=idempotency_key,
        )
        if current_run is None:
            raise RuntimeError("technical parameter run disappeared before persistence")
        items = _items_from_result(
            result=result,
            project_id=project_id,
            document_id=document_id,
            run_id=current_run.run_id,
        )
        self.document_repository.replace_technical_parameter_items(
            project_id=project_id,
            technical_parameter_run_id=current_run.run_id,
            document_id=document_id,
            items=items,
        )
        payload = _success_result_json(result=result, run_id=current_run.run_id)
        completed_run = self.document_repository.mark_technical_parameter_run_completed(
            project_id=project_id,
            operation_name=TECHNICAL_PARAMETER_EXTRACTION_OPERATION,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            result_json=payload,
            lease_owner=lease_owner,
        )
        if completed_run.result_json is None:
            raise RuntimeError("completed technical parameter run is missing its result payload")
        return completed_run.result_json

    def _wait_for_run(
        self,
        *,
        agent_input: TechnicalParameterAgentInput,
        project_id: str,
        request_fingerprint: str,
        idempotency_key: str,
        deadline: float,
    ) -> dict[str, object]:
        while True:
            current_run = self.document_repository.get_technical_parameter_run(
                project_id=project_id,
                operation_name=TECHNICAL_PARAMETER_EXTRACTION_OPERATION,
                idempotency_key=idempotency_key,
            )
            if current_run is None:
                raise RuntimeError("technical parameter run disappeared during idempotency wait")
            if current_run.request_fingerprint != request_fingerprint:
                raise ValueError(
                    "idempotency_key was already used for a different "
                    "technical parameter extraction request"
                )
            if current_run.status is TechnicalParameterRunStatus.COMPLETED:
                if current_run.result_json is None:
                    raise RuntimeError(
                        "completed technical parameter run is missing its result payload"
                    )
                return current_run.result_json
            if current_run.status is TechnicalParameterRunStatus.FAILED:
                if current_run.result_json is not None:
                    return current_run.result_json
                raise RuntimeError("failed technical parameter run is missing its result payload")
            if current_run.status is TechnicalParameterRunStatus.PENDING:
                pending_owner = _lease_owner()
                if self.document_repository.claim_technical_parameter_run(
                    project_id=project_id,
                    operation_name=TECHNICAL_PARAMETER_EXTRACTION_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    lease_owner=pending_owner,
                    lease_seconds=self.lease_seconds,
                ):
                    return self._run_extraction(
                        agent_input=agent_input,
                        project_id=project_id,
                        document_id=agent_input.document_id,
                        request_fingerprint=request_fingerprint,
                        idempotency_key=idempotency_key,
                        lease_owner=pending_owner,
                    )
            elif current_run.status is TechnicalParameterRunStatus.RUNNING:
                recovery_owner = _lease_owner()
                if self.document_repository.takeover_technical_parameter_run(
                    project_id=project_id,
                    operation_name=TECHNICAL_PARAMETER_EXTRACTION_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    lease_owner=recovery_owner,
                    lease_seconds=self.lease_seconds,
                    max_attempts=self.max_attempts,
                ):
                    return self._run_extraction(
                        agent_input=agent_input,
                        project_id=project_id,
                        document_id=agent_input.document_id,
                        request_fingerprint=request_fingerprint,
                        idempotency_key=idempotency_key,
                        lease_owner=recovery_owner,
                    )
                if self.document_repository.fail_technical_parameter_run_after_exhausted_recovery(
                    project_id=project_id,
                    operation_name=TECHNICAL_PARAMETER_EXTRACTION_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    error_code=TECHNICAL_PARAMETER_RECOVERY_EXHAUSTED_ERROR_CODE,
                    error_message=TECHNICAL_PARAMETER_RECOVERY_EXHAUSTED_MESSAGE,
                    result_json=_failure_result_json(
                        agent_input=agent_input,
                        error_code=TECHNICAL_PARAMETER_RECOVERY_EXHAUSTED_ERROR_CODE,
                        error_message=TECHNICAL_PARAMETER_RECOVERY_EXHAUSTED_MESSAGE,
                    ),
                    max_attempts=self.max_attempts,
                ):
                    continue
            if monotonic() >= deadline:
                raise TimeoutError("technical parameter extraction is still running")
            sleep(0.1)


def _normalize_idempotency_key(value: str) -> str:
    key = value.strip()
    if not key:
        raise ValueError("idempotency_key must not be empty")
    return key


def _run_id() -> str:
    return f"techparamrun_{uuid4().hex}"


def _lease_owner() -> str:
    return f"worker_{uuid4().hex}"


def _parameter_id(*, run_id: str, index: int, item: object) -> str:
    payload = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest_source = f"{run_id}:{index}:{payload}".encode()
    digest = hashlib.sha256(digest_source).hexdigest()[:24]
    return f"techparam_{digest}"


def _items_from_result(
    *,
    result: TechnicalParameterAgentResult,
    project_id: str,
    document_id: str,
    run_id: str,
) -> list[TechnicalParameterItemRecord]:
    items: list[TechnicalParameterItemRecord] = []
    for index, item in enumerate(result.parameters):
        item_json = item.model_dump(mode="json")
        items.append(
            TechnicalParameterItemRecord(
                parameter_id=_parameter_id(run_id=run_id, index=index, item=item_json),
                project_id=project_id,
                technical_parameter_run_id=run_id,
                document_id=document_id,
                name=item.name,
                expected_value=item.expected_value,
                operator=item.operator,
                unit=item.unit,
                category=item.category,
                normalized_text=item.normalized_text,
                evidence=[
                    EvidenceReference.model_validate(source_ref.model_dump(mode="json"))
                    for source_ref in item.source_refs
                ],
                confidence=item.confidence,
                needs_review=item.needs_review,
            )
        )
    return items


def _result_with_backend_quotes(
    *,
    result: TechnicalParameterAgentResult,
    agent_input: TechnicalParameterAgentInput,
) -> TechnicalParameterAgentResult:
    source_index = _source_index(agent_input)
    parameters = []
    for parameter in result.parameters:
        source_refs = []
        for source_ref in parameter.source_refs:
            key = (source_ref.document_id, source_ref.page_number, source_ref.block_id)
            quote = source_index.get(key, source_ref.quote).strip()
            source_refs.append(
                source_ref.model_copy(
                    update={"quote": quote[:TECHNICAL_PARAMETER_EVIDENCE_QUOTE_MAX_LENGTH]}
                )
            )
        parameters.append(parameter.model_copy(update={"source_refs": source_refs}))
    return result.model_copy(update={"parameters": parameters})


def _source_index(
    agent_input: TechnicalParameterAgentInput,
) -> dict[tuple[str, int, str], str]:
    source_index = {
        (block.document_id, block.page_number, block.block_id): block.text
        for block in agent_input.blocks
    }
    for table in agent_input.table_references:
        source_index[(table.document_id, table.page_number, table.block_id)] = table.quote
    return source_index


def _success_result_json(
    *,
    result: TechnicalParameterAgentResult,
    run_id: str,
) -> dict[str, object]:
    return {
        "technical_parameter_run_id": run_id,
        "parameters": [item.model_dump(mode="json") for item in result.parameters],
        "validation_errors": result.validation_errors,
        "status": TechnicalParameterRunStatus.COMPLETED.value,
        "run_metadata": result.metadata.model_dump(mode="json"),
    }


def _failure_result_json(
    *,
    agent_input: TechnicalParameterAgentInput,
    error_code: str,
    error_message: str,
) -> dict[str, object]:
    return {
        "technical_parameter_run_id": None,
        "parameters": [],
        "validation_errors": [],
        "status": TechnicalParameterRunStatus.FAILED.value,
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


def _map_failure(exc: BaseException) -> tuple[str, str]:
    if isinstance(exc, TechnicalParameterExtractionError):
        return exc.code, exc.message
    if isinstance(exc, (TimeoutError, ProviderTimeoutError)):
        return "provider_timeout", "Technical parameter extraction timed out."
    if isinstance(exc, ProviderError):
        return "provider_unavailable", "Technical parameter extraction provider is unavailable."
    if isinstance(exc, SecurityValidationError):
        return "policy_denied", "Technical parameter extraction was denied by policy."
    return "technical_parameter_extraction_failed", "Technical parameter extraction failed."


def _map_agent_failure(code: TechnicalParameterAgentErrorCode) -> tuple[str, str]:
    mappings = {
        TechnicalParameterAgentErrorCode.INVALID_JSON: (
            "invalid_json",
            "Technical parameter extraction response was invalid JSON.",
        ),
        TechnicalParameterAgentErrorCode.INVALID_SCHEMA: (
            "invalid_schema",
            "Technical parameter extraction response failed schema validation.",
        ),
        TechnicalParameterAgentErrorCode.TIMEOUT: (
            "provider_timeout",
            "Technical parameter extraction timed out.",
        ),
        TechnicalParameterAgentErrorCode.POLICY_DENIED: (
            "policy_denied",
            "Technical parameter extraction was denied by policy.",
        ),
        TechnicalParameterAgentErrorCode.PROVIDER_UNAVAILABLE: (
            "provider_unavailable",
            "Technical parameter extraction provider is unavailable.",
        ),
        TechnicalParameterAgentErrorCode.INVALID_REFERENCE: (
            "invalid_source_reference",
            "Technical parameter extraction response contained invalid source references.",
        ),
        TechnicalParameterAgentErrorCode.DUPLICATE_PARAMETER: (
            "duplicate_parameter",
            "Technical parameter extraction response contained duplicate parameters.",
        ),
    }
    return mappings[code]


def _build_request_fingerprint(*, agent_input: TechnicalParameterAgentInput) -> str:
    payload = {
        "project_id": agent_input.project_id,
        "document_id": agent_input.document_id,
        "section_ids": agent_input.section_ids,
        "blocks": [block.model_dump(mode="json") for block in agent_input.blocks],
        "table_references": [
            table_reference.model_dump(mode="json")
            for table_reference in agent_input.table_references
        ],
        "model_name": agent_input.model_name,
        "prompt_version": agent_input.prompt_version,
        "timeout_seconds": agent_input.timeout_seconds,
        "max_retries": agent_input.max_retries,
        "max_output_tokens": agent_input.max_output_tokens,
        "execution_context": {
            "project_id": agent_input.execution_context.project_id,
            "mode": agent_input.execution_context.mode.value,
            "data_level": agent_input.execution_context.data_level.value,
            "allowed_providers": [
                provider.value for provider in agent_input.execution_context.allowed_providers
            ],
            "network_egress_policy": agent_input.execution_context.network_egress_policy.value,
            "tracing_policy": agent_input.execution_context.tracing_policy.value,
            "export_approval_policy": agent_input.execution_context.export_approval_policy.value,
            "retention_days": agent_input.execution_context.retention_policy.days,
        },
    }
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()


__all__ = [
    "TECHNICAL_PARAMETER_MODEL_NAME_DEFAULT",
    "TECHNICAL_PARAMETER_PROMPT_VERSION_DEFAULT",
    "TechnicalParameterExtractionError",
    "TechnicalParameterExtractionService",
]
