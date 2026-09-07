"""Application service for project-level analysis orchestration."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from time import monotonic, sleep
from typing import Protocol
from uuid import uuid4

from application.requirement_service import REQUIREMENT_EXTRACTION_OPERATION
from application.technical_parameter_service import TECHNICAL_PARAMETER_EXTRACTION_OPERATION
from domain import ExecutionContext
from domain.context import execution_context_to_json
from domain.document import (
    AnalysisRunRecord,
    AnalysisRunStage,
    AnalysisRunStageRecord,
    AnalysisRunStageStatus,
    AnalysisRunStatus,
    AnalysisRunView,
    DocumentRecord,
    DocumentStatus,
    RequirementRunStatus,
    ScoringRunStatus,
    TechnicalParameterRunStatus,
)
from infrastructure.document_repository import (
    RUN_LEASE_SECONDS_DEFAULT,
    RUN_MAX_ATTEMPTS_DEFAULT,
    DocumentRepository,
    RunLeaseLostError,
)

from .document_service import DocumentServiceError
from .requirement_service import RequirementExtractionService
from .response_matrix_service import ResponseMatrixService
from .scoring_service import (
    SCORING_EXTRACTION_OPERATION,
    ScoringExtractionError,
    ScoringExtractionService,
)
from .technical_parameter_service import (
    TechnicalParameterExtractionError,
    TechnicalParameterExtractionService,
)

ANALYSIS_RUN_OPERATION = "run_project_analysis"
ANALYSIS_RECOVERY_EXHAUSTED_ERROR_CODE = "analysis_recovery_exhausted"
ANALYSIS_RECOVERY_EXHAUSTED_MESSAGE = "analysis run did not finish after repeated recovery attempts"


class AnalysisRunDocumentApiLike(Protocol):
    def extract_requirements(
        self,
        *,
        project_id: str,
        document_id: str,
        execution_context: ExecutionContext,
        model_name: str,
        prompt_version: str,
        idempotency_key: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        max_output_tokens: int = 4096,
    ) -> Mapping[str, object]: ...

    def extract_technical_parameters(
        self,
        *,
        project_id: str,
        document_id: str,
        execution_context: ExecutionContext,
        idempotency_key: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        max_output_tokens: int = 4096,
    ) -> Mapping[str, object]: ...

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
    ) -> Mapping[str, object]: ...


class _StageFailure(Exception):
    def __init__(self, *, stage: AnalysisRunStage, code: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class AnalysisRunService:
    document_repository: DocumentRepository
    requirement_service: RequirementExtractionService | None
    scoring_service: ScoringExtractionService | None
    technical_parameter_service: TechnicalParameterExtractionService | None
    response_matrix_service: ResponseMatrixService | None
    lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT
    max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT

    def run_analysis(
        self,
        *,
        document_api: AnalysisRunDocumentApiLike,
        project_id: str,
        document_id: str | None = None,
        execution_context: ExecutionContext,
        idempotency_key: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
    ) -> AnalysisRunRecord:
        project_documents = self.document_repository.list_documents(project_id=project_id)
        anchor_document_id, selected_document_ids = _resolve_analysis_documents(
            project_documents=project_documents,
            requested_document_id=document_id,
        )
        request_fingerprint = _build_request_fingerprint(
            project_id=project_id,
            document_id=document_id,
            selected_document_ids=selected_document_ids,
            execution_context=execution_context,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
        )
        effective_idempotency_key = (
            _normalize_idempotency_key(idempotency_key)
            if idempotency_key is not None
            else request_fingerprint
        )
        run_record = self.document_repository.insert_analysis_run_if_absent(
            AnalysisRunRecord(
                run_id=_run_id(),
                project_id=project_id,
                document_id=anchor_document_id,
                operation_name=ANALYSIS_RUN_OPERATION,
                idempotency_key=effective_idempotency_key,
                request_fingerprint=request_fingerprint,
                status=AnalysisRunStatus.PENDING,
                stages=_initial_stages(),
                execution_context_json=execution_context_to_json(execution_context),
            )
        )
        if run_record.request_fingerprint != request_fingerprint:
            raise ValueError("idempotency_key was already used for a different analysis request")
        lease_owner = _lease_owner()
        if run_record.status is AnalysisRunStatus.COMPLETED:
            return run_record
        if run_record.status is AnalysisRunStatus.FAILED:
            if run_record.error_code == ANALYSIS_RECOVERY_EXHAUSTED_ERROR_CODE:
                return run_record
            if self.document_repository.claim_analysis_run(
                project_id=project_id,
                operation_name=ANALYSIS_RUN_OPERATION,
                idempotency_key=effective_idempotency_key,
                request_fingerprint=request_fingerprint,
                lease_owner=lease_owner,
                lease_seconds=self.lease_seconds,
            ):
                return self._execute_analysis(
                    document_api=document_api,
                    run_record=run_record,
                    execution_context=execution_context,
                    request_fingerprint=request_fingerprint,
                    lease_owner=lease_owner,
                    selected_document_ids=selected_document_ids,
                    timeout_seconds=timeout_seconds,
                    max_retries=max_retries,
                )
            current_run = self.document_repository.get_analysis_run(
                project_id=project_id,
                operation_name=ANALYSIS_RUN_OPERATION,
                idempotency_key=effective_idempotency_key,
            )
            if current_run is None:
                raise RuntimeError("analysis run disappeared during recovery")
            if current_run.status is AnalysisRunStatus.RUNNING:
                return self._wait_for_analysis_run(
                    document_api=document_api,
                    project_id=project_id,
                    selected_document_ids=selected_document_ids,
                    execution_context=execution_context,
                    request_fingerprint=request_fingerprint,
                    idempotency_key=effective_idempotency_key,
                    deadline=monotonic() + max(timeout_seconds, 1.0),
                    timeout_seconds=timeout_seconds,
                    max_retries=max_retries,
                )
            return current_run

        if self.document_repository.claim_analysis_run(
            project_id=project_id,
            operation_name=ANALYSIS_RUN_OPERATION,
            idempotency_key=effective_idempotency_key,
            request_fingerprint=request_fingerprint,
            lease_owner=lease_owner,
            lease_seconds=self.lease_seconds,
        ):
            return self._execute_analysis(
                document_api=document_api,
                run_record=run_record,
                execution_context=execution_context,
                request_fingerprint=request_fingerprint,
                lease_owner=lease_owner,
                selected_document_ids=selected_document_ids,
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
            )
        return self._wait_for_analysis_run(
            document_api=document_api,
            project_id=project_id,
            selected_document_ids=selected_document_ids,
            execution_context=execution_context,
            request_fingerprint=request_fingerprint,
            idempotency_key=effective_idempotency_key,
            deadline=monotonic() + max(timeout_seconds, 1.0),
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
        )

    def get_analysis_run(self, *, project_id: str, run_id: str) -> AnalysisRunView:
        view = self.document_repository.get_analysis_run_by_run_id(
            project_id=project_id,
            run_id=run_id,
        )
        if view is None:
            raise ValueError("analysis run was not found")
        return view

    def _wait_for_analysis_run(
        self,
        *,
        document_api: AnalysisRunDocumentApiLike,
        project_id: str,
        selected_document_ids: Sequence[str],
        execution_context: ExecutionContext,
        request_fingerprint: str,
        idempotency_key: str,
        deadline: float,
        timeout_seconds: float,
        max_retries: int,
    ) -> AnalysisRunRecord:
        while True:
            current_run = self.document_repository.get_analysis_run(
                project_id=project_id,
                operation_name=ANALYSIS_RUN_OPERATION,
                idempotency_key=idempotency_key,
            )
            if current_run is None:
                raise RuntimeError("analysis run disappeared during idempotency wait")
            if current_run.request_fingerprint != request_fingerprint:
                raise ValueError(
                    "idempotency_key was already used for a different analysis request"
                )
            if current_run.status in {AnalysisRunStatus.COMPLETED, AnalysisRunStatus.FAILED}:
                return current_run
            if current_run.status is AnalysisRunStatus.PENDING:
                pending_owner = _lease_owner()
                if self.document_repository.claim_analysis_run(
                    project_id=project_id,
                    operation_name=ANALYSIS_RUN_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    lease_owner=pending_owner,
                    lease_seconds=self.lease_seconds,
                ):
                    return self._execute_analysis(
                        document_api=document_api,
                        run_record=current_run,
                        execution_context=execution_context,
                        request_fingerprint=request_fingerprint,
                        lease_owner=pending_owner,
                        selected_document_ids=selected_document_ids,
                        timeout_seconds=timeout_seconds,
                        max_retries=max_retries,
                    )
            elif current_run.status is AnalysisRunStatus.RUNNING:
                recovery_owner = _lease_owner()
                if self.document_repository.takeover_analysis_run(
                    project_id=project_id,
                    operation_name=ANALYSIS_RUN_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    lease_owner=recovery_owner,
                    lease_seconds=self.lease_seconds,
                    max_attempts=self.max_attempts,
                ):
                    return self._execute_analysis(
                        document_api=document_api,
                        run_record=current_run,
                        execution_context=execution_context,
                        request_fingerprint=request_fingerprint,
                        lease_owner=recovery_owner,
                        selected_document_ids=selected_document_ids,
                        timeout_seconds=timeout_seconds,
                        max_retries=max_retries,
                    )
                exhausted_stages = _fail_running_or_pending_stages(
                    current_run.stages,
                    code=ANALYSIS_RECOVERY_EXHAUSTED_ERROR_CODE,
                    message=ANALYSIS_RECOVERY_EXHAUSTED_MESSAGE,
                )
                if self.document_repository.fail_analysis_run_after_exhausted_recovery(
                    project_id=project_id,
                    operation_name=ANALYSIS_RUN_OPERATION,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    stages=exhausted_stages,
                    error_code=ANALYSIS_RECOVERY_EXHAUSTED_ERROR_CODE,
                    error_message=ANALYSIS_RECOVERY_EXHAUSTED_MESSAGE,
                    result_json=self._result_payload(
                        project_id=project_id,
                        stages=exhausted_stages,
                        document_ids=selected_document_ids,
                    ),
                    max_attempts=self.max_attempts,
                ):
                    continue
            if monotonic() >= deadline:
                raise TimeoutError("analysis run is still running")
            sleep(0.1)

    def _execute_analysis(
        self,
        *,
        document_api: AnalysisRunDocumentApiLike,
        run_record: AnalysisRunRecord,
        execution_context: ExecutionContext,
        request_fingerprint: str,
        lease_owner: str,
        selected_document_ids: Sequence[str],
        timeout_seconds: float,
        max_retries: int,
    ) -> AnalysisRunRecord:
        stages = list(run_record.stages)
        try:
            for stage in _STAGE_ORDER:
                stage_record = _stage_record(stages, stage)
                if stage_record.status is AnalysisRunStageStatus.SUCCEEDED:
                    continue
                stages = _replace_stage(
                    stages,
                    AnalysisRunStageRecord(stage=stage, status=AnalysisRunStageStatus.RUNNING),
                )
                self._update_stages(
                    run_record=run_record,
                    request_fingerprint=request_fingerprint,
                    lease_owner=lease_owner,
                    stages=stages,
                )
                stages = _replace_stage(
                    stages,
                    self._run_stage(
                        stage=stage,
                        document_api=document_api,
                        run_record=run_record,
                        execution_context=execution_context,
                        selected_document_ids=selected_document_ids,
                        timeout_seconds=timeout_seconds,
                        max_retries=max_retries,
                    ),
                )
                self._update_stages(
                    run_record=run_record,
                    request_fingerprint=request_fingerprint,
                    lease_owner=lease_owner,
                    stages=stages,
                )
        except _StageFailure as exc:
            stages = _fail_stage_and_skip_later(
                stages,
                failed_stage=exc.stage,
                code=exc.code,
                message=exc.message,
            )
            return self.document_repository.mark_analysis_run_failed(
                project_id=run_record.project_id,
                operation_name=ANALYSIS_RUN_OPERATION,
                idempotency_key=run_record.idempotency_key,
                request_fingerprint=request_fingerprint,
                stages=stages,
                error_code=exc.code,
                error_message=exc.message,
                lease_owner=lease_owner,
                result_json=self._result_payload(
                    project_id=run_record.project_id,
                    stages=stages,
                    document_ids=selected_document_ids,
                ),
            )
        result_json = self._result_payload(
            project_id=run_record.project_id,
            stages=stages,
            document_ids=selected_document_ids,
        )
        return self.document_repository.mark_analysis_run_completed(
            project_id=run_record.project_id,
            operation_name=ANALYSIS_RUN_OPERATION,
            idempotency_key=run_record.idempotency_key,
            request_fingerprint=request_fingerprint,
            stages=stages,
            result_json=result_json,
            lease_owner=lease_owner,
        )

    def _update_stages(
        self,
        *,
        run_record: AnalysisRunRecord,
        request_fingerprint: str,
        lease_owner: str,
        stages: list[AnalysisRunStageRecord],
    ) -> None:
        self.document_repository.update_analysis_run_stages(
            project_id=run_record.project_id,
            operation_name=ANALYSIS_RUN_OPERATION,
            idempotency_key=run_record.idempotency_key,
            request_fingerprint=request_fingerprint,
            lease_owner=lease_owner,
            stages=stages,
        )

    def _result_payload(
        self,
        *,
        project_id: str,
        stages: list[AnalysisRunStageRecord],
        document_ids: Sequence[str],
    ) -> dict[str, object]:
        scoring_aggregation = _empty_scoring_aggregation()
        scoring_stage = next(
            (
                stage
                for stage in stages
                if stage.stage is AnalysisRunStage.SCORING_EXTRACTION and stage.scoring_run_ids
            ),
            None,
        )
        if scoring_stage is not None:
            scoring_run_ids = set(scoring_stage.scoring_run_ids or [])
            scoring_results = [
                run.result_json
                for run in self.document_repository.list_scoring_runs(project_id=project_id)
                if run.run_id in scoring_run_ids and run.result_json is not None
            ]
            scoring_aggregation = _aggregate_scoring_results(scoring_results)
        return _result_payload(
            stages=stages,
            document_ids=document_ids,
            scoring_aggregation=scoring_aggregation,
        )

    def _run_stage(
        self,
        *,
        stage: AnalysisRunStage,
        document_api: AnalysisRunDocumentApiLike,
        run_record: AnalysisRunRecord,
        execution_context: ExecutionContext,
        selected_document_ids: Sequence[str],
        timeout_seconds: float,
        max_retries: int,
    ) -> AnalysisRunStageRecord:
        try:
            if stage is AnalysisRunStage.REQUIREMENT_EXTRACTION:
                return self._run_requirement_stage(
                    document_api=document_api,
                    run_record=run_record,
                    execution_context=execution_context,
                    selected_document_ids=selected_document_ids,
                    timeout_seconds=timeout_seconds,
                    max_retries=max_retries,
                )
            if stage is AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION:
                return self._run_technical_parameter_stage(
                    document_api=document_api,
                    run_record=run_record,
                    execution_context=execution_context,
                    selected_document_ids=selected_document_ids,
                    timeout_seconds=timeout_seconds,
                    max_retries=max_retries,
                )
            if stage is AnalysisRunStage.SCORING_EXTRACTION:
                return self._run_scoring_stage(
                    document_api=document_api,
                    run_record=run_record,
                    execution_context=execution_context,
                    selected_document_ids=selected_document_ids,
                    timeout_seconds=timeout_seconds,
                    max_retries=max_retries,
                )
            if stage is AnalysisRunStage.RESPONSE_MATRIX_INITIALIZATION:
                return self._run_matrix_initialization_stage(run_record=run_record)
            return self._run_validation_stage(run_record=run_record)
        except _StageFailure:
            raise
        except Exception as exc:
            code, message = _map_stage_failure(stage=stage, exc=exc)
            raise _StageFailure(stage=stage, code=code, message=message) from exc

    def _run_requirement_stage(
        self,
        *,
        document_api: AnalysisRunDocumentApiLike,
        run_record: AnalysisRunRecord,
        execution_context: ExecutionContext,
        selected_document_ids: Sequence[str],
        timeout_seconds: float,
        max_retries: int,
    ) -> AnalysisRunStageRecord:
        if self.requirement_service is None:
            raise _StageFailure(
                stage=AnalysisRunStage.REQUIREMENT_EXTRACTION,
                code="requirement_service_unavailable",
                message="requirement extraction is not configured for this deployment",
            )
        if not selected_document_ids:
            raise _StageFailure(
                stage=AnalysisRunStage.REQUIREMENT_EXTRACTION,
                code="document_parse_required",
                message="at least one parsed document is required before analysis",
            )
        child_run_ids: list[str] = []
        for document_id in selected_document_ids:
            document = self.document_repository.get_document(
                project_id=run_record.project_id,
                document_id=document_id,
            )
            if document is None:
                raise _StageFailure(
                    stage=AnalysisRunStage.REQUIREMENT_EXTRACTION,
                    code="document_not_found",
                    message="document was not found",
                )
            if document.status is not DocumentStatus.PARSED:
                raise _StageFailure(
                    stage=AnalysisRunStage.REQUIREMENT_EXTRACTION,
                    code="document_parse_required",
                    message="document must be parsed before analysis",
                )
            child_key = _child_idempotency_key(
                run_id=run_record.run_id,
                stage=AnalysisRunStage.REQUIREMENT_EXTRACTION,
                document_id=document_id,
            )
            child_run = self.document_repository.get_requirement_run(
                project_id=run_record.project_id,
                operation_name=REQUIREMENT_EXTRACTION_OPERATION,
                idempotency_key=child_key,
            )
            if child_run is not None and child_run.status is RequirementRunStatus.COMPLETED:
                child_run_ids.append(child_run.run_id)
                continue
            result = document_api.extract_requirements(
                project_id=run_record.project_id,
                document_id=document_id,
                execution_context=execution_context,
                model_name=self.requirement_service.model_name,
                prompt_version=self.requirement_service.prompt_version,
                idempotency_key=child_key,
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
            )
            child_run = self.document_repository.get_requirement_run(
                project_id=run_record.project_id,
                operation_name=REQUIREMENT_EXTRACTION_OPERATION,
                idempotency_key=child_key,
            )
            if result.get("status") == "failed":
                raise _StageFailure(
                    stage=AnalysisRunStage.REQUIREMENT_EXTRACTION,
                    code=str(result.get("error_code") or "requirement_extraction_failed"),
                    message=str(result.get("error_message") or "Requirement extraction failed."),
                )
            if child_run is not None:
                child_run_ids.append(child_run.run_id)
        return AnalysisRunStageRecord(
            stage=AnalysisRunStage.REQUIREMENT_EXTRACTION,
            status=AnalysisRunStageStatus.SUCCEEDED,
            requirement_run_id=child_run_ids[0] if child_run_ids else None,
        )

    def _run_technical_parameter_stage(
        self,
        *,
        document_api: AnalysisRunDocumentApiLike,
        run_record: AnalysisRunRecord,
        execution_context: ExecutionContext,
        selected_document_ids: Sequence[str],
        timeout_seconds: float,
        max_retries: int,
    ) -> AnalysisRunStageRecord:
        if self.technical_parameter_service is None:
            raise _StageFailure(
                stage=AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION,
                code="technical_parameter_service_unavailable",
                message="technical parameter extraction is not configured for this deployment",
            )
        if not selected_document_ids:
            raise _StageFailure(
                stage=AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION,
                code="document_parse_required",
                message="at least one parsed document is required before analysis",
            )
        child_run_ids: list[str] = []
        for document_id in selected_document_ids:
            document = self.document_repository.get_document(
                project_id=run_record.project_id,
                document_id=document_id,
            )
            if document is None:
                raise _StageFailure(
                    stage=AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION,
                    code="document_not_found",
                    message="document was not found",
                )
            if document.status is not DocumentStatus.PARSED:
                raise _StageFailure(
                    stage=AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION,
                    code="document_parse_required",
                    message="document must be parsed before analysis",
                )
            child_key = _child_idempotency_key(
                run_id=run_record.run_id,
                stage=AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION,
                document_id=document_id,
            )
            child_run = self.document_repository.get_technical_parameter_run(
                project_id=run_record.project_id,
                operation_name=TECHNICAL_PARAMETER_EXTRACTION_OPERATION,
                idempotency_key=child_key,
            )
            if child_run is not None and child_run.status is TechnicalParameterRunStatus.COMPLETED:
                child_run_ids.append(child_run.run_id)
                continue
            result = document_api.extract_technical_parameters(
                project_id=run_record.project_id,
                document_id=document_id,
                execution_context=execution_context,
                idempotency_key=child_key,
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
            )
            child_run = self.document_repository.get_technical_parameter_run(
                project_id=run_record.project_id,
                operation_name=TECHNICAL_PARAMETER_EXTRACTION_OPERATION,
                idempotency_key=child_key,
            )
            if result.get("status") == "failed":
                raise _StageFailure(
                    stage=AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION,
                    code=str(result.get("error_code") or "technical_parameter_extraction_failed"),
                    message=str(
                        result.get("error_message") or "Technical parameter extraction failed."
                    ),
                )
            if child_run is not None:
                child_run_ids.append(child_run.run_id)
        return AnalysisRunStageRecord(
            stage=AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION,
            status=AnalysisRunStageStatus.SUCCEEDED,
            technical_parameter_run_id=child_run_ids[0] if child_run_ids else None,
        )

    def _run_scoring_stage(
        self,
        *,
        document_api: AnalysisRunDocumentApiLike,
        run_record: AnalysisRunRecord,
        execution_context: ExecutionContext,
        selected_document_ids: Sequence[str],
        timeout_seconds: float,
        max_retries: int,
    ) -> AnalysisRunStageRecord:
        if self.scoring_service is None:
            raise _StageFailure(
                stage=AnalysisRunStage.SCORING_EXTRACTION,
                code="scoring_service_unavailable",
                message="scoring extraction is not configured for this deployment",
            )
        if not selected_document_ids:
            raise _StageFailure(
                stage=AnalysisRunStage.SCORING_EXTRACTION,
                code="document_parse_required",
                message="at least one parsed document is required before analysis",
            )
        child_run_ids: list[str] = []
        child_results: list[Mapping[str, object]] = []
        for document_id in selected_document_ids:
            requirement_key = _child_idempotency_key(
                run_id=run_record.run_id,
                stage=AnalysisRunStage.REQUIREMENT_EXTRACTION,
                document_id=document_id,
            )
            requirement_run = self.document_repository.get_requirement_run(
                project_id=run_record.project_id,
                operation_name=REQUIREMENT_EXTRACTION_OPERATION,
                idempotency_key=requirement_key,
            )
            if requirement_run is None or requirement_run.status.value != "completed":
                raise _StageFailure(
                    stage=AnalysisRunStage.SCORING_EXTRACTION,
                    code="requirement_run_required",
                    message="completed requirement extraction is required before scoring",
                )
            child_key = _child_idempotency_key(
                run_id=run_record.run_id,
                stage=AnalysisRunStage.SCORING_EXTRACTION,
                document_id=document_id,
            )
            child_run = self.document_repository.get_scoring_run(
                project_id=run_record.project_id,
                operation_name=SCORING_EXTRACTION_OPERATION,
                idempotency_key=child_key,
            )
            if child_run is not None and child_run.status is ScoringRunStatus.COMPLETED:
                child_run_ids.append(child_run.run_id)
                if child_run.result_json is not None:
                    child_results.append(child_run.result_json)
                continue
            result = document_api.extract_scoring(
                project_id=run_record.project_id,
                requirement_run_id=requirement_run.run_id,
                execution_context=execution_context,
                idempotency_key=child_key,
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
            )
            child_run = self.document_repository.get_scoring_run(
                project_id=run_record.project_id,
                operation_name=SCORING_EXTRACTION_OPERATION,
                idempotency_key=child_key,
            )
            if result.get("status") == "failed":
                raise _StageFailure(
                    stage=AnalysisRunStage.SCORING_EXTRACTION,
                    code=str(result.get("error_code") or "scoring_extraction_failed"),
                    message=str(result.get("error_message") or "Scoring extraction failed."),
                )
            if child_run is not None:
                child_run_ids.append(child_run.run_id)
            child_results.append(result)
        aggregation = _aggregate_scoring_results(child_results)
        scoring_item_count = aggregation["source_item_count"]
        canonical_scoring_item_count = aggregation["canonical_item_count"]
        if not isinstance(scoring_item_count, int) or not isinstance(
            canonical_scoring_item_count, int
        ):
            raise RuntimeError("invalid scoring aggregation result")
        return AnalysisRunStageRecord(
            stage=AnalysisRunStage.SCORING_EXTRACTION,
            status=AnalysisRunStageStatus.SUCCEEDED,
            scoring_run_ids=child_run_ids,
            scoring_item_count=scoring_item_count,
            canonical_scoring_item_count=canonical_scoring_item_count,
        )

    def _run_matrix_initialization_stage(
        self,
        *,
        run_record: AnalysisRunRecord,
    ) -> AnalysisRunStageRecord:
        if self.response_matrix_service is None:
            raise _StageFailure(
                stage=AnalysisRunStage.RESPONSE_MATRIX_INITIALIZATION,
                code="response_matrix_service_unavailable",
                message="response matrix service is not configured for this deployment",
            )
        items = self.response_matrix_service.create_matrix(project_id=run_record.project_id)
        return AnalysisRunStageRecord(
            stage=AnalysisRunStage.RESPONSE_MATRIX_INITIALIZATION,
            status=AnalysisRunStageStatus.SUCCEEDED,
            matrix_item_count=len(items),
        )

    def _run_validation_stage(self, *, run_record: AnalysisRunRecord) -> AnalysisRunStageRecord:
        if self.response_matrix_service is None:
            raise _StageFailure(
                stage=AnalysisRunStage.VALIDATION,
                code="response_matrix_service_unavailable",
                message="response matrix service is not configured for this deployment",
            )
        items = self.response_matrix_service.validate(project_id=run_record.project_id)
        return AnalysisRunStageRecord(
            stage=AnalysisRunStage.VALIDATION,
            status=AnalysisRunStageStatus.SUCCEEDED,
            validation_item_count=len(items),
        )


_STAGE_ORDER: tuple[AnalysisRunStage, ...] = (
    AnalysisRunStage.REQUIREMENT_EXTRACTION,
    AnalysisRunStage.SCORING_EXTRACTION,
    AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION,
    AnalysisRunStage.RESPONSE_MATRIX_INITIALIZATION,
    AnalysisRunStage.VALIDATION,
)


def _initial_stages() -> list[AnalysisRunStageRecord]:
    return [
        AnalysisRunStageRecord(stage=stage, status=AnalysisRunStageStatus.PENDING)
        for stage in _STAGE_ORDER
    ]


def _stage_record(
    stages: list[AnalysisRunStageRecord],
    stage: AnalysisRunStage,
) -> AnalysisRunStageRecord:
    for record in stages:
        if record.stage is stage:
            return record
    raise RuntimeError(f"analysis stage missing: {stage.value}")


def _replace_stage(
    stages: list[AnalysisRunStageRecord],
    replacement: AnalysisRunStageRecord,
) -> list[AnalysisRunStageRecord]:
    return [replacement if record.stage is replacement.stage else record for record in stages]


def _fail_stage_and_skip_later(
    stages: list[AnalysisRunStageRecord],
    *,
    failed_stage: AnalysisRunStage,
    code: str,
    message: str,
) -> list[AnalysisRunStageRecord]:
    result: list[AnalysisRunStageRecord] = []
    saw_failed = False
    for record in stages:
        if record.stage is failed_stage:
            result.append(
                record.model_copy(
                    update={
                        "status": AnalysisRunStageStatus.FAILED,
                        "error_code": code,
                        "error_message": message,
                    }
                )
            )
            saw_failed = True
            continue
        if saw_failed and record.status is AnalysisRunStageStatus.PENDING:
            result.append(record.model_copy(update={"status": AnalysisRunStageStatus.SKIPPED}))
            continue
        result.append(record)
    return result


def _fail_running_or_pending_stages(
    stages: list[AnalysisRunStageRecord],
    *,
    code: str,
    message: str,
) -> list[AnalysisRunStageRecord]:
    result: list[AnalysisRunStageRecord] = []
    failed_one = False
    for record in stages:
        if not failed_one and record.status in {
            AnalysisRunStageStatus.RUNNING,
            AnalysisRunStageStatus.PENDING,
        }:
            result.append(
                record.model_copy(
                    update={
                        "status": AnalysisRunStageStatus.FAILED,
                        "error_code": code,
                        "error_message": message,
                    }
                )
            )
            failed_one = True
            continue
        if failed_one and record.status is AnalysisRunStageStatus.PENDING:
            result.append(record.model_copy(update={"status": AnalysisRunStageStatus.SKIPPED}))
            continue
        result.append(record)
    return result


def _result_payload(
    *,
    stages: list[AnalysisRunStageRecord],
    document_ids: Sequence[str],
    scoring_aggregation: Mapping[str, object] | None = None,
) -> dict[str, object]:
    requirement_run_id = None
    technical_parameter_run_id = None
    scoring_run_ids: list[str] = []
    scoring_item_count = None
    canonical_scoring_item_count = None
    matrix_item_count = None
    validation_item_count = None
    for stage in stages:
        requirement_run_id = requirement_run_id or stage.requirement_run_id
        technical_parameter_run_id = technical_parameter_run_id or stage.technical_parameter_run_id
        if stage.scoring_run_ids:
            scoring_run_ids.extend(stage.scoring_run_ids)
        scoring_item_count = (
            stage.scoring_item_count if stage.scoring_item_count is not None else scoring_item_count
        )
        canonical_scoring_item_count = (
            stage.canonical_scoring_item_count
            if stage.canonical_scoring_item_count is not None
            else canonical_scoring_item_count
        )
        matrix_item_count = (
            stage.matrix_item_count if stage.matrix_item_count is not None else matrix_item_count
        )
        validation_item_count = (
            stage.validation_item_count
            if stage.validation_item_count is not None
            else validation_item_count
        )
    aggregation = scoring_aggregation or _empty_scoring_aggregation()
    return {
        "document_ids": list(document_ids),
        "document_count": len(document_ids),
        "requirement_run_id": requirement_run_id,
        "technical_parameter_run_id": technical_parameter_run_id,
        "scoring_run_ids": scoring_run_ids,
        "scoring_item_count": scoring_item_count,
        "canonical_scoring_item_count": canonical_scoring_item_count,
        "scoring_summary": aggregation["summary"],
        "canonical_scoring_items": aggregation["canonical_items"],
        "matrix_item_count": matrix_item_count,
        "validation_item_count": validation_item_count,
    }


def _empty_scoring_aggregation() -> dict[str, object]:
    return {
        "summary": {
            "source_run_count": 0,
            "source_item_count": 0,
            "canonical_item_count": 0,
            "source_document_count": 0,
            "total_score": 0,
        },
        "source_item_count": 0,
        "canonical_item_count": 0,
        "canonical_items": [],
    }


def _aggregate_scoring_results(
    scoring_results: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    groups: dict[tuple[str, str, int], dict[str, object]] = {}
    source_run_ids: set[str] = set()
    source_document_ids: set[str] = set()
    source_item_count = 0
    for result in scoring_results:
        scoring_run_id = str(result.get("scoring_run_id") or "")
        requirement_run_id = str(result.get("requirement_run_id") or "")
        document_id = str(result.get("document_id") or "")
        if scoring_run_id:
            source_run_ids.add(scoring_run_id)
        if document_id:
            source_document_ids.add(document_id)
        raw_items = result.get("items")
        if not isinstance(raw_items, list):
            continue
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            item_name = str(item.get("item_name") or "")
            category = str(item.get("category") or "")
            score_value = _score_value(item.get("score_value"))
            if not item_name or not category or score_value <= 0:
                continue
            source_item_count += 1
            key = (_normalized_text(item_name), _normalized_text(category), score_value)
            group = groups.setdefault(
                key,
                {
                    "item_name": item_name,
                    "category": category,
                    "score_value": score_value,
                    "status": str(item.get("status") or "valid"),
                    "required_evidence": set(),
                    "source_refs": {},
                    "aliases": [],
                    "source_document_ids": set(),
                },
            )
            if str(item.get("status") or "") == "needs_review":
                group["status"] = "needs_review"
            _merge_required_evidence(group=group, item=item)
            _merge_source_refs(group=group, item=item)
            cast_aliases = group["aliases"]
            if isinstance(cast_aliases, list):
                cast_aliases.append(
                    {
                        "scoring_run_id": scoring_run_id,
                        "requirement_run_id": requirement_run_id,
                        "document_id": document_id,
                        "item_name": item_name,
                        "category": category,
                        "score_value": score_value,
                    }
                )
            documents = group["source_document_ids"]
            if isinstance(documents, set) and document_id:
                documents.add(document_id)
    canonical_items = [
        _canonical_scoring_item(key=key, group=group) for key, group in groups.items()
    ]
    canonical_items.sort(
        key=lambda item: (
            str(item["normalized_text"]),
            str(item["category"]).casefold(),
            _score_value(item["score_value"]),
            str(item["canonical_item_id"]),
        )
    )
    total_score = sum(_score_value(item["score_value"]) for item in canonical_items)
    return {
        "summary": {
            "source_run_count": len(source_run_ids),
            "source_item_count": source_item_count,
            "canonical_item_count": len(canonical_items),
            "source_document_count": len(source_document_ids),
            "total_score": total_score,
        },
        "source_item_count": source_item_count,
        "canonical_item_count": len(canonical_items),
        "canonical_items": canonical_items,
    }


def _score_value(value: object) -> int:
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return 0


def _merge_required_evidence(*, group: dict[str, object], item: Mapping[object, object]) -> None:
    required_evidence = group["required_evidence"]
    if not isinstance(required_evidence, set):
        return
    raw_evidence = item.get("required_evidence")
    if not isinstance(raw_evidence, list):
        return
    for evidence in raw_evidence:
        evidence_text = str(evidence).strip()
        if evidence_text:
            required_evidence.add(evidence_text)


def _merge_source_refs(*, group: dict[str, object], item: Mapping[object, object]) -> None:
    refs = group["source_refs"]
    documents = group["source_document_ids"]
    if not isinstance(refs, dict) or not isinstance(documents, set):
        return
    raw_refs = item.get("source_refs")
    if not isinstance(raw_refs, list):
        return
    for source_ref in raw_refs:
        if not isinstance(source_ref, Mapping):
            continue
        document_id = str(source_ref.get("document_id") or "").strip()
        block_id = str(source_ref.get("block_id") or "").strip()
        quote = str(source_ref.get("quote") or "").strip()
        page_number = _score_value(source_ref.get("page_number"))
        if not document_id or page_number <= 0 or not block_id or not quote:
            continue
        key = (document_id, page_number, block_id, quote)
        refs[key] = {
            "document_id": document_id,
            "page_number": page_number,
            "block_id": block_id,
            "quote": quote,
        }
        documents.add(document_id)


def _canonical_scoring_item(
    *,
    key: tuple[str, str, int],
    group: Mapping[str, object],
) -> dict[str, object]:
    required_evidence = group.get("required_evidence")
    source_refs = group.get("source_refs")
    aliases = group.get("aliases")
    source_document_ids = group.get("source_document_ids")
    evidence_values = sorted(required_evidence) if isinstance(required_evidence, set) else []
    ref_values = list(source_refs.values()) if isinstance(source_refs, dict) else []
    ref_values.sort(
        key=lambda ref: (
            str(ref["document_id"]),
            int(ref["page_number"]),
            str(ref["block_id"]),
            str(ref["quote"]),
        )
    )
    alias_values = aliases if isinstance(aliases, list) else []
    alias_values.sort(
        key=lambda alias: (
            str(alias["document_id"]),
            str(alias["scoring_run_id"]),
            str(alias["item_name"]).casefold(),
        )
    )
    documents = sorted(source_document_ids) if isinstance(source_document_ids, set) else []
    return {
        "canonical_item_id": f"scoring_{_stable_hash('|'.join(map(str, key)))}",
        "normalized_text": key[0],
        "item_name": group["item_name"],
        "category": group["category"],
        "score_value": group["score_value"],
        "status": group["status"],
        "required_evidence": evidence_values,
        "source_document_ids": documents,
        "evidence_refs": ref_values,
        "source_item_count": len(alias_values),
        "aliases": alias_values,
    }


def _normalized_text(value: str) -> str:
    return " ".join(value.casefold().split())


def _stable_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _build_request_fingerprint(
    *,
    project_id: str,
    document_id: str | None,
    selected_document_ids: Sequence[str] | None = None,
    execution_context: ExecutionContext,
    timeout_seconds: float,
    max_retries: int,
) -> str:
    documents = list(selected_document_ids) if selected_document_ids is not None else []
    if not documents and document_id is not None:
        documents = [document_id]
    payload = {
        "operation_name": ANALYSIS_RUN_OPERATION,
        "project_id": project_id,
        "document_id": document_id,
        "document_ids": documents,
        "timeout_seconds": timeout_seconds,
        "max_retries": max_retries,
        "execution_context": _execution_context_fingerprint_payload(execution_context),
    }
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()


def _normalize_idempotency_key(value: str) -> str:
    key = value.strip()
    if not key:
        raise ValueError("idempotency_key must not be empty")
    return key


def _run_id() -> str:
    return f"analysisrun_{uuid4().hex}"


def _lease_owner() -> str:
    return f"worker_{uuid4().hex}"


def _child_idempotency_key(*, run_id: str, stage: AnalysisRunStage, document_id: str) -> str:
    return f"analysis:{run_id}:{stage.value}:{document_id}"


def _resolve_analysis_documents(
    *,
    project_documents: Sequence[DocumentRecord],
    requested_document_id: str | None,
) -> tuple[str, tuple[str, ...]]:
    document_ids = sorted(document.document_id for document in project_documents)
    if not document_ids:
        raise ValueError("project must contain at least one document before analysis")
    if requested_document_id is not None:
        if requested_document_id not in document_ids:
            raise ValueError("document was not found")
        return requested_document_id, (requested_document_id,)
    parsed_document_ids = tuple(
        sorted(
            document.document_id
            for document in project_documents
            if document.status is DocumentStatus.PARSED
        )
    )
    anchor_document_id = parsed_document_ids[0] if parsed_document_ids else document_ids[0]
    return anchor_document_id, parsed_document_ids


def _map_stage_failure(*, stage: AnalysisRunStage, exc: BaseException) -> tuple[str, str]:
    if isinstance(exc, TimeoutError):
        return "stage_timeout", "analysis stage did not finish before the timeout"
    if isinstance(exc, ValueError) and "document parse required" in str(exc):
        return "document_parse_required", "document must be parsed before analysis"
    if isinstance(exc, DocumentServiceError):
        return "document_service_error", "document processing failed during analysis"
    if isinstance(exc, ScoringExtractionError):
        return exc.error_code, str(exc)
    if isinstance(exc, TechnicalParameterExtractionError):
        return exc.code, exc.message
    if isinstance(exc, RunLeaseLostError):
        return "analysis_lease_lost", "analysis run lease is no longer held"
    if isinstance(exc, ValueError):
        return "analysis_request_invalid", "analysis request is invalid"
    if stage is AnalysisRunStage.REQUIREMENT_EXTRACTION:
        return "requirement_extraction_failed", "Requirement extraction failed."
    if stage is AnalysisRunStage.SCORING_EXTRACTION:
        return "scoring_extraction_failed", "Scoring extraction failed."
    if stage is AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION:
        return "technical_parameter_extraction_failed", "Technical parameter extraction failed."
    if stage is AnalysisRunStage.RESPONSE_MATRIX_INITIALIZATION:
        return "response_matrix_initialization_failed", "Response matrix initialization failed."
    return "validation_failed", "Response matrix validation failed."


def _execution_context_fingerprint_payload(context: ExecutionContext) -> dict[str, object]:
    return {
        "project_id": context.project_id,
        "mode": context.mode.value,
        "data_level": context.data_level.value,
        "allowed_providers": [provider.value for provider in context.allowed_providers],
        "network_egress_policy": context.network_egress_policy.value,
        "tracing_policy": context.tracing_policy.value,
        "export_approval_policy": context.export_approval_policy.value,
        "retention_days": context.retention_policy.days,
    }


__all__ = [
    "ANALYSIS_RUN_OPERATION",
    "ANALYSIS_RECOVERY_EXHAUSTED_ERROR_CODE",
    "ANALYSIS_RECOVERY_EXHAUSTED_MESSAGE",
    "AnalysisRunDocumentApiLike",
    "AnalysisRunService",
]
