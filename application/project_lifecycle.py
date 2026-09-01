"""Project level operations: full purge and structured export."""

from __future__ import annotations

import json
import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from domain import ExecutionContext, PolicyEngine, ProjectRecord
from domain.audit import (
    AUDIT_ACTOR_UNAUTHENTICATED,
    AuditAction,
    AuditDetail,
    AuditResult,
)
from domain.document import (
    DocumentRecord,
    OcrTaskView,
    ParsedDocumentBlock,
    ParsedTable,
    RequirementRunRecord,
    ScoringRunRecord,
)
from infrastructure.artifact_storage import ArtifactStorageProvider, StorageError
from infrastructure.audit_repository import AuditRepository, AuditWriteError
from infrastructure.document_repository import DocumentRepository
from infrastructure.project_repository import ProjectRepository

from .export_approval import ExportApprovalConfig

logger = logging.getLogger(__name__)

EXPORT_SCHEMA_VERSION = "1.0"
EXPORT_MEDIA_TYPE = "application/json"
EXPORT_FILENAME_PREFIX = "bid-agent-project"


class ProjectExportDeniedError(RuntimeError):
    """Raised when the export policy refuses to release a project artifact."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class ProjectAuditUnavailableError(RuntimeError):
    """Raised when a destructive operation cannot be recorded in the audit trail.

    A project delete is irreversible, and AGENTS.md section 11 requires it to be audited,
    so a trail that cannot be written blocks the delete instead of losing the record.
    """


@dataclass(frozen=True, slots=True)
class ProjectPurgeSummary:
    project_id: str
    documents: int
    blocks: int
    tables: int
    parse_tasks: int
    ocr_tasks: int
    requirement_runs: int
    scoring_runs: int
    technical_parameter_runs: int
    analysis_runs: int
    review_agent_runs: int
    review_suggestions: int
    requirement_items: int
    technical_parameter_items: int
    response_matrix_items: int
    response_matrix_reviews: int

    def as_payload(self) -> dict[str, int]:
        return {
            "documents": self.documents,
            "blocks": self.blocks,
            "tables": self.tables,
            "parse_tasks": self.parse_tasks,
            "ocr_tasks": self.ocr_tasks,
            "requirement_runs": self.requirement_runs,
            "scoring_runs": self.scoring_runs,
            "technical_parameter_runs": self.technical_parameter_runs,
            "analysis_runs": self.analysis_runs,
            "review_agent_runs": self.review_agent_runs,
            "review_suggestions": self.review_suggestions,
            "requirement_items": self.requirement_items,
            "technical_parameter_items": self.technical_parameter_items,
            "response_matrix_items": self.response_matrix_items,
            "response_matrix_reviews": self.response_matrix_reviews,
        }


@dataclass(frozen=True, slots=True)
class ProjectExportFile:
    filename: str
    media_type: str
    content: bytes


@dataclass(frozen=True, slots=True)
class ProjectLifecycleService:
    """Purge or export a whole project.

    Both operations are project scoped by construction: the immutable ``ExecutionContext``
    carries the project id, and every repository read and write below takes it, so no other
    project's rows or files can be reached. Both operations are audited.
    """

    project_repository: ProjectRepository
    document_repository: DocumentRepository
    audit_repository: AuditRepository
    storage_root: Path
    temp_root: Path
    policy_engine: PolicyEngine = field(default_factory=PolicyEngine)
    export_approval: ExportApprovalConfig = field(default_factory=ExportApprovalConfig)
    artifact_storage: ArtifactStorageProvider | None = None

    def delete_project(
        self,
        *,
        context: ExecutionContext,
        actor: str = AUDIT_ACTOR_UNAUTHENTICATED,
    ) -> ProjectPurgeSummary | None:
        project_id = context.project_id
        project = self.project_repository.get_project(project_id=project_id)
        if project is None:
            return None
        # The trail entry is reserved before anything is removed. If the audit store is
        # unavailable the purge never starts, so the database keeps a project that can be
        # deleted again later instead of losing data with no record of who removed it.
        try:
            event = self.audit_repository.record_event(
                project_id=project_id,
                request_id=context.request_id,
                actor=actor,
                action=AuditAction.PROJECT_DELETE,
                result=AuditResult.STARTED,
                deployment_mode=context.mode,
                data_level=context.data_level,
            )
        except AuditWriteError as exc:
            raise ProjectAuditUnavailableError(
                "project delete requires an audit record and the audit store is unavailable"
            ) from exc

        try:
            counts = self.document_repository.purge_project_data(project_id=project_id)
            self.project_repository.delete_project(project_id=project_id)
            self._remove_project_directory(self.storage_root, project_id)
            self._remove_project_directory(self.temp_root, project_id)
            self._remove_project_directory(self.storage_root.parent / "exports", project_id)
            if self.artifact_storage is not None:
                for storage_key in self.artifact_storage.list_project_objects(
                    project_id=project_id
                ):
                    self.artifact_storage.delete(storage_key=storage_key)
        except (OSError, StorageError, ValueError) as exc:
            self._settle_event(
                event_id=event.event_id,
                result=AuditResult.FAILED,
                detail={"error_type": type(exc).__name__},
            )
            raise

        summary = ProjectPurgeSummary(project_id=project_id, **counts)
        self._settle_event(
            event_id=event.event_id,
            result=AuditResult.SUCCEEDED,
            detail={f"purged_{name}": value for name, value in summary.as_payload().items()},
        )
        return summary

    def export_project(
        self,
        *,
        context: ExecutionContext,
        approval_token: str | None = None,
        actor: str = AUDIT_ACTOR_UNAUTHENTICATED,
    ) -> ProjectExportFile | None:
        project_id = context.project_id
        project = self.project_repository.get_project(project_id=project_id)
        if project is None:
            return None

        self.authorize_export(
            context=context,
            approval_token=approval_token,
            actor=actor,
        )
        export = self._build_export(project=project, project_id=project_id)
        self._record_export_event(
            context=context,
            actor=actor,
            result=AuditResult.SUCCEEDED,
            detail={
                "approval_policy": context.export_approval_policy.value,
                "approval_presented": approval_token is not None,
                "artifact_bytes": len(export.content),
                "media_type": export.media_type,
            },
        )
        return export

    def authorize_export(
        self,
        *,
        context: ExecutionContext,
        approval_token: str | None,
        actor: str,
    ) -> None:
        approved = self.export_approval.approves(approval_token)
        decision = self.policy_engine.authorize_export(context=context, approved=approved)
        if not decision.allowed:
            error = decision.error
            code = error.code.value if error is not None else "EXPORT_DENIED"
            message = error.message if error is not None else "export was denied by policy"
            # The denial is audited and nothing is serialized: a denied export must not
            # produce a partial artifact on disk or in the response.
            self._record_export_event(
                context=context,
                actor=actor,
                result=AuditResult.DENIED,
                detail={
                    "approval_policy": context.export_approval_policy.value,
                    "approval_presented": approval_token is not None,
                    "approval_configured": self.export_approval.configured,
                    "denial_code": code,
                },
            )
            raise ProjectExportDeniedError(code, message)

    def _build_export(self, *, project: ProjectRecord, project_id: str) -> ProjectExportFile:
        documents = self.document_repository.list_documents(project_id=project_id)
        document_payloads: list[dict[str, object]] = []
        block_count = 0
        table_count = 0
        for document in documents:
            blocks = self.document_repository.list_blocks(
                project_id=project_id,
                document_id=document.document_id,
            )
            tables = self.document_repository.list_tables(
                project_id=project_id,
                document_id=document.document_id,
            )
            block_count += len(blocks)
            table_count += len(tables)
            document_payloads.append(
                _document_payload(document=document, blocks=blocks, tables=tables)
            )
        ocr_tasks = [
            _ocr_task_payload(task)
            for task in self.document_repository.list_ocr_tasks(project_id=project_id)
        ]
        requirement_runs = [
            _requirement_run_payload(run)
            for run in self.document_repository.list_requirement_runs(project_id=project_id)
        ]
        scoring_runs = [
            _scoring_run_payload(run)
            for run in self.document_repository.list_scoring_runs(project_id=project_id)
        ]
        payload: dict[str, object] = {
            "schema_version": EXPORT_SCHEMA_VERSION,
            "project": _project_payload(project),
            # Soft deleted documents are tombstones without content, so they stay out of
            # the artifact; stating it here keeps the export self describing.
            "excludes_deleted_documents": True,
            "documents": document_payloads,
            "ocr_tasks": ocr_tasks,
            "requirement_runs": requirement_runs,
            "scoring_runs": scoring_runs,
            "counts": {
                "documents": len(document_payloads),
                "blocks": block_count,
                "tables": table_count,
                "ocr_tasks": len(ocr_tasks),
                "requirement_runs": len(requirement_runs),
                "scoring_runs": len(scoring_runs),
            },
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode()
        return ProjectExportFile(
            filename=f"{EXPORT_FILENAME_PREFIX}-{project_id}.json",
            media_type=EXPORT_MEDIA_TYPE,
            content=content,
        )

    def _remove_project_directory(self, root: Path, project_id: str) -> None:
        """Delete a project directory, refusing anything that escapes its root."""
        target = (root / project_id).resolve()
        if root.exists() and not target.is_relative_to(root.resolve()):
            raise ValueError("project directory must stay inside its storage root")
        if target.is_dir():
            shutil.rmtree(target)

    def _settle_event(
        self,
        *,
        event_id: str,
        result: AuditResult,
        detail: AuditDetail,
    ) -> None:
        """Write the outcome of an already reserved event.

        The purge has happened by the time this runs, so a failure here cannot be undone by
        refusing anything. It is logged with ids and the error type only, which is what
        AGENTS.md section 10 allows in logs.
        """
        try:
            self.audit_repository.complete_event(event_id=event_id, result=result, detail=detail)
        except AuditWriteError:
            logger.warning(
                "audit event outcome could not be recorded",
                extra={"audit_event_id": event_id, "audit_result": result.value},
            )

    def _record_export_event(
        self,
        *,
        context: ExecutionContext,
        actor: str,
        result: AuditResult,
        detail: AuditDetail,
    ) -> None:
        """Record an export decision.

        An export is read-only, so an unavailable audit store does not justify refusing a
        request that policy already allowed, and it must not turn a policy denial into a
        success either. Both outcomes stand and the audit gap is logged.
        """
        try:
            self.audit_repository.record_event(
                project_id=context.project_id,
                request_id=context.request_id,
                actor=actor,
                action=AuditAction.PROJECT_EXPORT,
                result=result,
                deployment_mode=context.mode,
                data_level=context.data_level,
                detail=detail,
            )
        except AuditWriteError:
            logger.warning(
                "export audit event could not be recorded",
                extra={
                    "project_id": context.project_id,
                    "request_id": context.request_id,
                    "audit_result": result.value,
                },
            )


def _project_payload(project: ProjectRecord) -> dict[str, object]:
    return {
        "project_id": project.project_id,
        "name": project.name,
        "data_level": project.data_level.value,
        "deployment_mode": project.deployment_mode.value,
        "status": project.status.value,
        "created_at": project.created_at,
        "updated_at": project.updated_at,
    }


def _document_payload(
    *,
    document: DocumentRecord,
    blocks: list[ParsedDocumentBlock],
    tables: list[ParsedTable],
) -> dict[str, object]:
    return {
        # storage_path is deliberately absent: an export must not disclose server paths.
        "document_id": document.document_id,
        "filename": document.filename,
        "mime_type": document.mime_type,
        "file_type": document.file_type.value,
        "checksum": document.checksum,
        "size_bytes": document.size_bytes,
        "status": document.status.value,
        "page_count": document.page_count,
        "parser_name": document.parser_name,
        "parser_version": document.parser_version,
        "blocks": [_block_payload(block) for block in blocks],
        "tables": [_table_payload(table) for table in tables],
    }


def _block_payload(block: ParsedDocumentBlock) -> dict[str, object]:
    return {
        "block_id": block.block_id,
        "page_number": block.page_number,
        "block_type": block.block_type,
        "text": block.text,
        "parser_name": block.parser_name,
        "parser_version": block.parser_version,
    }


def _table_payload(table: ParsedTable) -> dict[str, object]:
    return {
        "table_id": table.table_id,
        "page_number": table.page_number,
        "rows": table.rows,
    }


def _ocr_task_payload(task: OcrTaskView) -> dict[str, object]:
    return {
        # lease_owner, execution context and storage paths stay internal.
        "task_id": task.task_id,
        "document_id": task.document_id,
        "source_parse_task_id": task.source_parse_task_id,
        "status": task.status.value,
        "attempt_count": task.attempt_count,
        "error_code": task.error_code,
        "retryable": task.retryable,
        "provider_name": task.provider_name,
        "provider_version": task.provider_version,
    }


def _requirement_run_payload(run: RequirementRunRecord) -> dict[str, object]:
    return {
        "run_id": run.run_id,
        "document_id": run.document_id,
        "operation_name": run.operation_name,
        "status": run.status.value,
        "error_code": run.error_code,
        "result": run.result_json,
    }


def _scoring_run_payload(run: ScoringRunRecord) -> dict[str, object]:
    return {
        "run_id": run.run_id,
        "document_id": run.document_id,
        "requirement_run_id": run.requirement_run_id,
        "operation_name": run.operation_name,
        "status": run.status.value,
        "error_code": run.error_code,
        "result": run.result_json,
    }
