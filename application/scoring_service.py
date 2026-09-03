"""Application service for scoring extraction from completed requirement runs."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from time import monotonic, sleep
from typing import NoReturn
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agents import (
    REQUIREMENT_MAX_RETRIES,
    REQUIREMENT_MAX_TIMEOUT_SECONDS,
    DocumentBlock,
    RequirementItem,
    ScoreItem,
    ScoringAgent,
    ScoringAgentErrorCode,
    ScoringAgentInput,
    ScoringRunMetadata,
    TableReference,
)
from agents import ScoringRunStatus as AgentScoringRunStatus
from agents import (
    ScoringRunStatus as WorkflowScoringRunStatus,
)
from application.security_validation import RuntimeSecurityConfig, SecurityValidationError
from domain import (
    SCORING_RUBRIC_VERSION,
    ExecutionContext,
    ScoringResult,
    ScoringResultItem,
    ScoringResultItemStatus,
    ScoringResultSourceRef,
    ScoringResultStatus,
    ScoringResultSummary,
)
from domain.document import (
    RequirementRunStatus,
    ScoringResultView,
    ScoringRunRecord,
    ScoringRunStatus,
    ScoringRunView,
)
from infrastructure.document_repository import (
    RUN_LEASE_SECONDS_DEFAULT,
    RUN_MAX_ATTEMPTS_DEFAULT,
    DocumentRepository,
    RunLeaseLostError,
)
from providers import ProviderError, ProviderRegistry, ProviderTimeoutError

SCORING_EXTRACTION_OPERATION = "extract_scoring"
SCORING_INVALID_RESULT_ERROR_CODE = "scoring_invalid_result"
SCORING_INVALID_RESULT_MESSAGE = "Scoring extraction returned an invalid result."
SCORING_RECOVERY_EXHAUSTED_ERROR_CODE = "scoring_recovery_exhausted"
SCORING_RECOVERY_EXHAUSTED_MESSAGE = (
    "scoring extraction did not finish after repeated recovery attempts"
)
SCORING_MODEL_NAME_DEFAULT = "scoring-extraction"
SCORING_PROMPT_VERSION_DEFAULT = "scoring-v1"


class ScoringExtractionError(RuntimeError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


class _PersistedRequirements(BaseModel):
    """Requirement items as persisted by ``RequirementExtractionService``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    requirements: tuple[RequirementItem, ...]


class _WorkflowScoringResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scoring_items: list[ScoreItem]
    scoring_status: WorkflowScoringRunStatus
    scoring_error_code: ScoringAgentErrorCode | None = None
    scoring_validation_errors: list[str] = Field(default_factory=list)
    scoring_run_metadata: ScoringRunMetadata


@dataclass(frozen=True, slots=True)
class ScoringExtractionService:
    document_repository: DocumentRepository
    provider_registry: ProviderRegistry
    runtime_security_config: RuntimeSecurityConfig
    dns_resolver: Callable[[str, int | None], Sequence[str]] | None = None
    scoring_agent: ScoringAgent | None = None
    model_name: str = SCORING_MODEL_NAME_DEFAULT
    prompt_version: str = SCORING_PROMPT_VERSION_DEFAULT
    lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT
    max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT

    def extract_scoring(
        self,
        *,
        project_id: str,
        requirement_run_id: str,
        execution_context: ExecutionContext,
        model_name: str | None = None,
        prompt_version: str | None = None,
        idempotency_key: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
    ) -> dict[str, object]:
        requirement_run = self.document_repository.get_requirement_run_by_run_id(
            project_id=project_id,
            run_id=requirement_run_id,
        )
        if requirement_run is None:
            raise ValueError("requirement run was not found")
        if requirement_run.status is not RequirementRunStatus.COMPLETED:
            raise ValueError("requirement run must be completed before scoring extraction")
        if requirement_run.result_json is None:
            raise RuntimeError("completed requirement run is missing its result payload")
        if requirement_run.project_id != project_id:
            raise ValueError("requirement run does not belong to project_id")

        try:
            source_blocks, source_table_references = self._source_inputs_from_requirement_result(
                project_id=project_id,
                document_id=requirement_run.document_id,
                result_json=requirement_run.result_json,
            )
        except ValidationError as exc:
            raise ValueError("requirement run result is invalid") from exc
        section_ids = _unique_section_ids(
            [block.block_id for block in source_blocks]
            + [table_reference.block_id for table_reference in source_table_references]
        )
        effective_model_name = model_name or self.model_name
        effective_prompt_version = prompt_version or self.prompt_version
        agent_input = ScoringAgentInput.model_validate(
            {
                "execution_context": execution_context,
                "project_id": project_id,
                "document_id": requirement_run.document_id,
                "section_ids": section_ids,
                "blocks": source_blocks,
                "table_references": source_table_references,
                "model_name": effective_model_name,
                "prompt_version": effective_prompt_version,
                "timeout_seconds": timeout_seconds,
                "max_retries": max_retries,
            }
        )
        _validate_scoring_parameters(
            timeout_seconds=agent_input.timeout_seconds,
            max_retries=agent_input.max_retries,
        )
        request_fingerprint, legacy_request_fingerprint = _build_request_fingerprints(
            execution_context=execution_context,
            project_id=project_id,
            requirement_run_id=requirement_run_id,
            document_id=requirement_run.document_id,
            requirement_result_json=requirement_run.result_json,
            blocks=agent_input.blocks,
            table_references=agent_input.table_references,
            model_name=agent_input.model_name,
            prompt_version=agent_input.prompt_version,
            timeout_seconds=agent_input.timeout_seconds,
            max_retries=agent_input.max_retries,
        )
        if idempotency_key is not None:
            effective_idempotency_key = _normalize_idempotency_key(idempotency_key)
        else:
            effective_idempotency_key = self._effective_default_idempotency_key(
                project_id=project_id,
                request_fingerprint=request_fingerprint,
                legacy_request_fingerprint=legacy_request_fingerprint,
            )
        run_record = self.document_repository.insert_scoring_run_if_absent(
            ScoringRunRecord(
                run_id=_run_id(),
                project_id=project_id,
                document_id=requirement_run.document_id,
                requirement_run_id=requirement_run_id,
                operation_name=SCORING_EXTRACTION_OPERATION,
                idempotency_key=effective_idempotency_key,
                request_fingerprint=request_fingerprint,
                status=ScoringRunStatus.PENDING,
            )
        )
        if run_record.request_fingerprint != request_fingerprint:
            if run_record.request_fingerprint != legacy_request_fingerprint:
                raise ValueError(
                    "idempotency_key was already used for a different scoring extraction request"
                )
            # 升级前落库的 run 使用不含 scoring_rubric_version 的历史指纹格式。其余请求字段
            # 完全一致时它代表同一请求，必须继续沿用库中的旧值：仓库层的 claim / takeover /
            # mark_* 谓词都按 request_fingerprint 匹配，换成新值会让这些写入静默 no-op。
            request_fingerprint = run_record.request_fingerprint
        if run_record.status is ScoringRunStatus.COMPLETED:
            return self._result_from_result_json(run_record.result_json).model_dump(mode="json")
        if run_record.status is ScoringRunStatus.FAILED:
            return self._result_from_result_json(run_record.result_json).model_dump(mode="json")
        lease_owner = _lease_owner()
        if self.document_repository.claim_scoring_run(
            project_id=project_id,
            operation_name=SCORING_EXTRACTION_OPERATION,
            idempotency_key=effective_idempotency_key,
            request_fingerprint=request_fingerprint,
            lease_owner=lease_owner,
            lease_seconds=self.lease_seconds,
        ):
            return self._run_scoring_extraction(
                agent_input=agent_input,
                project_id=project_id,
                requirement_run_id=requirement_run_id,
                scoring_run_id=run_record.run_id,
                request_fingerprint=request_fingerprint,
                idempotency_key=effective_idempotency_key,
                lease_owner=lease_owner,
            )
        return self._wait_for_scoring_run(
            agent_input=agent_input,
            project_id=project_id,
            requirement_run_id=requirement_run_id,
            request_fingerprint=request_fingerprint,
            idempotency_key=effective_idempotency_key,
            deadline=monotonic() + max(timeout_seconds, 1.0),
        )

    def _effective_default_idempotency_key(
        self,
        *,
        project_id: str,
        request_fingerprint: str,
        legacy_request_fingerprint: str,
    ) -> str:
        # 未显式传幂等键时键就是指纹本身，因此升级前落库的 run 的键是历史格式指纹。
        # 先按历史键探测一次，命中同一请求时沿用旧键，避免把同一请求当成新请求重跑。
        legacy_run = self.document_repository.get_scoring_run(
            project_id=project_id,
            operation_name=SCORING_EXTRACTION_OPERATION,
            idempotency_key=legacy_request_fingerprint,
        )
        if legacy_run is not None and legacy_run.request_fingerprint == legacy_request_fingerprint:
            return legacy_request_fingerprint
        return request_fingerprint

    def get_scoring_run(self, *, project_id: str, run_id: str) -> ScoringRunView:
        run = self.document_repository.get_scoring_run_by_run_id(
            project_id=project_id,
            run_id=run_id,
        )
        if run is None:
            raise ValueError("scoring run was not found")
        if run.status in {ScoringRunStatus.COMPLETED, ScoringRunStatus.FAILED} and (
            run.result_json is None
        ):
            raise RuntimeError("scoring run is missing its result payload")
        return run

    def get_scoring_result(self, *, project_id: str, run_id: str) -> ScoringResultView:
        run = self.get_scoring_run(project_id=project_id, run_id=run_id)
        return self._scoring_result_view_from_run(run)

    def get_latest_scoring_run_for_requirement(
        self,
        *,
        project_id: str,
        requirement_run_id: str,
    ) -> ScoringRunView:
        run = self.document_repository.get_latest_scoring_run_for_requirement(
            project_id=project_id,
            requirement_run_id=requirement_run_id,
        )
        if run is None:
            raise ValueError("scoring run was not found")
        if run.status in {ScoringRunStatus.COMPLETED, ScoringRunStatus.FAILED} and (
            run.result_json is None
        ):
            raise RuntimeError("scoring run is missing its result payload")
        return run

    def get_latest_scoring_result_for_requirement(
        self,
        *,
        project_id: str,
        requirement_run_id: str,
    ) -> ScoringResultView:
        run = self.get_latest_scoring_run_for_requirement(
            project_id=project_id,
            requirement_run_id=requirement_run_id,
        )
        return self._scoring_result_view_from_run(run)

    def _source_inputs_from_requirement_result(
        self,
        *,
        project_id: str,
        document_id: str,
        result_json: dict[str, object],
    ) -> tuple[list[DocumentBlock], list[TableReference]]:
        requirement_envelope = _PersistedRequirements.model_validate(
            {"requirements": result_json.get("requirements")}
        )
        source_blocks: list[DocumentBlock] = []
        source_table_references: list[TableReference] = []
        seen_block_keys: set[tuple[str, int, str]] = set()
        seen_table_keys: set[tuple[str, int, str]] = set()
        tables_by_key = {
            (table.page_number, table.table_id): table
            for table in self.document_repository.list_tables(
                project_id=project_id,
                document_id=document_id,
            )
        }

        for requirement in requirement_envelope.requirements:
            for source_ref in requirement.source_refs:
                block = self.document_repository.get_block(
                    project_id=project_id,
                    document_id=document_id,
                    page_number=source_ref.page_number,
                    block_id=source_ref.block_id,
                )
                if block is not None:
                    if source_ref.quote not in block.text:
                        raise ValueError(
                            "requirement source reference quote does not match the stored block"
                        )
                    block_key = (block.document_id, block.page_number, block.block_id)
                    if block_key not in seen_block_keys:
                        seen_block_keys.add(block_key)
                        source_blocks.append(
                            DocumentBlock(
                                document_id=block.document_id,
                                page_number=block.page_number,
                                block_id=block.block_id,
                                text=block.text,
                                block_type=block.block_type,
                            )
                        )
                    continue

                table = tables_by_key.get((source_ref.page_number, source_ref.block_id))
                if table is None:
                    raise ValueError("requirement source reference does not match stored content")
                table_quote = "\n".join(" | ".join(row) for row in table.rows)
                if source_ref.quote not in table_quote:
                    raise ValueError(
                        "requirement source reference quote does not match the stored table"
                    )
                table_key = (document_id, table.page_number, table.table_id)
                if table_key not in seen_table_keys:
                    seen_table_keys.add(table_key)
                    source_blocks.append(
                        DocumentBlock(
                            document_id=document_id,
                            page_number=table.page_number,
                            block_id=table.table_id,
                            text=table_quote,
                            block_type="table",
                        )
                    )
                    source_table_references.append(
                        TableReference(
                            document_id=document_id,
                            page_number=table.page_number,
                            block_id=table.table_id,
                            quote=table_quote,
                        )
                    )

        if not source_blocks and not source_table_references:
            raise ValueError("requirement result has no usable source references")
        return source_blocks, source_table_references

    def _run_scoring_extraction(
        self,
        *,
        agent_input: ScoringAgentInput,
        project_id: str,
        requirement_run_id: str,
        scoring_run_id: str,
        request_fingerprint: str,
        idempotency_key: str,
        lease_owner: str,
    ) -> dict[str, object]:
        from workflow import extract_scoring_node

        try:
            result = extract_scoring_node(
                {
                    "execution_context": agent_input.execution_context,
                    "project_id": project_id,
                    "document_id": agent_input.document_id,
                    "section_ids": agent_input.section_ids,
                    "model_name": agent_input.model_name,
                    "prompt_version": agent_input.prompt_version,
                    "timeout_seconds": agent_input.timeout_seconds,
                    "max_retries": agent_input.max_retries,
                },
                provider_registry=self.provider_registry,
                runtime_security_config=self.runtime_security_config,
                source_blocks=list(agent_input.blocks),
                source_table_references=list(agent_input.table_references),
                dns_resolver=self.dns_resolver,
                scoring_agent=self.scoring_agent,
            )
        except Exception as exc:
            error_code, error_message = _map_scoring_failure(exc)
            failure_payload = _failure_result_json(
                scoring_run_id=scoring_run_id,
                requirement_run_id=requirement_run_id,
                document_id=agent_input.document_id,
                error_code=error_code,
                error_message=error_message,
            )
            try:
                self.document_repository.mark_scoring_run_failed(
                    project_id=project_id,
                    operation_name=SCORING_EXTRACTION_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    error_code=error_code,
                    error_message=error_message,
                    result_json=failure_payload,
                    lease_owner=lease_owner,
                )
            except RunLeaseLostError:
                # The lease was taken over while this attempt was running, so the run
                # already belongs to another worker. Surface the original failure
                # instead of overwriting the new owner's state.
                pass
            raise ScoringExtractionError(error_code, error_message) from None

        try:
            workflow_result = _WorkflowScoringResult.model_validate(
                _workflow_result_payload(result)
            )
        except ValidationError:
            self._fail_invalid_scoring_result(
                project_id=project_id,
                scoring_run_id=scoring_run_id,
                requirement_run_id=requirement_run_id,
                document_id=agent_input.document_id,
                request_fingerprint=request_fingerprint,
                idempotency_key=idempotency_key,
                lease_owner=lease_owner,
            )

        agent_status = AgentScoringRunStatus(str(workflow_result.scoring_status.value))
        agent_error_code = workflow_result.scoring_error_code
        if agent_status in {AgentScoringRunStatus.OK, AgentScoringRunStatus.PARTIAL}:
            try:
                public_result = _public_scoring_result_from_workflow_result(
                    scoring_run_id=scoring_run_id,
                    requirement_run_id=requirement_run_id,
                    document_id=agent_input.document_id,
                    workflow_result=workflow_result,
                )
            except ValidationError:
                self._fail_invalid_scoring_result(
                    project_id=project_id,
                    scoring_run_id=scoring_run_id,
                    requirement_run_id=requirement_run_id,
                    document_id=agent_input.document_id,
                    request_fingerprint=request_fingerprint,
                    idempotency_key=idempotency_key,
                    lease_owner=lease_owner,
                )
            completed_run = self.document_repository.mark_scoring_run_completed(
                project_id=project_id,
                operation_name=SCORING_EXTRACTION_OPERATION,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                result_json=public_result.model_dump(mode="json"),
                lease_owner=lease_owner,
            )
            if completed_run.result_json is None:
                raise RuntimeError("completed scoring run is missing its result payload")
            return completed_run.result_json

        public_result = _failed_scoring_result(
            scoring_run_id=scoring_run_id,
            requirement_run_id=requirement_run_id,
            document_id=agent_input.document_id,
            error_code=str(agent_error_code.value if agent_error_code else agent_status.value),
            error_message=_agent_failure_message(agent_status),
        )
        failed_run = self.document_repository.mark_scoring_run_failed(
            project_id=project_id,
            operation_name=SCORING_EXTRACTION_OPERATION,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            error_code=public_result.error_code or agent_status.value,
            error_message=_agent_failure_message(agent_status),
            result_json=public_result.model_dump(mode="json"),
            lease_owner=lease_owner,
        )
        if failed_run.result_json is None:
            raise RuntimeError("failed scoring run is missing its result payload")
        return failed_run.result_json

    def _fail_invalid_scoring_result(
        self,
        *,
        project_id: str,
        scoring_run_id: str,
        requirement_run_id: str,
        document_id: str,
        request_fingerprint: str,
        idempotency_key: str,
        lease_owner: str,
    ) -> NoReturn:
        invalid_result = _failed_scoring_result(
            scoring_run_id=scoring_run_id,
            requirement_run_id=requirement_run_id,
            document_id=document_id,
            error_code=SCORING_INVALID_RESULT_ERROR_CODE,
            error_message=SCORING_INVALID_RESULT_MESSAGE,
        )
        try:
            self.document_repository.mark_scoring_run_failed(
                project_id=project_id,
                operation_name=SCORING_EXTRACTION_OPERATION,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                error_code=SCORING_INVALID_RESULT_ERROR_CODE,
                error_message=SCORING_INVALID_RESULT_MESSAGE,
                result_json=invalid_result.model_dump(mode="json"),
                lease_owner=lease_owner,
            )
        except RunLeaseLostError:
            # Another worker owns the run after a lease takeover; the invalid result of
            # this attempt must not overwrite the new owner's state.
            pass
        raise ScoringExtractionError(
            SCORING_INVALID_RESULT_ERROR_CODE, SCORING_INVALID_RESULT_MESSAGE
        ) from None

    def _result_from_result_json(self, result_json: dict[str, object] | None) -> ScoringResult:
        if result_json is None:
            raise RuntimeError("scoring run is missing its result payload")
        return ScoringResult.model_validate(result_json)

    def _scoring_result_view_from_run(self, run: ScoringRunView) -> ScoringResultView:
        result_json: dict[str, object] | None = None
        if run.result_json is not None and run.status in {
            ScoringRunStatus.COMPLETED,
            ScoringRunStatus.FAILED,
        }:
            result_json = self._result_from_result_json(run.result_json).model_dump(mode="json")
        return ScoringResultView(
            scoring_run_id=run.run_id,
            requirement_run_id=run.requirement_run_id,
            document_id=run.document_id,
            status=run.status,
            error_code=run.error_code,
            error_message=run.error_message,
            created_at=run.created_at,
            updated_at=run.updated_at,
            result_json=result_json,
        )

    def _wait_for_scoring_run(
        self,
        *,
        agent_input: ScoringAgentInput,
        project_id: str,
        requirement_run_id: str,
        request_fingerprint: str,
        idempotency_key: str,
        deadline: float,
    ) -> dict[str, object]:
        while True:
            current_run = self.document_repository.get_scoring_run(
                project_id=project_id,
                operation_name=SCORING_EXTRACTION_OPERATION,
                idempotency_key=idempotency_key,
            )
            if current_run is None:
                raise RuntimeError("scoring run disappeared during idempotency wait")
            if current_run.request_fingerprint != request_fingerprint:
                raise ValueError(
                    "idempotency_key was already used for a different scoring extraction request"
                )
            if current_run.status is ScoringRunStatus.COMPLETED:
                return self._result_from_result_json(current_run.result_json).model_dump(
                    mode="json"
                )
            if current_run.status is ScoringRunStatus.FAILED:
                return self._result_from_result_json(current_run.result_json).model_dump(
                    mode="json"
                )
            if current_run.status is ScoringRunStatus.PENDING:
                pending_owner = _lease_owner()
                if self.document_repository.claim_scoring_run(
                    project_id=project_id,
                    operation_name=SCORING_EXTRACTION_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    lease_owner=pending_owner,
                    lease_seconds=self.lease_seconds,
                ):
                    return self._run_scoring_extraction(
                        agent_input=agent_input,
                        project_id=project_id,
                        requirement_run_id=requirement_run_id,
                        scoring_run_id=current_run.run_id,
                        request_fingerprint=request_fingerprint,
                        idempotency_key=idempotency_key,
                        lease_owner=pending_owner,
                    )
            elif current_run.status is ScoringRunStatus.RUNNING:
                recovery_owner = _lease_owner()
                if self.document_repository.takeover_scoring_run(
                    project_id=project_id,
                    operation_name=SCORING_EXTRACTION_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    lease_owner=recovery_owner,
                    lease_seconds=self.lease_seconds,
                    max_attempts=self.max_attempts,
                ):
                    return self._run_scoring_extraction(
                        agent_input=agent_input,
                        project_id=project_id,
                        requirement_run_id=requirement_run_id,
                        scoring_run_id=current_run.run_id,
                        request_fingerprint=request_fingerprint,
                        idempotency_key=idempotency_key,
                        lease_owner=recovery_owner,
                    )
                if self.document_repository.fail_scoring_run_after_exhausted_recovery(
                    project_id=project_id,
                    operation_name=SCORING_EXTRACTION_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    error_code=SCORING_RECOVERY_EXHAUSTED_ERROR_CODE,
                    error_message=SCORING_RECOVERY_EXHAUSTED_MESSAGE,
                    result_json=_failure_result_json(
                        scoring_run_id=current_run.run_id,
                        requirement_run_id=requirement_run_id,
                        document_id=agent_input.document_id,
                        error_code=SCORING_RECOVERY_EXHAUSTED_ERROR_CODE,
                        error_message=SCORING_RECOVERY_EXHAUSTED_MESSAGE,
                    ),
                    max_attempts=self.max_attempts,
                ):
                    continue
            if monotonic() >= deadline:
                raise TimeoutError("scoring extraction is still running")
            sleep(0.1)


def _normalize_idempotency_key(value: str) -> str:
    key = value.strip()
    if not key:
        raise ValueError("idempotency_key must not be empty")
    return key


def _run_id() -> str:
    return f"scorerun_{uuid4().hex}"


def _lease_owner() -> str:
    return f"worker_{uuid4().hex}"


def _workflow_result_payload(result: Mapping[str, object] | BaseModel) -> dict[str, object]:
    """Normalize a scoring node return value into a candidate delta payload.

    The production node (`workflow.extract_scoring_node`) returns a plain mapping; a
    Pydantic model carrying the same delta fields is normalized the same way. The
    payload is only a candidate: `_WorkflowScoringResult` remains the firewall that
    decides whether the shape is admissible, so agent-level results such as
    `ScoringAgentResult` are rejected there rather than here.
    """

    if isinstance(result, BaseModel):
        return result.model_dump(mode="json")
    return dict(result)


def _public_scoring_result_from_workflow_result(
    *,
    scoring_run_id: str,
    requirement_run_id: str,
    document_id: str,
    workflow_result: _WorkflowScoringResult,
) -> ScoringResult:
    items = [
        ScoringResultItem(
            item_name=item.item_name,
            category=item.category,
            score_value=item.max_score,
            status=(
                ScoringResultItemStatus.NEEDS_REVIEW
                if item.needs_review
                else ScoringResultItemStatus.VALID
            ),
            explanation=item.scoring_rule,
            required_evidence=list(item.required_evidence),
            source_refs=[
                ScoringResultSourceRef(
                    document_id=source_ref.document_id,
                    page_number=source_ref.page_number,
                    block_id=source_ref.block_id,
                    quote=source_ref.quote,
                )
                for source_ref in item.source_refs
            ],
        )
        for item in workflow_result.scoring_items
    ]
    status_map = {
        WorkflowScoringRunStatus.OK: ScoringResultStatus.OK,
        WorkflowScoringRunStatus.PARTIAL: ScoringResultStatus.PARTIAL,
        WorkflowScoringRunStatus.FAILED_VALIDATION: ScoringResultStatus.FAILED,
        WorkflowScoringRunStatus.RETRY_EXHAUSTED: ScoringResultStatus.FAILED,
        WorkflowScoringRunStatus.POLICY_DENIED: ScoringResultStatus.FAILED,
        WorkflowScoringRunStatus.INVALID_JSON: ScoringResultStatus.FAILED,
        WorkflowScoringRunStatus.INVALID_SCHEMA: ScoringResultStatus.FAILED,
        WorkflowScoringRunStatus.TIMEOUT: ScoringResultStatus.FAILED,
    }
    public_status = status_map[workflow_result.scoring_status]
    return ScoringResult(
        scoring_run_id=scoring_run_id,
        requirement_run_id=requirement_run_id,
        document_id=document_id,
        status=public_status,
        items=items,
        summary=ScoringResultSummary(
            item_count=len(items),
            total_score=sum(item.score_value for item in items),
        ),
        error_code=(
            workflow_result.scoring_error_code.value
            if workflow_result.scoring_error_code is not None
            else None
        ),
        error_message=_public_error_message(public_status, workflow_result),
    )


def _failure_result_json(
    *,
    scoring_run_id: str,
    requirement_run_id: str,
    document_id: str,
    error_code: str,
    error_message: str,
) -> dict[str, object]:
    return _failed_scoring_result(
        scoring_run_id=scoring_run_id,
        requirement_run_id=requirement_run_id,
        document_id=document_id,
        error_code=error_code,
        error_message=error_message,
    ).model_dump(mode="json")


def _public_error_message(
    status: ScoringResultStatus,
    workflow_result: _WorkflowScoringResult,
) -> str | None:
    if status is ScoringResultStatus.PARTIAL:
        return "Scoring extraction completed with validation issues."
    if status is ScoringResultStatus.FAILED:
        return _agent_failure_message(
            AgentScoringRunStatus(str(workflow_result.scoring_status.value))
        )
    return None


def _failed_scoring_result(
    *,
    scoring_run_id: str,
    requirement_run_id: str,
    document_id: str,
    error_code: str,
    error_message: str,
) -> ScoringResult:
    return ScoringResult(
        scoring_run_id=scoring_run_id,
        requirement_run_id=requirement_run_id,
        document_id=document_id,
        status=ScoringResultStatus.FAILED,
        items=[],
        summary=ScoringResultSummary(item_count=0, total_score=0),
        error_code=error_code,
        error_message=error_message,
    )


def _map_scoring_failure(exc: BaseException) -> tuple[str, str]:
    if isinstance(exc, (TimeoutError, ProviderTimeoutError)):
        return "provider_timeout", "Scoring extraction timed out."
    if isinstance(exc, ProviderError):
        return "provider_unavailable", "Scoring extraction provider is unavailable."
    if isinstance(exc, SecurityValidationError):
        return "policy_denied", "Scoring extraction was denied by policy."
    if exc.__class__.__name__ == "ScoringNodeError":
        return "scoring_node_failed", "Scoring extraction node failed."
    return "scoring_extraction_failed", "Scoring extraction failed."


def _agent_failure_message(status: AgentScoringRunStatus) -> str:
    messages: dict[AgentScoringRunStatus, str] = {
        AgentScoringRunStatus.FAILED_VALIDATION: "Scoring extraction failed validation.",
        AgentScoringRunStatus.RETRY_EXHAUSTED: "Scoring extraction retries were exhausted.",
        AgentScoringRunStatus.POLICY_DENIED: "Scoring extraction was denied by policy.",
        AgentScoringRunStatus.INVALID_JSON: "Scoring extraction response was invalid JSON.",
        AgentScoringRunStatus.INVALID_SCHEMA: (
            "Scoring extraction response failed schema validation."
        ),
        AgentScoringRunStatus.TIMEOUT: "Scoring extraction timed out.",
    }
    return messages.get(status, "Scoring extraction failed.")


def _build_request_fingerprints(
    *,
    execution_context: ExecutionContext,
    project_id: str,
    requirement_run_id: str,
    document_id: str,
    requirement_result_json: dict[str, object],
    blocks: Sequence[DocumentBlock],
    table_references: Sequence[TableReference],
    model_name: str,
    prompt_version: str,
    timeout_seconds: float,
    max_retries: int,
) -> tuple[str, str]:
    """Return the current fingerprint and the pre-rubric-version legacy fingerprint.

    The legacy fingerprint is the digest of the exact same payload without the
    ``scoring_rubric_version`` key, which is how runs created before that field was
    introduced were fingerprinted. Both values are derived from one payload so the
    historical format never has to be reconstructed by string manipulation.
    """
    legacy_payload = {
        "project_id": project_id,
        "requirement_run_id": requirement_run_id,
        "document_id": document_id,
        "requirement_result_json": requirement_result_json,
        "blocks": [block.model_dump(mode="json") for block in blocks],
        "table_references": [
            table_reference.model_dump(mode="json") for table_reference in table_references
        ],
        "model_name": model_name,
        "prompt_version": prompt_version,
        "timeout_seconds": timeout_seconds,
        "max_retries": max_retries,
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
    current_payload: dict[str, object] = {
        **legacy_payload,
        "scoring_rubric_version": SCORING_RUBRIC_VERSION,
    }
    return _digest_fingerprint_payload(current_payload), _digest_fingerprint_payload(legacy_payload)


def _digest_fingerprint_payload(payload: dict[str, object]) -> str:
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()


def _validate_scoring_parameters(*, timeout_seconds: float, max_retries: int) -> None:
    if not math.isfinite(timeout_seconds):
        raise ValueError("timeout_seconds must be finite")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if timeout_seconds > REQUIREMENT_MAX_TIMEOUT_SECONDS:
        raise ValueError(
            f"timeout_seconds must be less than or equal to {REQUIREMENT_MAX_TIMEOUT_SECONDS}"
        )
    if max_retries < 0:
        raise ValueError("max_retries must be non-negative")
    if max_retries > REQUIREMENT_MAX_RETRIES:
        raise ValueError(f"max_retries must be less than or equal to {REQUIREMENT_MAX_RETRIES}")


def _unique_section_ids(section_ids: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    unique_section_ids: list[str] = []
    for section_id in section_ids:
        if section_id not in seen:
            seen.add(section_id)
            unique_section_ids.append(section_id)
    return unique_section_ids


__all__ = ["ScoringExtractionError", "ScoringExtractionService"]
