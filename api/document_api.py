"""Formal document parsing API facade.

The current environment does not include FastAPI, so this module provides the versioned API
semantics as a test-callable facade. A future web router can delegate to the same methods.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from agents import (
    REQUIREMENT_MAX_OUTPUT_TOKENS,
    REQUIREMENT_MAX_RETRIES,
    REQUIREMENT_MAX_TIMEOUT_SECONDS,
    TECHNICAL_PARAMETER_MAX_OUTPUT_TOKENS,
    TECHNICAL_PARAMETER_MAX_RETRIES,
    TECHNICAL_PARAMETER_MAX_TIMEOUT_SECONDS,
    TableReference,
)
from application.document_service import DocumentParsingService, ParsedDocumentView
from application.retrieval_service import (
    DocumentRetrievalService,
    HybridSearchService,
    VectorRetrievalService,
)
from domain import ExecutionContext
from domain.document import (
    DocumentRecord,
    DocumentStatus,
    DocumentUploadInput,
    OcrPageText,
    OcrTaskView,
    ParsedDocumentBlock,
    ParsedTable,
    ParseTaskRecord,
    RequirementRunView,
    ScoringResultView,
    ScoringRunView,
    TechnicalParameterRunView,
)
from domain.retrieval import RetrievalQuery, RetrievalResult
from domain.technical_parameters import TechnicalParameterItemRecord


class RequirementExtractionServiceLike(Protocol):
    @property
    def model_name(self) -> str: ...

    @property
    def prompt_version(self) -> str: ...

    def extract_requirements(
        self,
        *,
        project_id: str,
        document_id: str,
        execution_context: ExecutionContext,
        source_blocks: Sequence[ParsedDocumentBlock],
        model_name: str | None = None,
        prompt_version: str | None = None,
        source_table_references: Sequence[TableReference] | None = None,
        section_ids: list[str] | tuple[str, ...] | None = None,
        idempotency_key: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        max_output_tokens: int = 4096,
    ) -> Mapping[str, object]: ...


class ScoringExtractionServiceLike(Protocol):
    @property
    def model_name(self) -> str: ...

    @property
    def prompt_version(self) -> str: ...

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

    def get_scoring_run(self, *, project_id: str, run_id: str) -> ScoringRunView: ...

    def get_scoring_result(self, *, project_id: str, run_id: str) -> ScoringResultView: ...

    def get_latest_scoring_run_for_requirement(
        self,
        *,
        project_id: str,
        requirement_run_id: str,
    ) -> ScoringRunView: ...

    def get_latest_scoring_result_for_requirement(
        self,
        *,
        project_id: str,
        requirement_run_id: str,
    ) -> ScoringResultView: ...


class TechnicalParameterExtractionServiceLike(Protocol):
    @property
    def model_name(self) -> str: ...

    @property
    def prompt_version(self) -> str: ...

    def extract_technical_parameters(
        self,
        *,
        project_id: str,
        document_id: str,
        execution_context: ExecutionContext,
        source_blocks: Sequence[ParsedDocumentBlock],
        source_table_references: Sequence[TableReference] | None = None,
        section_ids: list[str] | tuple[str, ...] | None = None,
        idempotency_key: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        max_output_tokens: int = 4096,
    ) -> Mapping[str, object]: ...

    def get_technical_parameter_run(
        self, *, project_id: str, run_id: str
    ) -> TechnicalParameterRunView: ...

    def list_technical_parameters(
        self,
        *,
        project_id: str,
    ) -> list[TechnicalParameterItemRecord]: ...


@dataclass(frozen=True, slots=True)
class DocumentApi:
    service: DocumentParsingService
    requirement_service: RequirementExtractionServiceLike | None = None
    scoring_service: ScoringExtractionServiceLike | None = None
    technical_parameter_service: TechnicalParameterExtractionServiceLike | None = None
    retrieval_service: DocumentRetrievalService | None = None
    vector_retrieval_service: VectorRetrievalService | None = None
    hybrid_retrieval_service: HybridSearchService | None = None

    def upload_document(
        self,
        *,
        project_id: str,
        filename: str,
        mime_type: str,
        content: bytes,
        idempotency_key: str | None,
        execution_context: ExecutionContext,
    ) -> DocumentRecord:
        """POST /v1/projects/{project_id}/documents"""
        return self.service.upload_document(
            upload=DocumentUploadInput(
                project_id=project_id,
                filename=filename,
                mime_type=mime_type,
                content=content,
                idempotency_key=idempotency_key,
            ),
            execution_context=execution_context,
        )

    def create_parse_task(
        self,
        *,
        project_id: str,
        document_id: str,
        idempotency_key: str,
        execution_context: ExecutionContext,
    ) -> ParseTaskRecord:
        """POST /v1/projects/{project_id}/documents/{document_id}/parse-tasks"""
        return self.service.create_parse_task(
            project_id=project_id,
            document_id=document_id,
            idempotency_key=idempotency_key,
            execution_context=execution_context,
        )

    def run_parse_task(
        self,
        *,
        project_id: str,
        task_id: str,
        execution_context: ExecutionContext,
    ) -> ParseTaskRecord:
        """POST /v1/projects/{project_id}/parse-tasks/{task_id}:run"""
        return self.service.run_parse_task(
            project_id=project_id,
            task_id=task_id,
            execution_context=execution_context,
        )

    def create_ocr_task(
        self,
        *,
        project_id: str,
        document_id: str,
        idempotency_key: str,
        execution_context: ExecutionContext,
    ) -> OcrTaskView:
        """POST /v1/projects/{project_id}/documents/{document_id}/ocr-tasks"""
        return self.service.create_ocr_task(
            project_id=project_id,
            document_id=document_id,
            idempotency_key=idempotency_key,
            execution_context=execution_context,
        )

    def start_ocr_task(
        self,
        *,
        project_id: str,
        task_id: str,
        execution_context: ExecutionContext,
    ) -> OcrTaskView:
        """POST /v1/ocr-tasks/{task_id}:start"""
        return self.service.start_ocr_task(
            project_id=project_id,
            task_id=task_id,
            execution_context=execution_context,
        )

    def run_ocr_task(
        self,
        *,
        project_id: str,
        task_id: str,
        execution_context: ExecutionContext,
    ) -> OcrTaskView:
        """POST /v1/ocr-tasks/{task_id}:run"""
        return self.service.run_ocr_task(
            project_id=project_id,
            task_id=task_id,
            execution_context=execution_context,
        )

    def complete_ocr_task(
        self,
        *,
        project_id: str,
        task_id: str,
        execution_context: ExecutionContext,
        pages: list[OcrPageText],
    ) -> OcrTaskView:
        """POST /v1/ocr-tasks/{task_id}:complete"""
        return self.service.complete_ocr_task(
            project_id=project_id,
            task_id=task_id,
            execution_context=execution_context,
            pages=pages,
        )

    def retry_ocr_task(
        self,
        *,
        project_id: str,
        task_id: str,
        execution_context: ExecutionContext,
    ) -> OcrTaskView:
        """POST /v1/ocr-tasks/{task_id}:retry"""
        return self.service.retry_ocr_task(
            project_id=project_id,
            task_id=task_id,
            execution_context=execution_context,
        )

    def fail_ocr_task(
        self,
        *,
        project_id: str,
        task_id: str,
        execution_context: ExecutionContext,
        error_code: str,
        error_message: str,
        retryable: bool,
    ) -> OcrTaskView:
        """POST /v1/ocr-tasks/{task_id}:fail"""
        return self.service.fail_ocr_task(
            project_id=project_id,
            task_id=task_id,
            execution_context=execution_context,
            error_code=error_code,
            error_message=error_message,
            retryable=retryable,
        )

    def get_ocr_task(self, *, project_id: str, task_id: str) -> OcrTaskView:
        """GET /v1/ocr-tasks/{task_id}"""
        return self.service.get_ocr_task(project_id=project_id, task_id=task_id)

    def get_latest_ocr_task(
        self,
        *,
        project_id: str,
        document_id: str,
    ) -> OcrTaskView | None:
        """GET /v1/documents/{document_id}/ocr-tasks/latest"""
        return self.service.get_latest_ocr_task(project_id=project_id, document_id=document_id)

    def get_parse_task(self, *, project_id: str, task_id: str) -> ParseTaskRecord:
        """GET /v1/projects/{project_id}/parse-tasks/{task_id}"""
        return self.service.get_parse_task(project_id=project_id, task_id=task_id)

    def get_parsed_document(self, *, project_id: str, document_id: str) -> ParsedDocumentView:
        """GET /v1/projects/{project_id}/documents/{document_id}/parsed-blocks"""
        return self.service.get_parsed_document(project_id=project_id, document_id=document_id)

    def get_parsed_block(
        self,
        *,
        project_id: str,
        document_id: str,
        page_number: int,
        block_id: str,
    ) -> ParsedDocumentBlock:
        """GET a parsed block by document, page, and block id."""
        return self.service.get_parsed_block(
            project_id=project_id,
            document_id=document_id,
            page_number=page_number,
            block_id=block_id,
        )

    def get_requirement_run(self, *, project_id: str, run_id: str) -> RequirementRunView:
        """GET /v1/projects/{project_id}/requirement-runs/{run_id}"""
        return self.service.get_requirement_run(project_id=project_id, run_id=run_id)

    def get_latest_requirement_run(
        self,
        *,
        project_id: str,
        document_id: str,
    ) -> RequirementRunView:
        """GET /v1/projects/{project_id}/documents/{document_id}/requirement-runs/latest"""
        return self.service.get_latest_requirement_run(
            project_id=project_id,
            document_id=document_id,
        )

    def extract_requirements(
        self,
        *,
        project_id: str,
        document_id: str,
        execution_context: ExecutionContext,
        model_name: str | None = None,
        prompt_version: str | None = None,
        section_ids: list[str] | tuple[str, ...] | None = None,
        idempotency_key: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        max_output_tokens: int = 4096,
    ) -> Mapping[str, object]:
        """POST /v1/projects/{project_id}/documents/{document_id}/requirements:extract"""
        if execution_context.project_id != project_id:
            raise ValueError("execution_context.project_id must match project_id")
        _validate_requirement_execution_parameters(
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            max_output_tokens=max_output_tokens,
        )
        if self.requirement_service is None:
            raise RuntimeError("requirement service is not configured")
        parsed_document = self.get_parsed_document(project_id=project_id, document_id=document_id)
        table_references = tuple(
            _table_reference_from_parsed_table(
                document_id=document_id,
                table=table,
            )
            for table in parsed_document.tables
        )
        effective_model_name = model_name or self.requirement_service.model_name
        effective_prompt_version = prompt_version or self.requirement_service.prompt_version
        return self.requirement_service.extract_requirements(
            project_id=project_id,
            document_id=document_id,
            execution_context=execution_context,
            source_blocks=parsed_document.blocks,
            source_table_references=table_references,
            model_name=effective_model_name,
            prompt_version=effective_prompt_version,
            section_ids=section_ids,
            idempotency_key=idempotency_key,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            max_output_tokens=max_output_tokens,
        )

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
    ) -> Mapping[str, object]:
        """POST /v1/projects/{project_id}/requirement-runs/{requirement_run_id}/scoring:extract"""
        if execution_context.project_id != project_id:
            raise ValueError("execution_context.project_id must match project_id")
        _validate_scoring_execution_parameters(
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
        )
        if self.scoring_service is None:
            raise RuntimeError("scoring service is not configured")
        effective_model_name = model_name or self.scoring_service.model_name
        effective_prompt_version = prompt_version or self.scoring_service.prompt_version
        return self.scoring_service.extract_scoring(
            project_id=project_id,
            requirement_run_id=requirement_run_id,
            execution_context=execution_context,
            model_name=effective_model_name,
            prompt_version=effective_prompt_version,
            idempotency_key=idempotency_key,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
        )

    def extract_technical_parameters(
        self,
        *,
        project_id: str,
        document_id: str,
        execution_context: ExecutionContext,
        section_ids: list[str] | tuple[str, ...] | None = None,
        idempotency_key: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        max_output_tokens: int = 4096,
    ) -> Mapping[str, object]:
        """POST /v1/projects/{project_id}/technical-parameter-runs"""
        if execution_context.project_id != project_id:
            raise ValueError("execution_context.project_id must match project_id")
        _validate_technical_parameter_execution_parameters(
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            max_output_tokens=max_output_tokens,
        )
        if self.technical_parameter_service is None:
            raise RuntimeError("technical parameter service is not configured")
        parsed_document = self.get_parsed_document(project_id=project_id, document_id=document_id)
        if (
            parsed_document.document.status is not DocumentStatus.PARSED
            or not parsed_document.blocks
        ):
            raise ValueError("document parse required")
        table_references = tuple(
            _table_reference_from_parsed_table(document_id=document_id, table=table)
            for table in parsed_document.tables
        )
        return self.technical_parameter_service.extract_technical_parameters(
            project_id=project_id,
            document_id=document_id,
            execution_context=execution_context,
            source_blocks=parsed_document.blocks,
            source_table_references=table_references,
            section_ids=section_ids,
            idempotency_key=idempotency_key,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            max_output_tokens=max_output_tokens,
        )

    def get_technical_parameter_run(
        self, *, project_id: str, run_id: str
    ) -> TechnicalParameterRunView:
        if self.technical_parameter_service is None:
            raise RuntimeError("technical parameter service is not configured")
        return self.technical_parameter_service.get_technical_parameter_run(
            project_id=project_id, run_id=run_id
        )

    def list_technical_parameters(self, *, project_id: str) -> list[TechnicalParameterItemRecord]:
        if self.technical_parameter_service is None:
            raise RuntimeError("technical parameter service is not configured")
        return self.technical_parameter_service.list_technical_parameters(project_id=project_id)

    def get_scoring_run(self, *, project_id: str, run_id: str) -> ScoringRunView:
        """GET /v1/projects/{project_id}/scoring-runs/{run_id}"""
        if self.scoring_service is None:
            raise RuntimeError("scoring service is not configured")
        return self.scoring_service.get_scoring_run(project_id=project_id, run_id=run_id)

    def get_scoring_result(self, *, project_id: str, run_id: str) -> ScoringResultView:
        """GET /v1/projects/{project_id}/scoring-runs/{run_id}/result"""
        if self.scoring_service is None:
            raise RuntimeError("scoring service is not configured")
        return self.scoring_service.get_scoring_result(project_id=project_id, run_id=run_id)

    def get_latest_scoring_run_for_requirement(
        self,
        *,
        project_id: str,
        requirement_run_id: str,
    ) -> ScoringRunView:
        """GET the latest scoring run for a requirement run."""
        if self.scoring_service is None:
            raise RuntimeError("scoring service is not configured")
        return self.scoring_service.get_latest_scoring_run_for_requirement(
            project_id=project_id,
            requirement_run_id=requirement_run_id,
        )

    def get_latest_scoring_result_for_requirement(
        self,
        *,
        project_id: str,
        requirement_run_id: str,
    ) -> ScoringResultView:
        """GET the latest scoring result for a requirement run."""
        if self.scoring_service is None:
            raise RuntimeError("scoring service is not configured")
        return self.scoring_service.get_latest_scoring_result_for_requirement(
            project_id=project_id,
            requirement_run_id=requirement_run_id,
        )

    def search_blocks(self, *, query: RetrievalQuery) -> RetrievalResult:
        """GET /v1/projects/{project_id}/retrieval/blocks"""
        if self.retrieval_service is None:
            raise RuntimeError("retrieval service is not configured")
        return self.retrieval_service.search(query=query)

    def search_vectors(
        self,
        *,
        query: RetrievalQuery,
        execution_context: ExecutionContext,
    ) -> RetrievalResult:
        """POST /v1/projects/{project_id}/retrieval/vector-search"""
        if self.vector_retrieval_service is None:
            raise RuntimeError("vector retrieval service is not configured")
        return self.vector_retrieval_service.search(
            query=query,
            execution_context=execution_context,
        )

    def search_hybrid(
        self,
        *,
        query: RetrievalQuery,
        execution_context: ExecutionContext,
    ) -> RetrievalResult:
        """POST /v1/projects/{project_id}/retrieval/hybrid-search"""
        if self.hybrid_retrieval_service is None:
            raise RuntimeError("hybrid retrieval service is not configured")
        return self.hybrid_retrieval_service.search(
            query=query,
            execution_context=execution_context,
        )

    def delete_document(self, *, project_id: str, document_id: str) -> bool:
        """DELETE /v1/projects/{project_id}/documents/{document_id}"""
        return self.service.delete_document(project_id=project_id, document_id=document_id)


def _validate_requirement_execution_parameters(
    *,
    timeout_seconds: float,
    max_retries: int,
    max_output_tokens: int,
) -> None:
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
    if max_output_tokens <= 0:
        raise ValueError("max_output_tokens must be positive")
    if max_output_tokens > REQUIREMENT_MAX_OUTPUT_TOKENS:
        raise ValueError(
            f"max_output_tokens must be less than or equal to {REQUIREMENT_MAX_OUTPUT_TOKENS}"
        )


def _validate_technical_parameter_execution_parameters(
    *,
    timeout_seconds: float,
    max_retries: int,
    max_output_tokens: int,
) -> None:
    if not math.isfinite(timeout_seconds):
        raise ValueError("timeout_seconds must be finite")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if timeout_seconds > TECHNICAL_PARAMETER_MAX_TIMEOUT_SECONDS:
        raise ValueError(
            "timeout_seconds must be less than or equal to "
            f"{TECHNICAL_PARAMETER_MAX_TIMEOUT_SECONDS}"
        )
    if max_retries < 0:
        raise ValueError("max_retries must be non-negative")
    if max_retries > TECHNICAL_PARAMETER_MAX_RETRIES:
        raise ValueError(
            f"max_retries must be less than or equal to {TECHNICAL_PARAMETER_MAX_RETRIES}"
        )
    if max_output_tokens <= 0:
        raise ValueError("max_output_tokens must be positive")
    if max_output_tokens > TECHNICAL_PARAMETER_MAX_OUTPUT_TOKENS:
        raise ValueError(
            "max_output_tokens must be less than or equal to "
            f"{TECHNICAL_PARAMETER_MAX_OUTPUT_TOKENS}"
        )


def _validate_scoring_execution_parameters(
    *,
    timeout_seconds: float,
    max_retries: int,
) -> None:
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


def _table_reference_from_parsed_table(
    *,
    document_id: str,
    table: ParsedTable,
) -> TableReference:
    return TableReference(
        document_id=document_id,
        page_number=table.page_number,
        block_id=table.table_id,
        quote="\n".join(" | ".join(row) for row in table.rows),
    )
