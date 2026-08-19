"""Application service for document upload, parsing, query, and deletion."""

from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from application.security_validation import RuntimeSecurityConfig, validate_task_security
from domain import ExecutionContext, PolicyEngine, ProviderKind
from domain.document import (
    DocumentFileType,
    DocumentRecord,
    DocumentStatus,
    DocumentUploadInput,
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
from providers.interfaces import DocumentParserProvider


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
        runtime_security_config: RuntimeSecurityConfig,
        config: DocumentServiceConfig,
        policy_engine: PolicyEngine | None = None,
    ) -> None:
        self.repository = repository
        self.parser_provider = parser_provider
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

        document_id = f"doc_{checksum[:16]}"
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
        self.repository.update_document_status(
            project_id=project_id,
            document_id=document.document_id,
            status=DocumentStatus.PARSING,
        )
        running = self.repository.mark_task_running(project_id=project_id, task_id=task_id)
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
        decision = self.policy_engine.authorize_provider(
            context=execution_context,
            provider_kind=ProviderKind.DOCUMENT_PARSER,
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
