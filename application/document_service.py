"""Application service for document upload, parsing, query, and deletion."""

from __future__ import annotations

import hashlib
import logging
import shutil
import time
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from uuid import uuid4

from application.security_validation import RuntimeSecurityConfig, validate_task_security
from domain import (
    ExecutionContext,
    PolicyEngine,
    ProviderKind,
    execution_context_to_json,
)
from domain.document import (
    DocumentFileType,
    DocumentRecord,
    DocumentStatus,
    DocumentUploadInput,
    OcrPageText,
    OcrRecognitionResult,
    OcrTaskRecord,
    OcrTaskStatus,
    OcrTaskView,
    ParsedDocumentBlock,
    ParseDocumentRequest,
    ParsedTable,
    ParseErrorType,
    ParseTaskRecord,
    ParseTaskStatus,
    RequirementRunStatus,
    RequirementRunView,
)
from infrastructure.document_repository import DocumentRepository
from providers.document_parser import DocumentParserError
from providers.interfaces import (
    DocumentParserProvider,
    OCRProvider,
    ProviderError,
    ProviderTimeoutError,
)

logger = logging.getLogger(__name__)


class DocumentServiceError(RuntimeError):
    def __init__(
        self,
        error_type: ParseErrorType,
        message: str,
        *,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class DocumentServiceConfig:
    storage_root: Path
    temp_root: Path
    max_file_size_bytes: int = 20 * 1024 * 1024
    ocr_provider_name: str = "fake-ocr"
    ocr_provider_version: str = "test-only"
    max_ocr_attempts: int = 3
    ocr_retry_attempts: int = 2
    ocr_retry_backoff_seconds: float = 0.25
    ocr_retry_backoff_max_seconds: float = 2.0

    def __post_init__(self) -> None:
        if self.max_file_size_bytes <= 0:
            raise ValueError("max_file_size_bytes must be positive")
        if self.max_ocr_attempts <= 0:
            raise ValueError("max_ocr_attempts must be positive")
        if self.max_ocr_attempts > 10:
            raise ValueError("max_ocr_attempts exceeds the maximum allowed value")
        if self.ocr_retry_attempts < 0:
            raise ValueError("ocr_retry_attempts must not be negative")
        if self.ocr_retry_attempts > 5:
            raise ValueError("ocr_retry_attempts exceeds the maximum allowed value")
        if not isfinite(self.ocr_retry_backoff_seconds):
            raise ValueError("ocr_retry_backoff_seconds must be finite")
        if self.ocr_retry_backoff_seconds < 0:
            raise ValueError("ocr_retry_backoff_seconds must not be negative")
        if self.ocr_retry_backoff_seconds > 5:
            raise ValueError("ocr_retry_backoff_seconds exceeds the maximum allowed value")
        if not isfinite(self.ocr_retry_backoff_max_seconds):
            raise ValueError("ocr_retry_backoff_max_seconds must be finite")
        if self.ocr_retry_backoff_max_seconds < 0:
            raise ValueError("ocr_retry_backoff_max_seconds must not be negative")
        if self.ocr_retry_backoff_max_seconds > 30:
            raise ValueError("ocr_retry_backoff_max_seconds exceeds the maximum allowed value")
        if self.ocr_retry_backoff_max_seconds < self.ocr_retry_backoff_seconds:
            raise ValueError("ocr_retry_backoff_max_seconds must be >= ocr_retry_backoff_seconds")


def _document_id(*, project_id: str, checksum: str) -> str:
    """Derive a stable per-project document id.

    The id must stay deterministic so that re-uploading identical bytes into the same
    project is idempotent, but it must also stay project scoped: two projects may hold
    the same synthetic file, and documents(document_id) is the primary key.
    """
    digest = hashlib.sha256(f"{project_id}:{checksum}".encode()).hexdigest()
    return f"doc_{digest[:16]}"


@dataclass(frozen=True, slots=True)
class ParsedDocumentView:
    document: DocumentRecord
    blocks: tuple[ParsedDocumentBlock, ...]
    tables: tuple[ParsedTable, ...]


class DocumentParsingService:
    def __init__(
        self,
        *,
        repository: DocumentRepository,
        parser_provider: DocumentParserProvider,
        ocr_provider: OCRProvider | None = None,
        runtime_security_config: RuntimeSecurityConfig,
        config: DocumentServiceConfig,
        policy_engine: PolicyEngine | None = None,
    ) -> None:
        self.repository = repository
        self.parser_provider = parser_provider
        self.ocr_provider = ocr_provider
        self.runtime_security_config = runtime_security_config
        self.config = config
        self.policy_engine = policy_engine or PolicyEngine()
        self.config.storage_root.mkdir(parents=True, exist_ok=True)
        self.config.temp_root.mkdir(parents=True, exist_ok=True)

    def upload_document(
        self,
        *,
        upload: DocumentUploadInput,
        execution_context: ExecutionContext,
    ) -> DocumentRecord:
        self._authorize_parser(execution_context)
        file_type = self._validate_upload(upload)
        checksum = hashlib.sha256(upload.content).hexdigest()
        existing = self.repository.get_document_by_checksum(
            project_id=upload.project_id,
            checksum=checksum,
        )
        if existing is not None:
            return existing

        document_id = _document_id(project_id=upload.project_id, checksum=checksum)
        storage_path = self._document_storage_path(
            project_id=upload.project_id,
            document_id=document_id,
            file_type=file_type,
        )
        storage_path.parent.mkdir(parents=True, exist_ok=True)
        storage_path.write_bytes(upload.content)
        record = DocumentRecord(
            document_id=document_id,
            project_id=upload.project_id,
            filename=Path(upload.filename).name,
            mime_type=upload.mime_type,
            file_type=file_type,
            storage_path=str(storage_path),
            checksum=checksum,
            size_bytes=len(upload.content),
            status=DocumentStatus.UPLOADED,
        )
        return self.repository.insert_document_if_absent(record)

    def create_parse_task(
        self,
        *,
        project_id: str,
        document_id: str,
        idempotency_key: str,
        execution_context: ExecutionContext,
    ) -> ParseTaskRecord:
        self._authorize_parser(execution_context)
        document = self._require_document(project_id=project_id, document_id=document_id)
        if (
            self.repository.get_active_ocr_task(
                project_id=project_id,
                document_id=document_id,
            )
            is not None
        ):
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "document OCR is in progress",
                retryable=False,
            )
        key = idempotency_key.strip()
        if not key:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "idempotency_key must not be empty",
                retryable=False,
            )
        record = ParseTaskRecord(
            task_id=f"parse_{uuid4().hex}",
            document_id=document.document_id,
            project_id=project_id,
            status=ParseTaskStatus.PENDING,
            idempotency_key=key,
            attempt_count=0,
        )
        return self.repository.insert_parse_task_if_absent(record)

    def run_parse_task(
        self,
        *,
        project_id: str,
        task_id: str,
        execution_context: ExecutionContext,
    ) -> ParseTaskRecord:
        self._authorize_parser(execution_context)
        task = self.repository.get_parse_task(project_id=project_id, task_id=task_id)
        if task is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "parse task was not found",
                retryable=False,
            )
        document = self._require_document(project_id=project_id, document_id=task.document_id)
        running = self.repository.start_parse_task(
            project_id=project_id,
            task_id=task_id,
            document_id=document.document_id,
        )
        if running.status is ParseTaskStatus.FAILED:
            return running
        task_temp_dir = self.config.temp_root / project_id / task_id
        self._cleanup_path(task_temp_dir)
        task_temp_dir.mkdir(parents=True, exist_ok=True)
        try:
            result = self.parser_provider.parse(
                request=ParseDocumentRequest(
                    document_id=document.document_id,
                    file_path=Path(document.storage_path),
                    file_type=document.file_type,
                ),
                execution_context=execution_context,
            )
            if result.document_id != document.document_id:
                raise DocumentParserError(
                    ParseErrorType.PARSER_ERROR,
                    "parser returned a mismatched document id",
                    retryable=False,
                )
            return self.repository.replace_parse_result(
                project_id=project_id,
                task_id=running.task_id,
                document_id=document.document_id,
                page_count=result.page_count,
                parser_name=result.parser_name,
                parser_version=result.parser_version,
                blocks=result.blocks,
                tables=result.tables,
            )
        except DocumentParserError as exc:
            return self.repository.mark_task_failed(
                project_id=project_id,
                task_id=task_id,
                document_id=document.document_id,
                error_type=exc.error_type,
                error_message=str(exc),
                retryable=exc.retryable,
            )
        finally:
            self._cleanup_path(task_temp_dir)

    def create_ocr_task(
        self,
        *,
        project_id: str,
        document_id: str,
        idempotency_key: str,
        execution_context: ExecutionContext,
    ) -> OcrTaskView:
        self._authorize_ocr(execution_context)
        document = self._require_document(project_id=project_id, document_id=document_id)
        active_task = self.repository.get_active_ocr_task(
            project_id=project_id,
            document_id=document_id,
        )
        if active_task is not None:
            return active_task
        latest_parse_task = self.repository.get_latest_parse_task(
            project_id=project_id,
            document_id=document_id,
        )
        if (
            latest_parse_task is None
            or latest_parse_task.status is not ParseTaskStatus.FAILED
            or latest_parse_task.error_type is not ParseErrorType.OCR_REQUIRED
        ):
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "document does not require OCR",
                retryable=False,
            )
        key = idempotency_key.strip()
        if not key:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "idempotency_key must not be empty",
                retryable=False,
            )
        record = OcrTaskRecord(
            task_id=f"ocr_{uuid4().hex}",
            document_id=document.document_id,
            project_id=project_id,
            source_parse_task_id=latest_parse_task.task_id,
            status=OcrTaskStatus.PENDING,
            idempotency_key=key,
            attempt_count=0,
            execution_context_json=execution_context_to_json(execution_context),
        )
        saved = self.repository.insert_ocr_task_if_absent(record)
        if saved.status is OcrTaskStatus.PENDING:
            self.repository.update_document_status(
                project_id=project_id,
                document_id=document_id,
                status=DocumentStatus.OCR_PENDING,
            )
        view = self.repository.get_ocr_task(project_id=project_id, task_id=saved.task_id)
        if view is None:
            raise RuntimeError("ocr task insert did not produce a readable view")
        return view

    def start_ocr_task(
        self,
        *,
        project_id: str,
        task_id: str,
        execution_context: ExecutionContext,
    ) -> OcrTaskView:
        self._authorize_ocr(execution_context)
        task = self.repository.get_ocr_task(project_id=project_id, task_id=task_id)
        if task is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task was not found",
                retryable=False,
            )
        if task.status is OcrTaskStatus.RUNNING:
            return task
        if task.status is not OcrTaskStatus.PENDING:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task cannot be started in its current state",
                retryable=False,
            )
        lease_owner = f"worker_{uuid4().hex}"
        claimed = self.repository.claim_ocr_task_running(
            project_id=project_id,
            task_id=task_id,
            lease_owner=lease_owner,
        )
        if claimed is not None:
            return claimed
        current = self.repository.get_ocr_task(project_id=project_id, task_id=task_id)
        if current is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task was not found",
                retryable=False,
            )
        return current

    def retry_ocr_task(
        self,
        *,
        project_id: str,
        task_id: str,
        execution_context: ExecutionContext,
    ) -> OcrTaskView:
        self._authorize_ocr(execution_context)
        task = self.repository.get_ocr_task(project_id=project_id, task_id=task_id)
        if task is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task was not found",
                retryable=False,
            )
        self._require_document(project_id=project_id, document_id=task.document_id)
        if task.status is not OcrTaskStatus.FAILED:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "only failed ocr tasks can be retried",
                retryable=False,
            )
        if not task.retryable:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task is not retryable",
                retryable=False,
            )
        if task.attempt_count >= self.config.max_ocr_attempts:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task exceeded max retry attempts",
                retryable=False,
            )
        active_task = self.repository.get_active_ocr_task(
            project_id=project_id,
            document_id=task.document_id,
        )
        if active_task is not None:
            return active_task
        return self.repository.reset_ocr_task_for_retry(project_id=project_id, task_id=task_id)

    def complete_ocr_task(
        self,
        *,
        project_id: str,
        task_id: str,
        execution_context: ExecutionContext,
        pages: list[OcrPageText],
    ) -> OcrTaskView:
        self._authorize_ocr(execution_context)
        task = self.repository.get_ocr_task(project_id=project_id, task_id=task_id)
        if task is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task was not found",
                retryable=False,
            )
        if task.status is OcrTaskStatus.SUCCEEDED:
            return task
        if task.status not in {OcrTaskStatus.PENDING, OcrTaskStatus.RUNNING}:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task cannot complete in its current state",
                retryable=False,
            )
        document = self._require_document(project_id=project_id, document_id=task.document_id)
        normalized_pages = self._validate_ocr_pages(pages)
        blocks = self._build_ocr_blocks(
            document_id=document.document_id,
            task_id=task.task_id,
            pages=normalized_pages,
            provider_name=self.config.ocr_provider_name,
            provider_version=self.config.ocr_provider_version,
        )
        result_json = {
            "pages": [page.model_dump(mode="json") for page in normalized_pages],
            "page_count": max(page.page_number for page in normalized_pages),
            "block_count": len(blocks),
        }
        return self._persist_ocr_result(
            project_id=project_id,
            task_id=task_id,
            document=document,
            pages=normalized_pages,
            blocks=blocks,
            provider_name=self.config.ocr_provider_name,
            provider_version=self.config.ocr_provider_version,
            result_json=result_json,
            lease_owner=task.lease_owner,
        )

    def run_ocr_task(
        self,
        *,
        project_id: str,
        task_id: str,
        execution_context: ExecutionContext,
        lease_owner: str | None = None,
    ) -> OcrTaskView:
        self._authorize_ocr(execution_context)
        if self.ocr_provider is None:
            raise DocumentServiceError(
                ParseErrorType.PARSER_UNAVAILABLE,
                "ocr provider is not configured",
                retryable=False,
            )
        task = self.repository.get_ocr_task(project_id=project_id, task_id=task_id)
        if task is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task was not found",
                retryable=False,
            )
        if task.status is OcrTaskStatus.SUCCEEDED:
            return task
        if task.status not in {OcrTaskStatus.PENDING, OcrTaskStatus.RUNNING}:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task cannot run in its current state",
                retryable=False,
            )
        lease_owner_value = lease_owner or task.lease_owner
        if task.status is OcrTaskStatus.PENDING:
            if lease_owner_value is None:
                lease_owner_value = f"worker_{uuid4().hex}"
            claimed = self.repository.claim_ocr_task_running(
                project_id=project_id,
                task_id=task_id,
                lease_owner=lease_owner_value,
            )
            if claimed is not None:
                task = claimed
            else:
                current = self.repository.get_ocr_task(project_id=project_id, task_id=task_id)
                if current is None:
                    raise DocumentServiceError(
                        ParseErrorType.VALIDATION_ERROR,
                        "ocr task was not found",
                        retryable=False,
                    )
                if current.status not in {OcrTaskStatus.PENDING, OcrTaskStatus.RUNNING}:
                    raise DocumentServiceError(
                        ParseErrorType.VALIDATION_ERROR,
                        "ocr task cannot run in its current state",
                        retryable=False,
                    )
                task = current
                lease_owner_value = lease_owner_value or current.lease_owner
        document = self._require_document(project_id=project_id, document_id=task.document_id)
        max_attempts = min(
            self.config.max_ocr_attempts - task.attempt_count + 1,
            self.config.ocr_retry_attempts + 1,
        )
        max_attempts = max(1, max_attempts)
        for attempt in range(1, max_attempts + 1):
            started_at = time.perf_counter()
            try:
                result = self.ocr_provider.recognize(
                    request={
                        "document_id": document.document_id,
                        "file_path": Path(document.storage_path),
                        "file_type": document.file_type,
                    },
                    execution_context=execution_context,
                )
                if not isinstance(result, OcrRecognitionResult):
                    raise DocumentServiceError(
                        ParseErrorType.VALIDATION_ERROR,
                        "ocr provider returned an invalid result shape",
                        retryable=False,
                    )
                if result.document_id != document.document_id:
                    raise DocumentServiceError(
                        ParseErrorType.VALIDATION_ERROR,
                        "ocr provider returned a mismatched document id",
                        retryable=False,
                    )
                if not result.pages:
                    raise DocumentServiceError(
                        ParseErrorType.VALIDATION_ERROR,
                        "ocr provider returned no pages",
                        retryable=False,
                    )
                normalized_pages = self._validate_ocr_pages(list(result.pages))
                if not result.blocks:
                    raise DocumentServiceError(
                        ParseErrorType.VALIDATION_ERROR,
                        "ocr provider returned no blocks",
                        retryable=False,
                    )
                self._validate_ocr_blocks(
                    document_id=document.document_id,
                    task_id=task.task_id,
                    blocks=list(result.blocks),
                )
                result_json = {
                    "pages": [page.model_dump(mode="json") for page in normalized_pages],
                    "page_count": max(page.page_number for page in normalized_pages),
                    "block_count": len(result.blocks),
                    "request_id": result.request_id,
                }
                persisted = self._persist_ocr_result(
                    project_id=project_id,
                    task_id=task.task_id,
                    document=document,
                    pages=normalized_pages,
                    blocks=list(result.blocks),
                    provider_name=result.provider_name,
                    provider_version=result.provider_version,
                    result_json=result_json,
                    lease_owner=lease_owner_value,
                )
                self._log_ocr_event(
                    task_id=task.task_id,
                    project_id=project_id,
                    provider=result.provider_name,
                    attempt=attempt,
                    duration_ms=self._duration_ms(started_at),
                    result="succeeded",
                )
                return persisted
            except ProviderTimeoutError as exc:
                retryable = True
                error_code = getattr(exc, "error_code", "OCR_PROVIDER_TIMEOUT")
                error_message = str(exc)
            except ProviderError as exc:
                retryable = bool(getattr(exc, "retryable", False))
                error_code = getattr(exc, "error_code", "OCR_PROVIDER_ERROR")
                error_message = str(exc)
            except DocumentServiceError as exc:
                retryable = False
                error_code = exc.error_type.value
                error_message = str(exc)
            duration_ms = self._duration_ms(started_at)
            if retryable and attempt < max_attempts:
                self._log_ocr_event(
                    task_id=task.task_id,
                    project_id=project_id,
                    provider=self._provider_name(),
                    attempt=attempt,
                    duration_ms=duration_ms,
                    result="retrying",
                )
                time.sleep(self._retry_delay_seconds(attempt))
                continue
            failed = self.repository.mark_ocr_task_failed(
                project_id=project_id,
                task_id=task.task_id,
                error_code=error_code,
                error_message=error_message,
                retryable=retryable,
                lease_owner=lease_owner_value,
            )
            self._log_ocr_event(
                task_id=task.task_id,
                project_id=project_id,
                provider=self._provider_name(),
                attempt=attempt,
                duration_ms=duration_ms,
                result="failed",
            )
            return failed
        raise RuntimeError("ocr task execution exhausted its retry budget")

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
        self._authorize_ocr(execution_context)
        task = self.repository.get_ocr_task(project_id=project_id, task_id=task_id)
        if task is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task was not found",
                retryable=False,
            )
        if task.status is OcrTaskStatus.FAILED:
            return task
        if task.status not in {OcrTaskStatus.PENDING, OcrTaskStatus.RUNNING}:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task cannot fail in its current state",
                retryable=False,
            )
        return self.repository.mark_ocr_task_failed(
            project_id=project_id,
            task_id=task_id,
            error_code=error_code,
            error_message=error_message,
            retryable=retryable,
            lease_owner=task.lease_owner,
        )

    def get_ocr_task(self, *, project_id: str, task_id: str) -> OcrTaskView:
        task = self.repository.get_ocr_task(project_id=project_id, task_id=task_id)
        if task is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr task was not found",
                retryable=False,
            )
        return task

    def get_latest_ocr_task(self, *, project_id: str, document_id: str) -> OcrTaskView | None:
        self._require_document(project_id=project_id, document_id=document_id)
        return self.repository.get_latest_ocr_task(project_id=project_id, document_id=document_id)

    def get_parse_task(self, *, project_id: str, task_id: str) -> ParseTaskRecord:
        task = self.repository.get_parse_task(project_id=project_id, task_id=task_id)
        if task is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "parse task was not found",
                retryable=False,
            )
        return task

    def get_parsed_document(self, *, project_id: str, document_id: str) -> ParsedDocumentView:
        document = self._require_document(project_id=project_id, document_id=document_id)
        blocks = self.repository.list_blocks(project_id=project_id, document_id=document_id)
        tables = self.repository.list_tables(project_id=project_id, document_id=document_id)
        return ParsedDocumentView(document=document, blocks=tuple(blocks), tables=tuple(tables))

    def get_parsed_block(
        self,
        *,
        project_id: str,
        document_id: str,
        page_number: int,
        block_id: str,
    ) -> ParsedDocumentBlock:
        block = self.repository.get_block(
            project_id=project_id,
            document_id=document_id,
            page_number=page_number,
            block_id=block_id,
        )
        if block is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "parsed block was not found",
                retryable=False,
            )
        return block

    def get_requirement_run(self, *, project_id: str, run_id: str) -> RequirementRunView:
        run = self.repository.get_requirement_run_by_run_id(project_id=project_id, run_id=run_id)
        if run is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "requirement run was not found",
                retryable=False,
            )
        if run.status in {RequirementRunStatus.COMPLETED, RequirementRunStatus.FAILED} and (
            run.result_json is None
        ):
            raise RuntimeError("requirement run is missing its result payload")
        return run

    def get_latest_requirement_run(
        self,
        *,
        project_id: str,
        document_id: str,
    ) -> RequirementRunView:
        self._require_document(project_id=project_id, document_id=document_id)
        run = self.repository.get_latest_requirement_run(
            project_id=project_id,
            document_id=document_id,
        )
        if run is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "requirement run was not found",
                retryable=False,
            )
        if run.status in {RequirementRunStatus.COMPLETED, RequirementRunStatus.FAILED} and (
            run.result_json is None
        ):
            raise RuntimeError("requirement run is missing its result payload")
        return run

    def delete_document(self, *, project_id: str, document_id: str) -> bool:
        document = self.repository.delete_document(project_id=project_id, document_id=document_id)
        if document is None:
            return False
        self._cleanup_path(Path(document.storage_path))
        self._cleanup_empty_parents(Path(document.storage_path).parent, self.config.storage_root)
        self._cleanup_path(self.config.temp_root / project_id)
        return True

    def _authorize_parser(self, execution_context: ExecutionContext) -> None:
        self._authorize_provider(
            execution_context=execution_context,
            provider_kind=ProviderKind.DOCUMENT_PARSER,
        )

    def _authorize_ocr(self, execution_context: ExecutionContext) -> None:
        self._authorize_provider(
            execution_context=execution_context,
            provider_kind=ProviderKind.OCR,
        )

    def _authorize_provider(
        self,
        *,
        execution_context: ExecutionContext,
        provider_kind: ProviderKind,
    ) -> None:
        decision = self.policy_engine.authorize_provider(
            context=execution_context,
            provider_kind=provider_kind,
        )
        if not decision.allowed:
            error_code = (
                decision.error.code.value if decision.error is not None else "POLICY_DENIED"
            )
            raise DocumentServiceError(
                ParseErrorType.POLICY_DENIED,
                error_code,
                retryable=False,
            )
        result = validate_task_security(
            config=self.runtime_security_config,
            context=execution_context,
        )
        if not result.allowed:
            codes = ",".join(violation.code.value for violation in result.violations)
            raise DocumentServiceError(
                ParseErrorType.SECURITY_CHECK_FAILED,
                codes,
                retryable=False,
            )

    def _validate_ocr_pages(self, pages: list[OcrPageText]) -> list[OcrPageText]:
        normalized_pages = sorted(pages, key=lambda page: page.page_number)
        seen_pages: set[int] = set()
        for page in normalized_pages:
            if page.page_number in seen_pages:
                raise DocumentServiceError(
                    ParseErrorType.VALIDATION_ERROR,
                    "ocr pages must not contain duplicate page numbers",
                    retryable=False,
                )
            seen_pages.add(page.page_number)
            if not page.text.strip():
                raise DocumentServiceError(
                    ParseErrorType.VALIDATION_ERROR,
                    "ocr page text must not be blank",
                    retryable=False,
                )
        return normalized_pages

    def _validate_ocr_blocks(
        self,
        *,
        document_id: str,
        task_id: str,
        blocks: list[ParsedDocumentBlock],
    ) -> None:
        seen_block_ids: set[str] = set()
        for block in blocks:
            if block.document_id != document_id:
                raise DocumentServiceError(
                    ParseErrorType.VALIDATION_ERROR,
                    "ocr block document_id does not match task document",
                    retryable=False,
                )
            if block.block_type != "ocr_text":
                raise DocumentServiceError(
                    ParseErrorType.VALIDATION_ERROR,
                    "ocr block type must be ocr_text",
                    retryable=False,
                )
            if block.metadata.get("ocr_task_id") != task_id:
                raise DocumentServiceError(
                    ParseErrorType.VALIDATION_ERROR,
                    "ocr block metadata must include the task id",
                    retryable=False,
                )
            if block.block_id in seen_block_ids:
                raise DocumentServiceError(
                    ParseErrorType.VALIDATION_ERROR,
                    "ocr block ids must be unique",
                    retryable=False,
                )
            seen_block_ids.add(block.block_id)

    def _persist_ocr_result(
        self,
        *,
        project_id: str,
        task_id: str,
        document: DocumentRecord,
        pages: list[OcrPageText],
        blocks: list[ParsedDocumentBlock],
        provider_name: str,
        provider_version: str,
        result_json: dict[str, object],
        lease_owner: str | None = None,
    ) -> OcrTaskView:
        if not pages:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr pages must not be empty",
                retryable=False,
            )
        if not blocks:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "ocr result must contain at least one text block",
                retryable=False,
            )
        self._validate_ocr_blocks(
            document_id=document.document_id,
            task_id=task_id,
            blocks=blocks,
        )
        return self.repository.replace_ocr_result(
            project_id=project_id,
            task_id=task_id,
            document_id=document.document_id,
            page_count=max(page.page_number for page in pages),
            provider_name=provider_name,
            provider_version=provider_version,
            blocks=blocks,
            tables=[],
            result_json=result_json,
            lease_owner=lease_owner,
        )

    def _validate_upload(self, upload: DocumentUploadInput) -> DocumentFileType:
        size = len(upload.content)
        if size == 0:
            raise DocumentServiceError(ParseErrorType.EMPTY_FILE, "file is empty", retryable=False)
        if size > self.config.max_file_size_bytes:
            raise DocumentServiceError(
                ParseErrorType.FILE_TOO_LARGE,
                "file exceeds the configured maximum size",
                retryable=False,
            )
        suffix = Path(upload.filename).suffix.lower()
        mime_type = upload.mime_type.lower()
        if suffix == ".pdf" and mime_type == "application/pdf":
            if not upload.content.startswith(b"%PDF-"):
                raise DocumentServiceError(
                    ParseErrorType.VALIDATION_ERROR,
                    "PDF file header is invalid",
                    retryable=False,
                )
            return DocumentFileType.PDF
        docx_mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if suffix == ".docx" and mime_type == docx_mime:
            if not upload.content.startswith(b"PK"):
                raise DocumentServiceError(
                    ParseErrorType.VALIDATION_ERROR,
                    "DOCX file header is invalid",
                    retryable=False,
                )
            return DocumentFileType.DOCX
        raise DocumentServiceError(
            ParseErrorType.UNSUPPORTED_FILE_TYPE,
            "file extension and MIME type are not supported",
            retryable=False,
        )

    def _require_document(self, *, project_id: str, document_id: str) -> DocumentRecord:
        document = self.repository.get_document(project_id=project_id, document_id=document_id)
        if document is None:
            raise DocumentServiceError(
                ParseErrorType.VALIDATION_ERROR,
                "document was not found",
                retryable=False,
            )
        return document

    def _document_storage_path(
        self,
        *,
        project_id: str,
        document_id: str,
        file_type: DocumentFileType,
    ) -> Path:
        return self.config.storage_root / project_id / document_id / f"original.{file_type.value}"

    def _cleanup_path(self, path: Path) -> None:
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()

    def _cleanup_empty_parents(self, start: Path, stop: Path) -> None:
        current = start
        stop = stop.resolve()
        while current.exists() and current.resolve() != stop:
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent

    def _build_ocr_blocks(
        self,
        *,
        document_id: str,
        task_id: str,
        pages: list[OcrPageText],
        provider_name: str,
        provider_version: str,
    ) -> list[ParsedDocumentBlock]:
        blocks: list[ParsedDocumentBlock] = []
        for page in pages:
            lines = [line.strip() for line in page.text.splitlines() if line.strip()]
            if not lines and page.text:
                lines = [page.text]
            for line_index, text in enumerate(lines):
                blocks.append(
                    ParsedDocumentBlock(
                        document_id=document_id,
                        page_number=page.page_number,
                        block_id=f"ocr_{task_id}_{page.page_number}_{line_index}",
                        block_type="ocr_text",
                        text=text,
                        bounding_box=None,
                        parser_name=provider_name,
                        parser_version=provider_version,
                        metadata={
                            "source": "ocr",
                            "ocr_task_id": task_id,
                            "page_number": page.page_number,
                            "line_index": line_index,
                        },
                    )
                )
        return blocks

    def _duration_ms(self, started_at: float) -> int:
        elapsed_ms = int((time.perf_counter() - started_at) * 1000)
        return max(0, elapsed_ms)

    def _retry_delay_seconds(self, attempt: int) -> float:
        delay = float(self.config.ocr_retry_backoff_seconds) * (2 ** max(0, attempt - 1))
        return float(min(delay, float(self.config.ocr_retry_backoff_max_seconds)))

    def _provider_name(self) -> str:
        provider = self.ocr_provider
        if provider is not None:
            provider_name = getattr(provider, "provider_name", None)
            if provider_name is not None:
                provider_name_text = str(provider_name).strip()
                if provider_name_text:
                    return provider_name_text
        return self.config.ocr_provider_name

    def _log_ocr_event(
        self,
        *,
        task_id: str,
        project_id: str,
        provider: str,
        attempt: int,
        duration_ms: int,
        result: str,
    ) -> None:
        level = logging.INFO
        if result == "retrying":
            level = logging.WARNING
        elif result == "failed":
            level = logging.ERROR
        logger.log(
            level,
            "ocr task execution",
            extra={
                "task_id": task_id,
                "project_id": project_id,
                "provider": provider,
                "attempt": attempt,
                "duration_ms": duration_ms,
                "result": result,
            },
        )
