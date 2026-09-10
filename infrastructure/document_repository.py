"""SQLite repository for uploaded documents and parsed blocks."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from domain.document import (
    AnalysisRunRecord,
    AnalysisRunStageRecord,
    AnalysisRunStatus,
    AnalysisRunView,
    BoundingBox,
    DocumentFileType,
    DocumentRecord,
    DocumentStatus,
    OcrTaskRecord,
    OcrTaskStatus,
    OcrTaskView,
    ParsedDocumentBlock,
    ParsedTable,
    ParsedTableCell,
    ParseErrorType,
    ParseTaskRecord,
    ParseTaskStatus,
    RequirementRunRecord,
    RequirementRunStatus,
    RequirementRunView,
    ScoringRunRecord,
    ScoringRunStatus,
    ScoringRunView,
    TechnicalParameterRunRecord,
    TechnicalParameterRunStatus,
    TechnicalParameterRunView,
)
from domain.requirements import (
    EvidenceReference,
    RequirementItemRecord,
    RequirementReviewStatus,
    ResponseMatrixItem,
    ResponseMatrixReviewRecord,
    ReviewAgentRunRecord,
    ReviewAgentRunStatus,
    ReviewAgentRunView,
    ReviewSuggestionAction,
    ReviewSuggestionReasonCode,
    ReviewSuggestionRecord,
    RuleCode,
    RuleStatus,
)
from domain.technical_parameters import TechnicalParameterItemRecord

from .migrations import SQLITE_BUSY_TIMEOUT_SECONDS, migrate_database

RUN_LEASE_SECONDS_DEFAULT = 300
RUN_MAX_ATTEMPTS_DEFAULT = 3


class ResponseMatrixVersionConflictError(RuntimeError):
    """Raised when a response matrix write loses the optimistic-lock race.

    Two reviewers can hold the same read of an item. The conditional UPDATE is fenced on
    the ``version`` the caller read, so the loser is told to re-read instead of silently
    overwriting the decision that landed first.
    """


class RunLeaseLostError(RuntimeError):
    """Raised when a worker tries to finish a run it no longer holds the lease for.

    A stale worker whose lease expired must not overwrite the state produced by the
    worker that took the run over, so the terminal UPDATE is fenced on ``lease_owner``
    and a rejected write surfaces as this error instead of silently returning the
    winner's row.
    """


def _lease_modifier(lease_seconds: int) -> str:
    if lease_seconds < 0:
        raise ValueError("lease_seconds must not be negative")
    return f"+{lease_seconds} seconds"


class DocumentRepository:
    """Small SQLite repository with project-scoped reads."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        migrate_database(db_path)

    def get_document(self, *, project_id: str, document_id: str) -> DocumentRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM documents
                WHERE project_id = ? AND document_id = ? AND status != ?
                """,
                (project_id, document_id, DocumentStatus.DELETED.value),
            ).fetchone()
        return _document_from_row(row) if row is not None else None

    def get_document_project_id(self, *, document_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT project_id FROM documents WHERE document_id = ?",
                (document_id,),
            ).fetchone()
        return str(row["project_id"]) if row is not None else None

    def get_document_by_checksum(self, *, project_id: str, checksum: str) -> DocumentRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM documents
                WHERE project_id = ? AND checksum = ? AND status != ?
                """,
                (project_id, checksum, DocumentStatus.DELETED.value),
            ).fetchone()
        return _document_from_row(row) if row is not None else None

    def list_documents(self, *, project_id: str) -> list[DocumentRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM documents
                WHERE project_id = ? AND status != ?
                ORDER BY updated_at DESC, document_id DESC
                """,
                (project_id, DocumentStatus.DELETED.value),
            ).fetchall()
        return [_document_from_row(row) for row in rows]

    def insert_document_if_absent(self, record: DocumentRecord) -> DocumentRecord:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO documents(
                    document_id,
                    project_id,
                    filename,
                    mime_type,
                    file_type,
                    storage_path,
                    checksum,
                    size_bytes,
                    status,
                    page_count,
                    parser_name,
                    parser_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, checksum) DO UPDATE SET
                    filename = excluded.filename,
                    mime_type = excluded.mime_type,
                    file_type = excluded.file_type,
                    storage_path = excluded.storage_path,
                    size_bytes = excluded.size_bytes,
                    status = excluded.status,
                    page_count = excluded.page_count,
                    parser_name = excluded.parser_name,
                    parser_version = excluded.parser_version,
                    updated_at = CURRENT_TIMESTAMP
                WHERE documents.status = ?
                """,
                (
                    record.document_id,
                    record.project_id,
                    record.filename,
                    record.mime_type,
                    record.file_type.value,
                    record.storage_path,
                    record.checksum,
                    record.size_bytes,
                    record.status.value,
                    record.page_count,
                    record.parser_name,
                    record.parser_version,
                    # A soft deleted row is a tombstone: its blocks, tables, tasks and runs are
                    # already purged, so re-uploading the same bytes must revive it instead of
                    # colliding on documents(project_id, checksum). The tombstone keeps its own
                    # document_id; live rows stay untouched so duplicate uploads remain idempotent.
                    DocumentStatus.DELETED.value,
                ),
            )
            row = connection.execute(
                """
                SELECT * FROM documents
                WHERE project_id = ? AND checksum = ? AND status != ?
                """,
                (record.project_id, record.checksum, DocumentStatus.DELETED.value),
            ).fetchone()
        if row is None:
            raise RuntimeError("document insert did not produce a readable row")
        return _document_from_row(row)

    def update_document_status(
        self,
        *,
        project_id: str,
        document_id: str,
        status: DocumentStatus,
        page_count: int | None = None,
        parser_name: str | None = None,
        parser_version: str | None = None,
    ) -> None:
        with self._connect() as connection:
            if status is DocumentStatus.PARSING:
                connection.execute(
                    "DELETE FROM document_tables WHERE document_id = ?", (document_id,)
                )
                connection.execute(
                    "DELETE FROM document_blocks WHERE document_id = ?", (document_id,)
                )
            connection.execute(
                """
                UPDATE documents
                SET status = ?,
                    page_count = COALESCE(?, page_count),
                    parser_name = COALESCE(?, parser_name),
                    parser_version = COALESCE(?, parser_version),
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND document_id = ?
                """,
                (status.value, page_count, parser_name, parser_version, project_id, document_id),
            )

    def start_parse_task(
        self,
        *,
        project_id: str,
        task_id: str,
        document_id: str,
    ) -> ParseTaskRecord:
        with self._connect() as connection:
            latest_task_row = connection.execute(
                """
                SELECT task_id
                FROM parse_tasks
                WHERE project_id = ? AND document_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (project_id, document_id),
            ).fetchone()
            if latest_task_row is None or latest_task_row["task_id"] != task_id:
                connection.execute(
                    """
                    UPDATE parse_tasks
                    SET status = ?,
                        error_type = ?,
                        error_message = ?,
                        retryable = 0,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE project_id = ? AND task_id = ? AND document_id = ?
                    """,
                    (
                        ParseTaskStatus.FAILED.value,
                        ParseErrorType.PARSER_ERROR.value,
                        "parse task was superseded by a newer task",
                        project_id,
                        task_id,
                        document_id,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM parse_tasks WHERE project_id = ? AND task_id = ?",
                    (project_id, task_id),
                ).fetchone()
                if row is None:
                    raise RuntimeError("superseded parse task not found after update")
                return _task_from_row(row)

            connection.execute("DELETE FROM document_tables WHERE document_id = ?", (document_id,))
            connection.execute("DELETE FROM document_blocks WHERE document_id = ?", (document_id,))
            connection.execute(
                """
                UPDATE documents
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND document_id = ?
                """,
                (DocumentStatus.PARSING.value, project_id, document_id),
            )
            connection.execute(
                """
                UPDATE parse_tasks
                SET status = ?,
                    attempt_count = attempt_count + 1,
                    error_type = NULL,
                    error_message = NULL,
                    retryable = 0,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND task_id = ? AND document_id = ?
                """,
                (
                    ParseTaskStatus.RUNNING.value,
                    project_id,
                    task_id,
                    document_id,
                ),
            )
            row = connection.execute(
                "SELECT * FROM parse_tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
        if row is None:
            raise RuntimeError("parse task not found after marking running")
        return _task_from_row(row)

    def insert_parse_task_if_absent(self, record: ParseTaskRecord) -> ParseTaskRecord:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO parse_tasks(
                    task_id,
                    document_id,
                    project_id,
                    status,
                    idempotency_key,
                    attempt_count,
                    error_type,
                    error_message,
                    retryable,
                    parser_name,
                    parser_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.task_id,
                    record.document_id,
                    record.project_id,
                    record.status.value,
                    record.idempotency_key,
                    record.attempt_count,
                    record.error_type.value if record.error_type is not None else None,
                    record.error_message,
                    int(record.retryable),
                    record.parser_name,
                    record.parser_version,
                ),
            )
            row = connection.execute(
                """
                SELECT * FROM parse_tasks
                WHERE document_id = ? AND idempotency_key = ?
                """,
                (record.document_id, record.idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("parse task insert did not produce a readable row")
        return _task_from_row(row)

    def get_latest_parse_task(
        self,
        *,
        project_id: str,
        document_id: str,
    ) -> ParseTaskRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM parse_tasks
                WHERE project_id = ? AND document_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (project_id, document_id),
            ).fetchone()
        return _task_from_row(row) if row is not None else None

    def insert_ocr_task_if_absent(self, record: OcrTaskRecord) -> OcrTaskRecord:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO ocr_tasks(
                    task_id,
                    document_id,
                    project_id,
                    source_parse_task_id,
                    status,
                    idempotency_key,
                    attempt_count,
                    error_code,
                    error_message,
                    retryable,
                    provider_name,
                    provider_version,
                    result_json,
                    lease_owner,
                    lease_expires_at,
                    execution_context_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.task_id,
                    record.document_id,
                    record.project_id,
                    record.source_parse_task_id,
                    record.status.value,
                    record.idempotency_key,
                    record.attempt_count,
                    record.error_code,
                    record.error_message,
                    int(record.retryable),
                    record.provider_name,
                    record.provider_version,
                    (
                        json.dumps(record.result_json, sort_keys=True)
                        if record.result_json is not None
                        else None
                    ),
                    record.lease_owner,
                    record.lease_expires_at,
                    _json_payload(record.execution_context_json),
                ),
            )
            row = connection.execute(
                """
                SELECT *
                FROM ocr_tasks
                WHERE project_id = ? AND document_id = ? AND idempotency_key = ?
                """,
                (record.project_id, record.document_id, record.idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("ocr task insert did not produce a readable row")
        return _ocr_task_from_row(row)

    def get_active_ocr_task(
        self,
        *,
        project_id: str,
        document_id: str,
    ) -> OcrTaskView | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM ocr_tasks
                WHERE project_id = ?
                  AND document_id = ?
                  AND status IN (?, ?)
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (
                    project_id,
                    document_id,
                    OcrTaskStatus.PENDING.value,
                    OcrTaskStatus.RUNNING.value,
                ),
            ).fetchone()
        return _ocr_task_view_from_row(row) if row is not None else None

    def get_ocr_task(self, *, project_id: str, task_id: str) -> OcrTaskView | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM ocr_tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
        return _ocr_task_view_from_row(row) if row is not None else None

    def get_ocr_task_project_id(self, *, task_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT project_id FROM ocr_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return row["project_id"] if row is not None else None

    def get_latest_ocr_task(
        self,
        *,
        project_id: str,
        document_id: str,
    ) -> OcrTaskView | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM ocr_tasks
                WHERE project_id = ? AND document_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (project_id, document_id),
            ).fetchone()
        return _ocr_task_view_from_row(row) if row is not None else None

    def list_ready_ocr_tasks(
        self,
        *,
        limit: int,
    ) -> list[OcrTaskView]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM ocr_tasks
                WHERE status = ?
                   OR (
                        status = ?
                        AND lease_owner IS NOT NULL
                        AND lease_expires_at IS NOT NULL
                        AND lease_expires_at <= datetime('now')
                   )
                ORDER BY created_at ASC, rowid ASC
                LIMIT ?
                """,
                (
                    OcrTaskStatus.PENDING.value,
                    OcrTaskStatus.RUNNING.value,
                    limit,
                ),
            ).fetchall()
        return [_ocr_task_view_from_row(row) for row in rows]

    def claim_ocr_task_running(
        self,
        *,
        project_id: str,
        task_id: str,
        lease_owner: str,
        lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT,
    ) -> OcrTaskView | None:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE ocr_tasks
                SET status = ?,
                    lease_owner = ?,
                    lease_expires_at = datetime('now', ?),
                    attempt_count = attempt_count + 1,
                    error_code = NULL,
                    error_message = NULL,
                    retryable = 0,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND task_id = ? AND status = ?
                """,
                (
                    OcrTaskStatus.RUNNING.value,
                    lease_owner,
                    _lease_modifier(lease_seconds),
                    project_id,
                    task_id,
                    OcrTaskStatus.PENDING.value,
                ),
            )
            if cursor.rowcount == 0:
                return None
            connection.execute(
                """
                UPDATE documents
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE project_id = (
                    SELECT project_id FROM ocr_tasks WHERE project_id = ? AND task_id = ?
                )
                  AND document_id = (
                    SELECT document_id FROM ocr_tasks WHERE project_id = ? AND task_id = ?
                )
                """,
                (
                    DocumentStatus.OCR_RUNNING.value,
                    project_id,
                    task_id,
                    project_id,
                    task_id,
                ),
            )
            row = connection.execute(
                "SELECT * FROM ocr_tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
        if row is None:
            raise RuntimeError("ocr task not found after claiming running")
        return _ocr_task_view_from_row(row)

    def takeover_ocr_task_running(
        self,
        *,
        project_id: str,
        task_id: str,
        lease_owner: str,
        lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT,
        max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT,
    ) -> OcrTaskView | None:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE ocr_tasks
                SET lease_owner = ?,
                    lease_expires_at = datetime('now', ?),
                    attempt_count = attempt_count + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND task_id = ?
                  AND status = ?
                  AND lease_owner IS NOT NULL
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= datetime('now')
                  AND attempt_count < ?
                """,
                (
                    lease_owner,
                    _lease_modifier(lease_seconds),
                    project_id,
                    task_id,
                    OcrTaskStatus.RUNNING.value,
                    max_attempts,
                ),
            )
            if cursor.rowcount == 0:
                return None
            row = connection.execute(
                "SELECT * FROM ocr_tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
        if row is None:
            raise RuntimeError("ocr task not found after taking over")
        return _ocr_task_view_from_row(row)

    def fail_ocr_task_after_exhausted_recovery(
        self,
        *,
        project_id: str,
        task_id: str,
        error_code: str,
        error_message: str,
        max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE ocr_tasks
                SET status = ?,
                    error_code = ?,
                    error_message = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND task_id = ?
                  AND status = ?
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= datetime('now')
                  AND attempt_count >= ?
                """,
                (
                    OcrTaskStatus.FAILED.value,
                    error_code,
                    error_message,
                    project_id,
                    task_id,
                    OcrTaskStatus.RUNNING.value,
                    max_attempts,
                ),
            )
        return cursor.rowcount > 0

    def get_requirement_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
    ) -> RequirementRunRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM requirement_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        return _requirement_run_from_row(row) if row is not None else None

    def replace_requirement_items(
        self,
        *,
        project_id: str,
        requirement_run_id: str,
        document_id: str,
        items: list[RequirementItemRecord],
    ) -> list[RequirementItemRecord]:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM requirement_items WHERE project_id = ? AND requirement_run_id = ?",
                (project_id, requirement_run_id),
            )
            for item in items:
                if item.project_id != project_id or item.document_id != document_id:
                    raise ValueError("requirement item ownership mismatch")
                connection.execute(
                    """INSERT INTO requirement_items
                    (requirement_id, project_id, requirement_run_id, document_id, payload_json)
                    VALUES (?, ?, ?, ?, ?)""",
                    (
                        item.requirement_id,
                        project_id,
                        requirement_run_id,
                        document_id,
                        _json_payload(item.model_dump(mode="json")),
                    ),
                )
        return items

    def list_requirement_items(
        self,
        *,
        project_id: str,
        requirement_type: str | None = None,
        review_status: str | None = None,
    ) -> list[RequirementItemRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT ri.payload_json FROM requirement_items ri
                JOIN documents d ON d.document_id = ri.document_id
                WHERE ri.project_id = ? AND d.status != ?
                ORDER BY ri.created_at, ri.requirement_id""",
                (project_id, DocumentStatus.DELETED.value),
            ).fetchall()
        items = [
            RequirementItemRecord.model_validate(json.loads(row["payload_json"])) for row in rows
        ]
        return [
            item
            for item in items
            if (requirement_type is None or item.requirement_type == requirement_type)
            and (review_status is None or item.review_status.value == review_status)
        ]

    def replace_technical_parameter_items(
        self,
        *,
        project_id: str,
        technical_parameter_run_id: str,
        document_id: str,
        items: list[TechnicalParameterItemRecord],
    ) -> list[TechnicalParameterItemRecord]:
        with self._connect() as connection:
            connection.execute(
                """
                DELETE FROM technical_parameter_items
                WHERE project_id = ? AND technical_parameter_run_id = ?
                """,
                (project_id, technical_parameter_run_id),
            )
            for item in items:
                if (
                    item.project_id != project_id
                    or item.document_id != document_id
                    or item.technical_parameter_run_id != technical_parameter_run_id
                ):
                    raise ValueError("technical parameter item ownership mismatch")
                connection.execute(
                    """INSERT INTO technical_parameter_items
                    (parameter_id, project_id, technical_parameter_run_id,
                     document_id, payload_json)
                    VALUES (?, ?, ?, ?, ?)""",
                    (
                        item.parameter_id,
                        project_id,
                        technical_parameter_run_id,
                        document_id,
                        _json_payload(item.model_dump(mode="json")),
                    ),
                )
        return items

    def list_technical_parameter_items(
        self,
        *,
        project_id: str,
    ) -> list[TechnicalParameterItemRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT tp.payload_json FROM technical_parameter_items tp
                JOIN documents d ON d.document_id = tp.document_id
                WHERE tp.project_id = ? AND d.status != ?
                ORDER BY tp.created_at, tp.parameter_id""",
                (project_id, DocumentStatus.DELETED.value),
            ).fetchall()
        return [
            TechnicalParameterItemRecord.model_validate(json.loads(row["payload_json"]))
            for row in rows
        ]

    def insert_response_matrix_item_if_absent(self, item: ResponseMatrixItem) -> ResponseMatrixItem:
        """Create a matrix row for a requirement, or return the row that already exists.

        Initialising the matrix twice must not reset an in-progress response, so the
        insert is a no-op on conflict and the stored row wins.
        """
        with self._connect() as connection:
            exists = connection.execute(
                """SELECT 1 FROM requirement_items ri
                JOIN documents d ON d.document_id = ri.document_id
                WHERE ri.project_id = ? AND ri.requirement_id = ? AND d.status != ?""",
                (item.project_id, item.requirement_id, DocumentStatus.DELETED.value),
            ).fetchone()
            if exists is None:
                raise ValueError("requirement item was not found")
            connection.execute(
                """INSERT INTO response_matrix_items
                (matrix_item_id, project_id, requirement_id, payload_json, version)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(project_id, requirement_id) DO NOTHING""",
                (
                    item.matrix_item_id,
                    item.project_id,
                    item.requirement_id,
                    _json_payload(item.model_dump(mode="json")),
                    item.version,
                ),
            )
            row = connection.execute(
                """SELECT payload_json, version FROM response_matrix_items
                WHERE project_id = ? AND requirement_id = ?""",
                (item.project_id, item.requirement_id),
            ).fetchone()
        if row is None:
            raise ValueError("response matrix item could not be created")
        return _response_matrix_item_from_row(row)

    def update_response_matrix_item(
        self, item: ResponseMatrixItem, *, expected_version: int
    ) -> ResponseMatrixItem:
        """Persist a changed item, fenced on the version the caller read."""
        next_version = expected_version + 1
        updated = item.model_copy(update={"version": next_version})
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE response_matrix_items
                SET payload_json = ?, version = ?, updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND matrix_item_id = ? AND version = ?""",
                (
                    _json_payload(updated.model_dump(mode="json")),
                    next_version,
                    item.project_id,
                    item.matrix_item_id,
                    expected_version,
                ),
            )
            if cursor.rowcount == 0:
                raise ResponseMatrixVersionConflictError(
                    "response matrix item was modified by another request"
                )
        return updated

    def insert_response_matrix_review(
        self, record: ResponseMatrixReviewRecord
    ) -> ResponseMatrixReviewRecord:
        """Append one immutable review history entry."""
        with self._connect() as connection:
            owned = connection.execute(
                """SELECT 1 FROM response_matrix_items
                WHERE project_id = ? AND matrix_item_id = ?""",
                (record.project_id, record.matrix_item_id),
            ).fetchone()
            if owned is None:
                raise ValueError("response matrix item was not found")
            connection.execute(
                """INSERT INTO response_matrix_reviews
                (review_id, project_id, matrix_item_id, previous_status, new_status,
                 reviewer_id, review_comment, request_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record.review_id,
                    record.project_id,
                    record.matrix_item_id,
                    record.previous_status.value,
                    record.new_status.value,
                    record.reviewer_id,
                    record.review_comment,
                    record.request_id,
                ),
            )
            row = connection.execute(
                "SELECT * FROM response_matrix_reviews WHERE review_id = ?",
                (record.review_id,),
            ).fetchone()
        if row is None:
            raise ValueError("review history entry could not be created")
        return _response_matrix_review_from_row(row)

    def list_response_matrix_reviews(
        self, *, project_id: str, matrix_item_id: str
    ) -> list[ResponseMatrixReviewRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM response_matrix_reviews
                WHERE project_id = ? AND matrix_item_id = ?
                ORDER BY created_at DESC, rowid DESC""",
                (project_id, matrix_item_id),
            ).fetchall()
        return [_response_matrix_review_from_row(row) for row in rows]

    def insert_review_agent_run_if_absent(
        self, record: ReviewAgentRunRecord
    ) -> ReviewAgentRunRecord:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO review_agent_runs(
                    run_id,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    status,
                    result_json,
                    error_code,
                    error_message,
                    execution_context_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.project_id,
                    record.operation_name,
                    record.idempotency_key,
                    record.request_fingerprint,
                    record.status.value,
                    _json_payload(record.result_json),
                    record.error_code,
                    record.error_message,
                    _json_payload(record.execution_context_json),
                ),
            )
            row = connection.execute(
                """
                SELECT * FROM review_agent_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (record.project_id, record.operation_name, record.idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("review agent run insert did not produce a readable row")
        return _review_agent_run_from_row(row)

    def get_review_agent_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
    ) -> ReviewAgentRunRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM review_agent_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        return _review_agent_run_from_row(row) if row is not None else None

    def get_review_agent_run_by_run_id(
        self, *, project_id: str, run_id: str
    ) -> ReviewAgentRunView | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM review_agent_runs
                WHERE project_id = ? AND run_id = ?
                """,
                (project_id, run_id),
            ).fetchone()
        return _review_agent_run_view_from_row(row) if row is not None else None

    def get_review_agent_run_project_id(self, *, run_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT project_id FROM review_agent_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return str(row["project_id"]) if row is not None else None

    def get_latest_completed_review_agent_run(
        self, *, project_id: str
    ) -> ReviewAgentRunView | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM review_agent_runs
                WHERE project_id = ? AND status = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (project_id, ReviewAgentRunStatus.COMPLETED.value),
            ).fetchone()
        return _review_agent_run_view_from_row(row) if row is not None else None

    def mark_review_agent_run_running(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> ReviewAgentRunRecord:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE review_agent_runs
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status IN (?, ?)
                """,
                (
                    ReviewAgentRunStatus.RUNNING.value,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    ReviewAgentRunStatus.PENDING.value,
                    ReviewAgentRunStatus.RUNNING.value,
                ),
            )
            row = connection.execute(
                """
                SELECT * FROM review_agent_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("review agent run not found after running update")
        return _review_agent_run_from_row(row)

    def replace_review_suggestions(
        self,
        *,
        project_id: str,
        review_agent_run_id: str,
        suggestions: list[ReviewSuggestionRecord],
    ) -> list[ReviewSuggestionRecord]:
        with self._connect() as connection:
            owned_run = connection.execute(
                "SELECT 1 FROM review_agent_runs WHERE project_id = ? AND run_id = ?",
                (project_id, review_agent_run_id),
            ).fetchone()
            if owned_run is None:
                raise ValueError("review agent run was not found")
            connection.execute(
                """
                DELETE FROM review_suggestions
                WHERE project_id = ? AND review_agent_run_id = ?
                """,
                (project_id, review_agent_run_id),
            )
            for suggestion in suggestions:
                if (
                    suggestion.project_id != project_id
                    or suggestion.review_agent_run_id != review_agent_run_id
                ):
                    raise ValueError("review suggestion ownership mismatch")
                owned_item = connection.execute(
                    """
                    SELECT 1 FROM response_matrix_items
                    WHERE project_id = ? AND matrix_item_id = ?
                    """,
                    (project_id, suggestion.matrix_item_id),
                ).fetchone()
                if owned_item is None:
                    raise ValueError("response matrix item was not found")
                connection.execute(
                    """
                    INSERT INTO review_suggestions(
                        suggestion_id,
                        review_agent_run_id,
                        project_id,
                        matrix_item_id,
                        reason_code,
                        suggested_action,
                        message,
                        evidence_refs_json,
                        validation_rule_code,
                        validation_rule_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        suggestion.suggestion_id,
                        suggestion.review_agent_run_id,
                        suggestion.project_id,
                        suggestion.matrix_item_id,
                        suggestion.reason_code.value,
                        suggestion.suggested_action.value,
                        suggestion.message,
                        _evidence_refs_payload(suggestion.evidence_refs),
                        None
                        if suggestion.validation_rule_code is None
                        else suggestion.validation_rule_code.value,
                        None
                        if suggestion.validation_rule_status is None
                        else suggestion.validation_rule_status.value,
                    ),
                )
            rows = connection.execute(
                """
                SELECT * FROM review_suggestions
                WHERE project_id = ? AND review_agent_run_id = ?
                ORDER BY created_at, suggestion_id
                """,
                (project_id, review_agent_run_id),
            ).fetchall()
        return [_review_suggestion_from_row(row) for row in rows]

    def mark_review_agent_run_completed(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        result_json: dict[str, object],
    ) -> ReviewAgentRunRecord:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE review_agent_runs
                SET status = ?,
                    result_json = ?,
                    error_code = NULL,
                    error_message = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                """,
                (
                    ReviewAgentRunStatus.COMPLETED.value,
                    _json_payload(result_json),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                ),
            )
            row = connection.execute(
                """
                SELECT * FROM review_agent_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("review agent run not found after completion")
        return _review_agent_run_from_row(row)

    def mark_review_agent_run_failed(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        error_code: str,
        error_message: str,
        result_json: dict[str, object] | None = None,
    ) -> ReviewAgentRunRecord:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE review_agent_runs
                SET status = ?,
                    result_json = ?,
                    error_code = ?,
                    error_message = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                """,
                (
                    ReviewAgentRunStatus.FAILED.value,
                    _json_payload(result_json),
                    error_code,
                    error_message,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                ),
            )
            row = connection.execute(
                """
                SELECT * FROM review_agent_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("review agent run not found after failure")
        return _review_agent_run_from_row(row)

    def list_review_suggestions(
        self, *, project_id: str, review_agent_run_id: str | None = None
    ) -> list[ReviewSuggestionRecord]:
        with self._connect() as connection:
            if review_agent_run_id is None:
                rows = connection.execute(
                    """
                    SELECT s.*
                    FROM review_suggestions s
                    JOIN review_agent_runs r ON r.run_id = s.review_agent_run_id
                    WHERE s.project_id = ?
                      AND r.project_id = ?
                      AND r.status = ?
                      AND r.run_id = (
                          SELECT run_id
                          FROM review_agent_runs
                          WHERE project_id = ? AND status = ?
                          ORDER BY created_at DESC, rowid DESC
                          LIMIT 1
                      )
                    ORDER BY s.created_at, s.suggestion_id
                    """,
                    (
                        project_id,
                        project_id,
                        ReviewAgentRunStatus.COMPLETED.value,
                        project_id,
                        ReviewAgentRunStatus.COMPLETED.value,
                    ),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT s.*
                    FROM review_suggestions s
                    JOIN review_agent_runs r ON r.run_id = s.review_agent_run_id
                    WHERE s.project_id = ?
                      AND r.project_id = ?
                      AND s.review_agent_run_id = ?
                    ORDER BY s.created_at, s.suggestion_id
                    """,
                    (project_id, project_id, review_agent_run_id),
                ).fetchall()
        return [_review_suggestion_from_row(row) for row in rows]

    def list_document_ids_by_status(self, *, project_id: str) -> tuple[frozenset[str], ...]:
        """Return (active, deleted) document ids for one project.

        The deterministic rules need to tell "document was deleted" apart from "document
        id is unknown", so both sets are read in a single pass.
        """
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT document_id, status FROM documents WHERE project_id = ?",
                (project_id,),
            ).fetchall()
        active = {
            str(row["document_id"])
            for row in rows
            if str(row["status"]) != DocumentStatus.DELETED.value
        }
        deleted = {
            str(row["document_id"])
            for row in rows
            if str(row["status"]) == DocumentStatus.DELETED.value
        }
        return frozenset(active), frozenset(deleted)

    def list_response_matrix_items(
        self,
        *,
        project_id: str,
        review_status: str | None = None,
        validation_status: str | None = None,
    ) -> list[ResponseMatrixItem]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT rm.payload_json, rm.version FROM response_matrix_items rm
                JOIN requirement_items ri ON ri.requirement_id = rm.requirement_id
                JOIN documents d ON d.document_id = ri.document_id
                WHERE rm.project_id = ? AND d.status != ?
                ORDER BY rm.created_at, rm.matrix_item_id""",
                (project_id, DocumentStatus.DELETED.value),
            ).fetchall()
        items = [_response_matrix_item_from_row(row) for row in rows]
        return [
            item
            for item in items
            if (review_status is None or item.review_status.value == review_status)
            and (validation_status is None or item.validation_status.value == validation_status)
        ]

    def get_response_matrix_item(
        self, *, project_id: str, matrix_item_id: str
    ) -> ResponseMatrixItem | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT rm.payload_json, rm.version FROM response_matrix_items rm
                JOIN requirement_items ri ON ri.requirement_id = rm.requirement_id
                JOIN documents d ON d.document_id = ri.document_id
                WHERE rm.project_id = ? AND rm.matrix_item_id = ? AND d.status != ?""",
                (project_id, matrix_item_id, DocumentStatus.DELETED.value),
            ).fetchone()
        return _response_matrix_item_from_row(row) if row is not None else None

    def get_response_matrix_item_project_id(self, *, matrix_item_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT project_id FROM response_matrix_items WHERE matrix_item_id = ?",
                (matrix_item_id,),
            ).fetchone()
        return None if row is None else str(row["project_id"])

    def get_requirement_run_project_id(self, *, run_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT project_id FROM requirement_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return None if row is None else str(row["project_id"])

    def get_requirement_run_by_run_id(
        self,
        *,
        project_id: str,
        run_id: str,
    ) -> RequirementRunView | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT r.*
                FROM requirement_runs r
                JOIN documents d ON d.document_id = r.document_id
                WHERE d.project_id = ? AND r.project_id = ? AND r.run_id = ? AND d.status != ?
                """,
                (project_id, project_id, run_id, DocumentStatus.DELETED.value),
            ).fetchone()
        return _requirement_run_view_from_row(row) if row is not None else None

    def get_latest_requirement_run(
        self,
        *,
        project_id: str,
        document_id: str,
    ) -> RequirementRunView | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT r.*
                FROM requirement_runs r
                JOIN documents d ON d.document_id = r.document_id
                WHERE d.project_id = ? AND r.project_id = ? AND r.document_id = ? AND d.status != ?
                ORDER BY r.created_at DESC, COALESCE(r.created_sequence, r.rowid) DESC
                LIMIT 1
                """,
                (project_id, project_id, document_id, DocumentStatus.DELETED.value),
            ).fetchone()
        return _requirement_run_view_from_row(row) if row is not None else None

    def insert_requirement_run_if_absent(
        self,
        record: RequirementRunRecord,
    ) -> RequirementRunRecord:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO requirement_runs(
                    run_id,
                    document_id,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    status,
                    result_json,
                    error_code,
                    error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.document_id,
                    record.project_id,
                    record.operation_name,
                    record.idempotency_key,
                    record.request_fingerprint,
                    record.status.value,
                    _json_payload(record.result_json),
                    record.error_code,
                    record.error_message,
                ),
            )
            connection.execute(
                """
                UPDATE requirement_runs
                SET created_sequence = rowid
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND created_sequence IS NULL
                """,
                (record.project_id, record.operation_name, record.idempotency_key),
            )
            row = connection.execute(
                """
                SELECT * FROM requirement_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (record.project_id, record.operation_name, record.idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("requirement run insert did not produce a readable row")
        return _requirement_run_from_row(row)

    def claim_requirement_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        lease_owner: str,
        lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE requirement_runs
                SET status = ?,
                    lease_owner = ?,
                    lease_expires_at = datetime('now', ?),
                    attempt_count = attempt_count + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                """,
                (
                    RequirementRunStatus.RUNNING.value,
                    lease_owner,
                    _lease_modifier(lease_seconds),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    RequirementRunStatus.PENDING.value,
                ),
            )
        return cursor.rowcount > 0

    def takeover_requirement_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        lease_owner: str,
        lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT,
        max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT,
    ) -> bool:
        """Atomically take over a RUNNING run whose lease expired.

        The whole decision lives in one conditional UPDATE, so with N concurrent
        workers only the one that observes the pre-takeover lease wins.
        """
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE requirement_runs
                SET lease_owner = ?,
                    lease_expires_at = datetime('now', ?),
                    attempt_count = attempt_count + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner IS NOT NULL
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= datetime('now')
                  AND attempt_count < ?
                """,
                (
                    lease_owner,
                    _lease_modifier(lease_seconds),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    RequirementRunStatus.RUNNING.value,
                    max_attempts,
                ),
            )
        return cursor.rowcount > 0

    def fail_requirement_run_after_exhausted_recovery(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        error_code: str,
        error_message: str,
        result_json: dict[str, object] | None = None,
        max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT,
    ) -> bool:
        """Move an expired RUNNING run with no retries left to a stable FAILED state."""
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE requirement_runs
                SET status = ?,
                    result_json = ?,
                    error_code = ?,
                    error_message = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= datetime('now')
                  AND attempt_count >= ?
                """,
                (
                    RequirementRunStatus.FAILED.value,
                    _json_payload(result_json),
                    error_code,
                    error_message,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    RequirementRunStatus.RUNNING.value,
                    max_attempts,
                ),
            )
        return cursor.rowcount > 0

    def mark_requirement_run_completed(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        result_json: dict[str, object],
        lease_owner: str,
    ) -> RequirementRunRecord:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE requirement_runs
                SET status = ?,
                    result_json = ?,
                    error_code = NULL,
                    error_message = NULL,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner = ?
                """,
                (
                    RequirementRunStatus.COMPLETED.value,
                    _json_payload(result_json),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    RequirementRunStatus.RUNNING.value,
                    lease_owner,
                ),
            )
            if cursor.rowcount == 0:
                raise RunLeaseLostError("requirement run lease is no longer held")
            row = connection.execute(
                """
                SELECT * FROM requirement_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("requirement run not found after completion")
        return _requirement_run_from_row(row)

    def mark_requirement_run_failed(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        error_code: str,
        error_message: str,
        lease_owner: str,
        result_json: dict[str, object] | None = None,
    ) -> RequirementRunRecord:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE requirement_runs
                SET status = ?,
                    result_json = ?,
                    error_code = ?,
                    error_message = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner = ?
                """,
                (
                    RequirementRunStatus.FAILED.value,
                    _json_payload(result_json),
                    error_code,
                    error_message,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    RequirementRunStatus.RUNNING.value,
                    lease_owner,
                ),
            )
            if cursor.rowcount == 0:
                raise RunLeaseLostError("requirement run lease is no longer held")
            row = connection.execute(
                """
                SELECT * FROM requirement_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("requirement run not found after failure")
        return _requirement_run_from_row(row)

    def get_technical_parameter_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
    ) -> TechnicalParameterRunRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM technical_parameter_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        return _technical_parameter_run_from_row(row) if row is not None else None

    def get_technical_parameter_run_by_run_id(
        self,
        *,
        project_id: str,
        run_id: str,
    ) -> TechnicalParameterRunView | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT t.*
                FROM technical_parameter_runs t
                JOIN documents d ON d.document_id = t.document_id
                WHERE d.project_id = ? AND t.project_id = ? AND t.run_id = ? AND d.status != ?
                """,
                (project_id, project_id, run_id, DocumentStatus.DELETED.value),
            ).fetchone()
        return _technical_parameter_run_view_from_row(row) if row is not None else None

    def get_technical_parameter_run_project_id(self, *, run_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT t.project_id
                FROM technical_parameter_runs t
                JOIN documents d ON d.document_id = t.document_id
                WHERE t.run_id = ? AND d.status != ?
                """,
                (run_id, DocumentStatus.DELETED.value),
            ).fetchone()
        return str(row["project_id"]) if row is not None else None

    def get_latest_technical_parameter_run(
        self,
        *,
        project_id: str,
        document_id: str,
    ) -> TechnicalParameterRunView | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT t.*
                FROM technical_parameter_runs t
                JOIN documents d ON d.document_id = t.document_id
                WHERE d.project_id = ? AND t.project_id = ? AND t.document_id = ? AND d.status != ?
                ORDER BY t.created_at DESC, COALESCE(t.created_sequence, t.rowid) DESC
                LIMIT 1
                """,
                (project_id, project_id, document_id, DocumentStatus.DELETED.value),
            ).fetchone()
        return _technical_parameter_run_view_from_row(row) if row is not None else None

    def insert_technical_parameter_run_if_absent(
        self,
        record: TechnicalParameterRunRecord,
    ) -> TechnicalParameterRunRecord:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO technical_parameter_runs(
                    run_id,
                    document_id,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    status,
                    result_json,
                    error_code,
                    error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.document_id,
                    record.project_id,
                    record.operation_name,
                    record.idempotency_key,
                    record.request_fingerprint,
                    record.status.value,
                    _json_payload(record.result_json),
                    record.error_code,
                    record.error_message,
                ),
            )
            connection.execute(
                """
                UPDATE technical_parameter_runs
                SET created_sequence = rowid
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND created_sequence IS NULL
                """,
                (record.project_id, record.operation_name, record.idempotency_key),
            )
            row = connection.execute(
                """
                SELECT * FROM technical_parameter_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (record.project_id, record.operation_name, record.idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("technical parameter run insert did not produce a readable row")
        return _technical_parameter_run_from_row(row)

    def claim_technical_parameter_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        lease_owner: str,
        lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE technical_parameter_runs
                SET status = ?,
                    lease_owner = ?,
                    lease_expires_at = datetime('now', ?),
                    attempt_count = attempt_count + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                """,
                (
                    TechnicalParameterRunStatus.RUNNING.value,
                    lease_owner,
                    _lease_modifier(lease_seconds),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    TechnicalParameterRunStatus.PENDING.value,
                ),
            )
        return cursor.rowcount > 0

    def takeover_technical_parameter_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        lease_owner: str,
        lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT,
        max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE technical_parameter_runs
                SET lease_owner = ?,
                    lease_expires_at = datetime('now', ?),
                    attempt_count = attempt_count + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner IS NOT NULL
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= datetime('now')
                  AND attempt_count < ?
                """,
                (
                    lease_owner,
                    _lease_modifier(lease_seconds),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    TechnicalParameterRunStatus.RUNNING.value,
                    max_attempts,
                ),
            )
        return cursor.rowcount > 0

    def fail_technical_parameter_run_after_exhausted_recovery(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        error_code: str,
        error_message: str,
        result_json: dict[str, object] | None = None,
        max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE technical_parameter_runs
                SET status = ?,
                    result_json = ?,
                    error_code = ?,
                    error_message = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= datetime('now')
                  AND attempt_count >= ?
                """,
                (
                    TechnicalParameterRunStatus.FAILED.value,
                    _json_payload(result_json),
                    error_code,
                    error_message,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    TechnicalParameterRunStatus.RUNNING.value,
                    max_attempts,
                ),
            )
        return cursor.rowcount > 0

    def mark_technical_parameter_run_completed(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        result_json: dict[str, object],
        lease_owner: str,
    ) -> TechnicalParameterRunRecord:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE technical_parameter_runs
                SET status = ?,
                    result_json = ?,
                    error_code = NULL,
                    error_message = NULL,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner = ?
                """,
                (
                    TechnicalParameterRunStatus.COMPLETED.value,
                    _json_payload(result_json),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    TechnicalParameterRunStatus.RUNNING.value,
                    lease_owner,
                ),
            )
            if cursor.rowcount == 0:
                raise RunLeaseLostError("technical parameter run lease is no longer held")
            row = connection.execute(
                """
                SELECT * FROM technical_parameter_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("technical parameter run not found after completion")
        return _technical_parameter_run_from_row(row)

    def mark_technical_parameter_run_failed(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        error_code: str,
        error_message: str,
        lease_owner: str,
        result_json: dict[str, object] | None = None,
    ) -> TechnicalParameterRunRecord:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE technical_parameter_runs
                SET status = ?,
                    result_json = ?,
                    error_code = ?,
                    error_message = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner = ?
                """,
                (
                    TechnicalParameterRunStatus.FAILED.value,
                    _json_payload(result_json),
                    error_code,
                    error_message,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    TechnicalParameterRunStatus.RUNNING.value,
                    lease_owner,
                ),
            )
            if cursor.rowcount == 0:
                raise RunLeaseLostError("technical parameter run lease is no longer held")
            row = connection.execute(
                """
                SELECT * FROM technical_parameter_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("technical parameter run not found after failure")
        return _technical_parameter_run_from_row(row)

    def get_analysis_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
    ) -> AnalysisRunRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM analysis_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        return _analysis_run_from_row(row) if row is not None else None

    def get_analysis_run_by_run_id(
        self,
        *,
        project_id: str,
        run_id: str,
    ) -> AnalysisRunView | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT a.*
                FROM analysis_runs a
                JOIN documents d ON d.document_id = a.document_id
                WHERE d.project_id = ? AND a.project_id = ? AND a.run_id = ? AND d.status != ?
                """,
                (project_id, project_id, run_id, DocumentStatus.DELETED.value),
            ).fetchone()
        return _analysis_run_view_from_row(row) if row is not None else None

    def get_analysis_run_project_id(self, *, run_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT a.project_id
                FROM analysis_runs a
                JOIN documents d ON d.document_id = a.document_id
                WHERE a.run_id = ? AND d.status != ?
                """,
                (run_id, DocumentStatus.DELETED.value),
            ).fetchone()
        return str(row["project_id"]) if row is not None else None

    def insert_analysis_run_if_absent(self, record: AnalysisRunRecord) -> AnalysisRunRecord:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO analysis_runs(
                    run_id,
                    document_id,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    status,
                    stages_json,
                    result_json,
                    error_code,
                    error_message,
                    execution_context_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.document_id,
                    record.project_id,
                    record.operation_name,
                    record.idempotency_key,
                    record.request_fingerprint,
                    record.status.value,
                    _analysis_stages_payload(record.stages),
                    _json_payload(record.result_json),
                    record.error_code,
                    record.error_message,
                    _json_payload(record.execution_context_json),
                ),
            )
            connection.execute(
                """
                UPDATE analysis_runs
                SET created_sequence = rowid
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND created_sequence IS NULL
                """,
                (record.project_id, record.operation_name, record.idempotency_key),
            )
            row = connection.execute(
                """
                SELECT * FROM analysis_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (record.project_id, record.operation_name, record.idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("analysis run insert did not produce a readable row")
        return _analysis_run_from_row(row)

    def claim_analysis_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        lease_owner: str,
        lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE analysis_runs
                SET status = ?,
                    lease_owner = ?,
                    lease_expires_at = datetime('now', ?),
                    attempt_count = attempt_count + 1,
                    error_code = NULL,
                    error_message = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status IN (?, ?)
                """,
                (
                    AnalysisRunStatus.RUNNING.value,
                    lease_owner,
                    _lease_modifier(lease_seconds),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    AnalysisRunStatus.PENDING.value,
                    AnalysisRunStatus.FAILED.value,
                ),
            )
        return cursor.rowcount > 0

    def takeover_analysis_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        lease_owner: str,
        lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT,
        max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE analysis_runs
                SET lease_owner = ?,
                    lease_expires_at = datetime('now', ?),
                    attempt_count = attempt_count + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner IS NOT NULL
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= datetime('now')
                  AND attempt_count < ?
                """,
                (
                    lease_owner,
                    _lease_modifier(lease_seconds),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    AnalysisRunStatus.RUNNING.value,
                    max_attempts,
                ),
            )
        return cursor.rowcount > 0

    def update_analysis_run_stages(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        lease_owner: str,
        stages: list[AnalysisRunStageRecord],
    ) -> AnalysisRunRecord:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE analysis_runs
                SET stages_json = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner = ?
                """,
                (
                    _analysis_stages_payload(stages),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    AnalysisRunStatus.RUNNING.value,
                    lease_owner,
                ),
            )
            if cursor.rowcount == 0:
                raise RunLeaseLostError("analysis run lease is no longer held")
            row = connection.execute(
                """
                SELECT * FROM analysis_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("analysis run not found after stage update")
        return _analysis_run_from_row(row)

    def mark_analysis_run_completed(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        stages: list[AnalysisRunStageRecord],
        result_json: dict[str, object],
        lease_owner: str,
    ) -> AnalysisRunRecord:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE analysis_runs
                SET status = ?,
                    stages_json = ?,
                    result_json = ?,
                    error_code = NULL,
                    error_message = NULL,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner = ?
                """,
                (
                    AnalysisRunStatus.COMPLETED.value,
                    _analysis_stages_payload(stages),
                    _json_payload(result_json),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    AnalysisRunStatus.RUNNING.value,
                    lease_owner,
                ),
            )
            if cursor.rowcount == 0:
                raise RunLeaseLostError("analysis run lease is no longer held")
            row = connection.execute(
                """
                SELECT * FROM analysis_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("analysis run not found after completion")
        return _analysis_run_from_row(row)

    def mark_analysis_run_failed(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        stages: list[AnalysisRunStageRecord],
        error_code: str,
        error_message: str,
        lease_owner: str,
        result_json: dict[str, object] | None = None,
    ) -> AnalysisRunRecord:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE analysis_runs
                SET status = ?,
                    stages_json = ?,
                    result_json = ?,
                    error_code = ?,
                    error_message = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner = ?
                """,
                (
                    AnalysisRunStatus.FAILED.value,
                    _analysis_stages_payload(stages),
                    _json_payload(result_json),
                    error_code,
                    error_message,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    AnalysisRunStatus.RUNNING.value,
                    lease_owner,
                ),
            )
            if cursor.rowcount == 0:
                raise RunLeaseLostError("analysis run lease is no longer held")
            row = connection.execute(
                """
                SELECT * FROM analysis_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("analysis run not found after failure")
        return _analysis_run_from_row(row)

    def fail_analysis_run_after_exhausted_recovery(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        stages: list[AnalysisRunStageRecord],
        error_code: str,
        error_message: str,
        result_json: dict[str, object] | None = None,
        max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE analysis_runs
                SET status = ?,
                    stages_json = ?,
                    result_json = ?,
                    error_code = ?,
                    error_message = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= datetime('now')
                  AND attempt_count >= ?
                """,
                (
                    AnalysisRunStatus.FAILED.value,
                    _analysis_stages_payload(stages),
                    _json_payload(result_json),
                    error_code,
                    error_message,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    AnalysisRunStatus.RUNNING.value,
                    max_attempts,
                ),
            )
        return cursor.rowcount > 0

    def get_scoring_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
    ) -> ScoringRunRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM scoring_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        return _scoring_run_from_row(row) if row is not None else None

    def get_scoring_run_by_run_id(
        self,
        *,
        project_id: str,
        run_id: str,
    ) -> ScoringRunView | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT s.*
                FROM scoring_runs s
                JOIN documents d ON d.document_id = s.document_id
                WHERE d.project_id = ? AND s.project_id = ? AND s.run_id = ? AND d.status != ?
                """,
                (project_id, project_id, run_id, DocumentStatus.DELETED.value),
            ).fetchone()
        return _scoring_run_view_from_row(row) if row is not None else None

    def get_scoring_run_project_id(self, *, run_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT s.project_id
                FROM scoring_runs s
                JOIN documents d ON d.document_id = s.document_id
                WHERE s.run_id = ? AND d.status != ?
                """,
                (run_id, DocumentStatus.DELETED.value),
            ).fetchone()
        return str(row["project_id"]) if row is not None else None

    def get_latest_scoring_run_for_requirement(
        self,
        *,
        project_id: str,
        requirement_run_id: str,
    ) -> ScoringRunView | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT s.*
                FROM scoring_runs s
                JOIN documents d ON d.document_id = s.document_id
                WHERE d.project_id = ?
                  AND s.project_id = ?
                  AND s.requirement_run_id = ?
                  AND d.status != ?
                ORDER BY s.created_at DESC, COALESCE(s.created_sequence, s.rowid) DESC
                LIMIT 1
                """,
                (project_id, project_id, requirement_run_id, DocumentStatus.DELETED.value),
            ).fetchone()
        return _scoring_run_view_from_row(row) if row is not None else None

    def insert_scoring_run_if_absent(self, record: ScoringRunRecord) -> ScoringRunRecord:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO scoring_runs(
                    run_id,
                    requirement_run_id,
                    document_id,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    status,
                    result_json,
                    error_code,
                    error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.requirement_run_id,
                    record.document_id,
                    record.project_id,
                    record.operation_name,
                    record.idempotency_key,
                    record.request_fingerprint,
                    record.status.value,
                    _json_payload(record.result_json),
                    record.error_code,
                    record.error_message,
                ),
            )
            connection.execute(
                """
                UPDATE scoring_runs
                SET created_sequence = rowid
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND created_sequence IS NULL
                """,
                (record.project_id, record.operation_name, record.idempotency_key),
            )
            row = connection.execute(
                """
                SELECT * FROM scoring_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (record.project_id, record.operation_name, record.idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("scoring run insert did not produce a readable row")
        return _scoring_run_from_row(row)

    def claim_scoring_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        lease_owner: str,
        lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE scoring_runs
                SET status = ?,
                    lease_owner = ?,
                    lease_expires_at = datetime('now', ?),
                    attempt_count = attempt_count + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                """,
                (
                    ScoringRunStatus.RUNNING.value,
                    lease_owner,
                    _lease_modifier(lease_seconds),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    ScoringRunStatus.PENDING.value,
                ),
            )
        return cursor.rowcount > 0

    def takeover_scoring_run(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        lease_owner: str,
        lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT,
        max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT,
    ) -> bool:
        """Atomically take over a RUNNING run whose lease expired."""
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE scoring_runs
                SET lease_owner = ?,
                    lease_expires_at = datetime('now', ?),
                    attempt_count = attempt_count + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner IS NOT NULL
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= datetime('now')
                  AND attempt_count < ?
                """,
                (
                    lease_owner,
                    _lease_modifier(lease_seconds),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    ScoringRunStatus.RUNNING.value,
                    max_attempts,
                ),
            )
        return cursor.rowcount > 0

    def fail_scoring_run_after_exhausted_recovery(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        error_code: str,
        error_message: str,
        result_json: dict[str, object] | None = None,
        max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT,
    ) -> bool:
        """Move an expired RUNNING run with no retries left to a stable FAILED state."""
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE scoring_runs
                SET status = ?,
                    result_json = ?,
                    error_code = ?,
                    error_message = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= datetime('now')
                  AND attempt_count >= ?
                """,
                (
                    ScoringRunStatus.FAILED.value,
                    _json_payload(result_json),
                    error_code,
                    error_message,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    ScoringRunStatus.RUNNING.value,
                    max_attempts,
                ),
            )
        return cursor.rowcount > 0

    def mark_scoring_run_completed(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        result_json: dict[str, object],
        lease_owner: str,
    ) -> ScoringRunRecord:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE scoring_runs
                SET status = ?,
                    result_json = ?,
                    error_code = NULL,
                    error_message = NULL,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner = ?
                """,
                (
                    ScoringRunStatus.COMPLETED.value,
                    _json_payload(result_json),
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    ScoringRunStatus.RUNNING.value,
                    lease_owner,
                ),
            )
            if cursor.rowcount == 0:
                raise RunLeaseLostError("scoring run lease is no longer held")
            row = connection.execute(
                """
                SELECT * FROM scoring_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("scoring run not found after completion")
        return _scoring_run_from_row(row)

    def mark_scoring_run_failed(
        self,
        *,
        project_id: str,
        operation_name: str,
        idempotency_key: str,
        request_fingerprint: str,
        error_code: str,
        error_message: str,
        lease_owner: str,
        result_json: dict[str, object] | None = None,
    ) -> ScoringRunRecord:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE scoring_runs
                SET status = ?,
                    result_json = ?,
                    error_code = ?,
                    error_message = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ?
                  AND operation_name = ?
                  AND idempotency_key = ?
                  AND request_fingerprint = ?
                  AND status = ?
                  AND lease_owner = ?
                """,
                (
                    ScoringRunStatus.FAILED.value,
                    _json_payload(result_json),
                    error_code,
                    error_message,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    ScoringRunStatus.RUNNING.value,
                    lease_owner,
                ),
            )
            if cursor.rowcount == 0:
                raise RunLeaseLostError("scoring run lease is no longer held")
            row = connection.execute(
                """
                SELECT * FROM scoring_runs
                WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
                """,
                (project_id, operation_name, idempotency_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("scoring run not found after failure")
        return _scoring_run_from_row(row)

    def get_parse_task(self, *, project_id: str, task_id: str) -> ParseTaskRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM parse_tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
        return _task_from_row(row) if row is not None else None

    def mark_task_running(self, *, project_id: str, task_id: str) -> ParseTaskRecord:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE parse_tasks
                SET status = ?,
                    attempt_count = attempt_count + 1,
                    error_type = NULL,
                    error_message = NULL,
                    retryable = 0,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND task_id = ?
                """,
                (ParseTaskStatus.RUNNING.value, project_id, task_id),
            )
            row = connection.execute(
                "SELECT * FROM parse_tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
        if row is None:
            raise RuntimeError("parse task not found after marking running")
        return _task_from_row(row)

    def mark_task_failed(
        self,
        *,
        project_id: str,
        task_id: str,
        document_id: str,
        error_type: ParseErrorType,
        error_message: str,
        retryable: bool,
    ) -> ParseTaskRecord:
        with self._connect() as connection:
            latest_task_row = connection.execute(
                """
                SELECT task_id
                FROM parse_tasks
                WHERE project_id = ? AND document_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (project_id, document_id),
            ).fetchone()
            if latest_task_row is not None and latest_task_row["task_id"] != task_id:
                connection.execute(
                    """
                    UPDATE parse_tasks
                    SET status = ?,
                        error_type = ?,
                        error_message = ?,
                        retryable = 0,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE project_id = ? AND task_id = ? AND document_id = ?
                    """,
                    (
                        ParseTaskStatus.FAILED.value,
                        ParseErrorType.PARSER_ERROR.value,
                        "parse task was superseded by a newer task",
                        project_id,
                        task_id,
                        document_id,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM parse_tasks WHERE project_id = ? AND task_id = ?",
                    (project_id, task_id),
                ).fetchone()
                if row is None:
                    raise RuntimeError("superseded parse task not found after update")
                return _task_from_row(row)
            document_status = (
                DocumentStatus.OCR_REQUIRED.value
                if error_type is ParseErrorType.OCR_REQUIRED
                else DocumentStatus.FAILED.value
            )
            connection.execute("DELETE FROM document_tables WHERE document_id = ?", (document_id,))
            connection.execute("DELETE FROM document_blocks WHERE document_id = ?", (document_id,))
            connection.execute(
                """
                UPDATE parse_tasks
                SET status = ?,
                    error_type = ?,
                    error_message = ?,
                    retryable = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND task_id = ?
                """,
                (
                    ParseTaskStatus.FAILED.value,
                    error_type.value,
                    error_message,
                    int(retryable),
                    project_id,
                    task_id,
                ),
            )
            connection.execute(
                """
                UPDATE documents
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND document_id = ?
                """,
                (document_status, project_id, document_id),
            )
            row = connection.execute(
                "SELECT * FROM parse_tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
        if row is None:
            raise RuntimeError("parse task not found after marking failed")
        return _task_from_row(row)

    def reset_ocr_task_for_retry(self, *, project_id: str, task_id: str) -> OcrTaskView:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE ocr_tasks
                SET status = ?,
                    error_code = NULL,
                    error_message = NULL,
                    retryable = 0,
                    provider_name = NULL,
                    provider_version = NULL,
                    result_json = NULL,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND task_id = ? AND status = ?
                """,
                (
                    OcrTaskStatus.PENDING.value,
                    project_id,
                    task_id,
                    OcrTaskStatus.FAILED.value,
                ),
            )
            connection.execute(
                """
                UPDATE documents
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE project_id = (
                    SELECT project_id FROM ocr_tasks WHERE project_id = ? AND task_id = ?
                )
                  AND document_id = (
                    SELECT document_id FROM ocr_tasks WHERE project_id = ? AND task_id = ?
                )
                """,
                (
                    DocumentStatus.OCR_PENDING.value,
                    project_id,
                    task_id,
                    project_id,
                    task_id,
                ),
            )
            row = connection.execute(
                "SELECT * FROM ocr_tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
        if row is None:
            raise RuntimeError("ocr task not found after resetting for retry")
        return _ocr_task_view_from_row(row)

    def mark_ocr_task_failed(
        self,
        *,
        project_id: str,
        task_id: str,
        error_code: str,
        error_message: str,
        retryable: bool,
        lease_owner: str | None = None,
    ) -> OcrTaskView:
        with self._connect() as connection:
            if lease_owner is None:
                connection.execute(
                    """
                    UPDATE ocr_tasks
                    SET status = ?,
                        error_code = ?,
                        error_message = ?,
                        retryable = ?,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE project_id = ? AND task_id = ?
                    """,
                    (
                        OcrTaskStatus.FAILED.value,
                        error_code,
                        error_message,
                        int(retryable),
                        project_id,
                        task_id,
                    ),
                )
            else:
                cursor = connection.execute(
                    """
                    UPDATE ocr_tasks
                    SET status = ?,
                        error_code = ?,
                        error_message = ?,
                        retryable = ?,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE project_id = ? AND task_id = ? AND lease_owner = ?
                    """,
                    (
                        OcrTaskStatus.FAILED.value,
                        error_code,
                        error_message,
                        int(retryable),
                        project_id,
                        task_id,
                        lease_owner,
                    ),
                )
                if cursor.rowcount == 0:
                    raise RunLeaseLostError("ocr task lease is no longer held")
            connection.execute(
                """
                UPDATE documents
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE project_id = (
                    SELECT project_id FROM ocr_tasks WHERE project_id = ? AND task_id = ?
                )
                  AND document_id = (
                    SELECT document_id FROM ocr_tasks WHERE project_id = ? AND task_id = ?
                )
                """,
                (
                    DocumentStatus.FAILED.value,
                    project_id,
                    task_id,
                    project_id,
                    task_id,
                ),
            )
            row = connection.execute(
                "SELECT * FROM ocr_tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
        if row is None:
            raise RuntimeError("ocr task not found after marking failed")
        return _ocr_task_view_from_row(row)

    def replace_ocr_result(
        self,
        *,
        project_id: str,
        task_id: str,
        document_id: str,
        page_count: int,
        provider_name: str,
        provider_version: str,
        blocks: list[ParsedDocumentBlock],
        tables: list[ParsedTable],
        result_json: dict[str, object],
        lease_owner: str | None = None,
    ) -> OcrTaskView:
        with self._connect() as connection:
            source_parse_task_row = connection.execute(
                """
                SELECT source_parse_task_id
                FROM ocr_tasks
                WHERE project_id = ? AND task_id = ?
                """,
                (project_id, task_id),
            ).fetchone()
            if source_parse_task_row is None:
                raise RuntimeError("ocr task not found before saving ocr result")
            source_parse_task_id = str(source_parse_task_row["source_parse_task_id"])
            connection.execute("DELETE FROM document_tables WHERE document_id = ?", (document_id,))
            connection.execute("DELETE FROM document_blocks WHERE document_id = ?", (document_id,))
            for block in blocks:
                connection.execute(
                    """
                    INSERT INTO document_blocks(
                        document_id,
                        page_number,
                        block_id,
                        block_type,
                        text,
                        bounding_box_json,
                        parser_name,
                        parser_version,
                        metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        block.document_id,
                        block.page_number,
                        block.block_id,
                        block.block_type,
                        block.text,
                        _model_json(block.bounding_box),
                        block.parser_name,
                        block.parser_version,
                        json.dumps(block.metadata, sort_keys=True),
                    ),
                )
            for table in tables:
                connection.execute(
                    """
                    INSERT INTO document_tables(
                        document_id,
                        table_id,
                        page_number,
                        rows_json,
                        cells_json,
                        bounding_box_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        document_id,
                        table.table_id,
                        table.page_number,
                        json.dumps(table.rows, sort_keys=True),
                        json.dumps(
                            [cell.model_dump(mode="json") for cell in table.cells],
                            sort_keys=True,
                        ),
                        _model_json(table.bounding_box),
                    ),
                )
            connection.execute(
                """
                UPDATE documents
                SET status = ?,
                    page_count = ?,
                    parser_name = ?,
                    parser_version = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND document_id = ?
                """,
                (
                    DocumentStatus.PARSED.value,
                    page_count,
                    provider_name,
                    provider_version,
                    project_id,
                    document_id,
                ),
            )
            connection.execute(
                """
                UPDATE parse_tasks
                SET status = ?,
                    error_type = NULL,
                    error_message = NULL,
                    retryable = 0,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND task_id = ?
                """,
                (
                    ParseTaskStatus.SUCCEEDED.value,
                    project_id,
                    source_parse_task_id,
                ),
            )
            if lease_owner is None:
                connection.execute(
                    """
                    UPDATE ocr_tasks
                    SET status = ?,
                        error_code = NULL,
                        error_message = NULL,
                        retryable = 0,
                        provider_name = ?,
                        provider_version = ?,
                        result_json = ?,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE project_id = ? AND task_id = ?
                    """,
                    (
                        OcrTaskStatus.SUCCEEDED.value,
                        provider_name,
                        provider_version,
                        json.dumps(result_json, sort_keys=True),
                        project_id,
                        task_id,
                    ),
                )
            else:
                cursor = connection.execute(
                    """
                    UPDATE ocr_tasks
                    SET status = ?,
                        error_code = NULL,
                        error_message = NULL,
                        retryable = 0,
                        provider_name = ?,
                        provider_version = ?,
                        result_json = ?,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE project_id = ? AND task_id = ? AND lease_owner = ?
                    """,
                    (
                        OcrTaskStatus.SUCCEEDED.value,
                        provider_name,
                        provider_version,
                        json.dumps(result_json, sort_keys=True),
                        project_id,
                        task_id,
                        lease_owner,
                    ),
                )
                if cursor.rowcount == 0:
                    raise RunLeaseLostError("ocr task lease is no longer held")
            row = connection.execute(
                "SELECT * FROM ocr_tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
        if row is None:
            raise RuntimeError("ocr task not found after saving ocr result")
        return _ocr_task_view_from_row(row)

    def replace_parse_result(
        self,
        *,
        project_id: str,
        task_id: str,
        document_id: str,
        page_count: int,
        parser_name: str,
        parser_version: str,
        blocks: list[ParsedDocumentBlock],
        tables: list[ParsedTable],
    ) -> ParseTaskRecord:
        with self._connect() as connection:
            latest_task_row = connection.execute(
                """
                SELECT task_id
                FROM parse_tasks
                WHERE project_id = ? AND document_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (project_id, document_id),
            ).fetchone()
            if latest_task_row is not None and latest_task_row["task_id"] != task_id:
                connection.execute(
                    """
                    UPDATE parse_tasks
                    SET status = ?,
                        error_type = ?,
                        error_message = ?,
                        retryable = 0,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE project_id = ? AND task_id = ? AND document_id = ?
                    """,
                    (
                        ParseTaskStatus.FAILED.value,
                        ParseErrorType.PARSER_ERROR.value,
                        "parse task was superseded by a newer task",
                        project_id,
                        task_id,
                        document_id,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM parse_tasks WHERE project_id = ? AND task_id = ?",
                    (project_id, task_id),
                ).fetchone()
                if row is None:
                    raise RuntimeError("superseded parse task not found after update")
                return _task_from_row(row)
            connection.execute("DELETE FROM document_tables WHERE document_id = ?", (document_id,))
            connection.execute("DELETE FROM document_blocks WHERE document_id = ?", (document_id,))
            for block in blocks:
                connection.execute(
                    """
                    INSERT INTO document_blocks(
                        document_id,
                        page_number,
                        block_id,
                        block_type,
                        text,
                        bounding_box_json,
                        parser_name,
                        parser_version,
                        metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        block.document_id,
                        block.page_number,
                        block.block_id,
                        block.block_type,
                        block.text,
                        _model_json(block.bounding_box),
                        block.parser_name,
                        block.parser_version,
                        json.dumps(block.metadata, sort_keys=True),
                    ),
                )
            for table in tables:
                connection.execute(
                    """
                    INSERT INTO document_tables(
                        document_id,
                        table_id,
                        page_number,
                        rows_json,
                        cells_json,
                        bounding_box_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        document_id,
                        table.table_id,
                        table.page_number,
                        json.dumps(table.rows, sort_keys=True),
                        json.dumps(
                            [cell.model_dump(mode="json") for cell in table.cells],
                            sort_keys=True,
                        ),
                        _model_json(table.bounding_box),
                    ),
                )
            connection.execute(
                """
                UPDATE documents
                SET status = ?,
                    page_count = ?,
                    parser_name = ?,
                    parser_version = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND document_id = ?
                """,
                (
                    DocumentStatus.PARSED.value,
                    page_count,
                    parser_name,
                    parser_version,
                    project_id,
                    document_id,
                ),
            )
            connection.execute(
                """
                UPDATE parse_tasks
                SET status = ?,
                    error_type = NULL,
                    error_message = NULL,
                    retryable = 0,
                    parser_name = ?,
                    parser_version = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND task_id = ?
                """,
                (
                    ParseTaskStatus.SUCCEEDED.value,
                    parser_name,
                    parser_version,
                    project_id,
                    task_id,
                ),
            )
            row = connection.execute(
                "SELECT * FROM parse_tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
        if row is None:
            raise RuntimeError("parse task not found after saving parse result")
        return _task_from_row(row)

    def list_blocks(
        self,
        *,
        project_id: str,
        document_id: str | None = None,
        page_number: int | None = None,
        block_type: str | None = None,
    ) -> list[ParsedDocumentBlock]:
        with self._connect() as connection:
            sql = [
                "SELECT b.*",
                "FROM document_blocks b",
                "JOIN documents d ON d.document_id = b.document_id",
                "WHERE d.project_id = ? AND d.status = ?",
            ]
            params: list[Any] = [project_id, DocumentStatus.PARSED.value]
            if document_id is not None:
                sql.append("AND b.document_id = ?")
                params.append(document_id)
            if page_number is not None:
                sql.append("AND b.page_number = ?")
                params.append(page_number)
            if block_type is not None:
                sql.append("AND b.block_type = ?")
                params.append(block_type)
            sql.append("ORDER BY b.page_number, b.id")
            rows = connection.execute("\n".join(sql), params).fetchall()
        return [_block_from_row(row) for row in rows]

    def get_block(
        self,
        *,
        project_id: str,
        document_id: str,
        page_number: int,
        block_id: str,
    ) -> ParsedDocumentBlock | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT b.*
                FROM document_blocks b
                JOIN documents d ON d.document_id = b.document_id
                WHERE d.project_id = ?
                  AND b.document_id = ?
                  AND b.page_number = ?
                  AND b.block_id = ?
                  AND d.status = ?
                """,
                (
                    project_id,
                    document_id,
                    page_number,
                    block_id,
                    DocumentStatus.PARSED.value,
                ),
            ).fetchone()
        return _block_from_row(row) if row is not None else None

    def list_tables(self, *, project_id: str, document_id: str) -> list[ParsedTable]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT t.*
                FROM document_tables t
                JOIN documents d ON d.document_id = t.document_id
                WHERE d.project_id = ? AND t.document_id = ? AND d.status = ?
                ORDER BY t.page_number, t.id
                """,
                (project_id, document_id, DocumentStatus.PARSED.value),
            ).fetchall()
        return [_table_from_row(row) for row in rows]

    def delete_document(self, *, project_id: str, document_id: str) -> DocumentRecord | None:
        existing = self.get_document(project_id=project_id, document_id=document_id)
        if existing is None:
            return None
        with self._connect() as connection:
            connection.execute("DELETE FROM document_tables WHERE document_id = ?", (document_id,))
            connection.execute("DELETE FROM document_blocks WHERE document_id = ?", (document_id,))
            connection.execute("DELETE FROM parse_tasks WHERE document_id = ?", (document_id,))
            connection.execute(
                "DELETE FROM technical_parameter_runs WHERE document_id = ?", (document_id,)
            )
            connection.execute("DELETE FROM analysis_runs WHERE document_id = ?", (document_id,))
            connection.execute("DELETE FROM scoring_runs WHERE document_id = ?", (document_id,))
            connection.execute("DELETE FROM requirement_runs WHERE document_id = ?", (document_id,))
            connection.execute(
                """
                UPDATE documents
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE project_id = ? AND document_id = ?
                """,
                (DocumentStatus.DELETED.value, project_id, document_id),
            )
        return existing

    def list_ocr_tasks(self, *, project_id: str) -> list[OcrTaskView]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT o.*
                FROM ocr_tasks o
                JOIN documents d ON d.document_id = o.document_id
                WHERE o.project_id = ? AND d.status != ?
                ORDER BY o.created_at, o.rowid
                """,
                (project_id, DocumentStatus.DELETED.value),
            ).fetchall()
        return [_ocr_task_view_from_row(row) for row in rows]

    def list_requirement_runs(self, *, project_id: str) -> list[RequirementRunRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT r.*
                FROM requirement_runs r
                JOIN documents d ON d.document_id = r.document_id
                WHERE r.project_id = ? AND d.status != ?
                ORDER BY r.rowid
                """,
                (project_id, DocumentStatus.DELETED.value),
            ).fetchall()
        return [_requirement_run_from_row(row) for row in rows]

    def list_scoring_runs(self, *, project_id: str) -> list[ScoringRunRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT s.*
                FROM scoring_runs s
                JOIN documents d ON d.document_id = s.document_id
                WHERE s.project_id = ? AND d.status != ?
                ORDER BY s.rowid
                """,
                (project_id, DocumentStatus.DELETED.value),
            ).fetchall()
        return [_scoring_run_from_row(row) for row in rows]

    def list_technical_parameter_runs(
        self, *, project_id: str
    ) -> list[TechnicalParameterRunRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT t.*
                FROM technical_parameter_runs t
                JOIN documents d ON d.document_id = t.document_id
                WHERE t.project_id = ? AND d.status != ?
                ORDER BY t.rowid
                """,
                (project_id, DocumentStatus.DELETED.value),
            ).fetchall()
        return [_technical_parameter_run_from_row(row) for row in rows]

    def purge_project_data(self, *, project_id: str) -> dict[str, int]:
        """Physically remove every row owned by a project.

        Single document deletion keeps a tombstone row so that re-uploading the same
        bytes stays idempotent. Project deletion removes the project itself, so no
        tombstone could ever be reached again, and AGENTS.md requires a project delete to
        cover blocks, tables, tasks and runs. Children go before their parents instead of
        relying on the cascades.
        """
        document_scope = "document_id IN (SELECT document_id FROM documents WHERE project_id = ?)"
        with self._connect() as connection:
            review_suggestions = connection.execute(
                "DELETE FROM review_suggestions WHERE project_id = ?", (project_id,)
            ).rowcount
            review_agent_runs = connection.execute(
                "DELETE FROM review_agent_runs WHERE project_id = ?", (project_id,)
            ).rowcount
            response_matrix_reviews = connection.execute(
                "DELETE FROM response_matrix_reviews WHERE project_id = ?", (project_id,)
            ).rowcount
            response_matrix_items = connection.execute(
                "DELETE FROM response_matrix_items WHERE project_id = ?", (project_id,)
            ).rowcount
            requirement_items = connection.execute(
                "DELETE FROM requirement_items WHERE project_id = ?", (project_id,)
            ).rowcount
            technical_parameter_items = connection.execute(
                "DELETE FROM technical_parameter_items WHERE project_id = ?", (project_id,)
            ).rowcount
            tables = connection.execute(
                f"DELETE FROM document_tables WHERE {document_scope}", (project_id,)
            ).rowcount
            blocks = connection.execute(
                f"DELETE FROM document_blocks WHERE {document_scope}", (project_id,)
            ).rowcount
            ocr_tasks = connection.execute(
                "DELETE FROM ocr_tasks WHERE project_id = ?", (project_id,)
            ).rowcount
            parse_tasks = connection.execute(
                "DELETE FROM parse_tasks WHERE project_id = ?", (project_id,)
            ).rowcount
            scoring_runs = connection.execute(
                "DELETE FROM scoring_runs WHERE project_id = ?", (project_id,)
            ).rowcount
            technical_parameter_runs = connection.execute(
                "DELETE FROM technical_parameter_runs WHERE project_id = ?", (project_id,)
            ).rowcount
            analysis_runs = connection.execute(
                "DELETE FROM analysis_runs WHERE project_id = ?", (project_id,)
            ).rowcount
            requirement_runs = connection.execute(
                "DELETE FROM requirement_runs WHERE project_id = ?", (project_id,)
            ).rowcount
            documents = connection.execute(
                "DELETE FROM documents WHERE project_id = ?", (project_id,)
            ).rowcount
        return {
            "documents": documents,
            "blocks": blocks,
            "tables": tables,
            "parse_tasks": parse_tasks,
            "ocr_tasks": ocr_tasks,
            "requirement_runs": requirement_runs,
            "scoring_runs": scoring_runs,
            "technical_parameter_runs": technical_parameter_runs,
            "analysis_runs": analysis_runs,
            "review_agent_runs": review_agent_runs,
            "review_suggestions": review_suggestions,
            "requirement_items": requirement_items,
            "technical_parameter_items": technical_parameter_items,
            "response_matrix_items": response_matrix_items,
            "response_matrix_reviews": response_matrix_reviews,
        }

    def _connect(self) -> sqlite3.Connection:
        """Open a short-lived connection with an explicit lock-wait budget.

        Concurrent workers contend on a single database file, and SQLite serializes
        writers with a database-level lock. Every transaction in this repository is a
        handful of statements with no I/O in between, so a loser only has to wait for
        the current writer to commit; ``timeout`` hands that wait to SQLite's busy
        handler. The wait deliberately stays inside the driver: claim, takeover and the
        terminal write-backs are conditional single-statement UPDATEs, so no retry layer
        is wrapped around them, and no lock wait ever spans an LLM/Provider call.
        """
        connection = sqlite3.connect(self.db_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection


def _document_from_row(row: sqlite3.Row) -> DocumentRecord:
    return DocumentRecord(
        document_id=row["document_id"],
        project_id=row["project_id"],
        filename=row["filename"],
        mime_type=row["mime_type"],
        file_type=DocumentFileType(row["file_type"]),
        storage_path=row["storage_path"],
        checksum=row["checksum"],
        size_bytes=row["size_bytes"],
        status=DocumentStatus(row["status"]),
        page_count=row["page_count"],
        parser_name=row["parser_name"],
        parser_version=row["parser_version"],
    )


def _task_from_row(row: sqlite3.Row) -> ParseTaskRecord:
    error_type = row["error_type"]
    return ParseTaskRecord(
        task_id=row["task_id"],
        document_id=row["document_id"],
        project_id=row["project_id"],
        status=ParseTaskStatus(row["status"]),
        idempotency_key=row["idempotency_key"],
        attempt_count=row["attempt_count"],
        error_type=ParseErrorType(error_type) if error_type is not None else None,
        error_message=row["error_message"],
        retryable=bool(row["retryable"]),
        parser_name=row["parser_name"],
        parser_version=row["parser_version"],
    )


def _ocr_task_from_row(row: sqlite3.Row) -> OcrTaskRecord:
    result_json_raw = row["result_json"]
    return OcrTaskRecord(
        task_id=row["task_id"],
        document_id=row["document_id"],
        project_id=row["project_id"],
        source_parse_task_id=row["source_parse_task_id"],
        status=OcrTaskStatus(row["status"]),
        idempotency_key=row["idempotency_key"],
        attempt_count=row["attempt_count"],
        error_code=row["error_code"],
        error_message=row["error_message"],
        retryable=bool(row["retryable"]),
        provider_name=row["provider_name"],
        provider_version=row["provider_version"],
        result_json=json.loads(result_json_raw) if result_json_raw is not None else None,
    )


def _ocr_task_view_from_row(row: sqlite3.Row) -> OcrTaskView:
    result_json_raw = row["result_json"]
    return OcrTaskView(
        task_id=row["task_id"],
        document_id=row["document_id"],
        project_id=row["project_id"],
        source_parse_task_id=row["source_parse_task_id"],
        status=OcrTaskStatus(row["status"]),
        idempotency_key=row["idempotency_key"],
        attempt_count=row["attempt_count"],
        error_code=row["error_code"],
        error_message=row["error_message"],
        retryable=bool(row["retryable"]),
        provider_name=row["provider_name"],
        provider_version=row["provider_version"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        result_json=json.loads(result_json_raw) if result_json_raw is not None else None,
        lease_owner=row["lease_owner"],
        lease_expires_at=row["lease_expires_at"],
        execution_context_json=json.loads(row["execution_context_json"])
        if row["execution_context_json"] is not None
        else None,
    )


def _requirement_run_from_row(row: sqlite3.Row) -> RequirementRunRecord:
    result_json_raw = row["result_json"]
    return RequirementRunRecord(
        run_id=row["run_id"],
        project_id=row["project_id"],
        document_id=row["document_id"],
        operation_name=row["operation_name"],
        idempotency_key=row["idempotency_key"],
        request_fingerprint=row["request_fingerprint"],
        status=RequirementRunStatus(row["status"]),
        result_json=json.loads(result_json_raw) if result_json_raw is not None else None,
        error_code=row["error_code"],
        error_message=row["error_message"],
    )


def _requirement_run_view_from_row(row: sqlite3.Row) -> RequirementRunView:
    result_json_raw = row["result_json"]
    return RequirementRunView(
        run_id=row["run_id"],
        project_id=row["project_id"],
        document_id=row["document_id"],
        status=RequirementRunStatus(row["status"]),
        error_code=row["error_code"],
        error_message=row["error_message"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        result_json=json.loads(result_json_raw) if result_json_raw is not None else None,
    )


def _scoring_run_from_row(row: sqlite3.Row) -> ScoringRunRecord:
    result_json_raw = row["result_json"]
    return ScoringRunRecord(
        run_id=row["run_id"],
        project_id=row["project_id"],
        document_id=row["document_id"],
        requirement_run_id=row["requirement_run_id"],
        operation_name=row["operation_name"],
        idempotency_key=row["idempotency_key"],
        request_fingerprint=row["request_fingerprint"],
        status=ScoringRunStatus(row["status"]),
        result_json=json.loads(result_json_raw) if result_json_raw is not None else None,
        error_code=row["error_code"],
        error_message=row["error_message"],
    )


def _scoring_run_view_from_row(row: sqlite3.Row) -> ScoringRunView:
    result_json_raw = row["result_json"]
    return ScoringRunView(
        run_id=row["run_id"],
        requirement_run_id=row["requirement_run_id"],
        document_id=row["document_id"],
        status=ScoringRunStatus(row["status"]),
        error_code=row["error_code"],
        error_message=row["error_message"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        result_json=json.loads(result_json_raw) if result_json_raw is not None else None,
    )


def _technical_parameter_run_from_row(row: sqlite3.Row) -> TechnicalParameterRunRecord:
    result_json_raw = row["result_json"]
    return TechnicalParameterRunRecord(
        run_id=row["run_id"],
        project_id=row["project_id"],
        document_id=row["document_id"],
        operation_name=row["operation_name"],
        idempotency_key=row["idempotency_key"],
        request_fingerprint=row["request_fingerprint"],
        status=TechnicalParameterRunStatus(row["status"]),
        result_json=json.loads(result_json_raw) if result_json_raw is not None else None,
        error_code=row["error_code"],
        error_message=row["error_message"],
    )


def _technical_parameter_run_view_from_row(row: sqlite3.Row) -> TechnicalParameterRunView:
    result_json_raw = row["result_json"]
    return TechnicalParameterRunView(
        run_id=row["run_id"],
        project_id=row["project_id"],
        document_id=row["document_id"],
        status=TechnicalParameterRunStatus(row["status"]),
        error_code=row["error_code"],
        error_message=row["error_message"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        result_json=json.loads(result_json_raw) if result_json_raw is not None else None,
    )


def _analysis_run_from_row(row: sqlite3.Row) -> AnalysisRunRecord:
    result_json_raw = row["result_json"]
    execution_context_json_raw = row["execution_context_json"]
    return AnalysisRunRecord(
        run_id=row["run_id"],
        project_id=row["project_id"],
        document_id=row["document_id"],
        operation_name=row["operation_name"],
        idempotency_key=row["idempotency_key"],
        request_fingerprint=row["request_fingerprint"],
        status=AnalysisRunStatus(row["status"]),
        stages=_analysis_stages_from_json(row["stages_json"]),
        result_json=json.loads(result_json_raw) if result_json_raw is not None else None,
        error_code=row["error_code"],
        error_message=row["error_message"],
        execution_context_json=(
            json.loads(execution_context_json_raw)
            if execution_context_json_raw is not None
            else None
        ),
    )


def _analysis_run_view_from_row(row: sqlite3.Row) -> AnalysisRunView:
    result_json_raw = row["result_json"]
    execution_context_json_raw = row["execution_context_json"]
    return AnalysisRunView(
        run_id=row["run_id"],
        project_id=row["project_id"],
        document_id=row["document_id"],
        status=AnalysisRunStatus(row["status"]),
        stages=_analysis_stages_from_json(row["stages_json"]),
        error_code=row["error_code"],
        error_message=row["error_message"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        result_json=json.loads(result_json_raw) if result_json_raw is not None else None,
        execution_context_json=(
            json.loads(execution_context_json_raw)
            if execution_context_json_raw is not None
            else None
        ),
    )


def _analysis_stages_from_json(value: str) -> list[AnalysisRunStageRecord]:
    raw_stages: list[dict[str, Any]] = json.loads(value)
    return [AnalysisRunStageRecord.model_validate(stage) for stage in raw_stages]


def _analysis_stages_payload(stages: list[AnalysisRunStageRecord]) -> str:
    return json.dumps(
        [stage.model_dump(mode="json") for stage in stages],
        ensure_ascii=False,
        sort_keys=True,
    )


def _block_from_row(row: sqlite3.Row) -> ParsedDocumentBlock:
    metadata: dict[str, Any] = json.loads(row["metadata_json"])
    return ParsedDocumentBlock(
        document_id=row["document_id"],
        page_number=row["page_number"],
        block_id=row["block_id"],
        block_type=row["block_type"],
        text=row["text"],
        bounding_box=_bounding_box_from_json(row["bounding_box_json"]),
        parser_name=row["parser_name"],
        parser_version=row["parser_version"],
        metadata=metadata,
    )


def _table_from_row(row: sqlite3.Row) -> ParsedTable:
    raw_cells: list[dict[str, Any]] = json.loads(row["cells_json"])
    return ParsedTable(
        table_id=row["table_id"],
        page_number=row["page_number"],
        rows=json.loads(row["rows_json"]),
        cells=[ParsedTableCell.model_validate(cell) for cell in raw_cells],
        bounding_box=_bounding_box_from_json(row["bounding_box_json"]),
    )


def _model_json(value: BoundingBox | None) -> str | None:
    if value is None:
        return None
    return value.model_dump_json()


def _json_payload(value: dict[str, object] | None) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _response_matrix_item_from_row(row: sqlite3.Row) -> ResponseMatrixItem:
    # The version column is authoritative: it is the value the conditional update fences
    # on, so a payload written by an older schema never contradicts it.
    item = ResponseMatrixItem.model_validate(json.loads(row["payload_json"]))
    return item.model_copy(update={"version": int(row["version"])})


def _response_matrix_review_from_row(row: sqlite3.Row) -> ResponseMatrixReviewRecord:
    return ResponseMatrixReviewRecord(
        review_id=row["review_id"],
        project_id=row["project_id"],
        matrix_item_id=row["matrix_item_id"],
        previous_status=RequirementReviewStatus(row["previous_status"]),
        new_status=RequirementReviewStatus(row["new_status"]),
        reviewer_id=row["reviewer_id"],
        review_comment=row["review_comment"],
        request_id=row["request_id"],
        created_at=row["created_at"],
    )


def _review_agent_run_from_row(row: sqlite3.Row) -> ReviewAgentRunRecord:
    result_json_raw = row["result_json"]
    execution_context_json_raw = row["execution_context_json"]
    return ReviewAgentRunRecord(
        run_id=row["run_id"],
        project_id=row["project_id"],
        operation_name=row["operation_name"],
        idempotency_key=row["idempotency_key"],
        request_fingerprint=row["request_fingerprint"],
        status=ReviewAgentRunStatus(row["status"]),
        result_json=json.loads(result_json_raw) if result_json_raw is not None else None,
        error_code=row["error_code"],
        error_message=row["error_message"],
        execution_context_json=(
            json.loads(execution_context_json_raw)
            if execution_context_json_raw is not None
            else None
        ),
    )


def _review_agent_run_view_from_row(row: sqlite3.Row) -> ReviewAgentRunView:
    result_json_raw = row["result_json"]
    execution_context_json_raw = row["execution_context_json"]
    return ReviewAgentRunView(
        run_id=row["run_id"],
        project_id=row["project_id"],
        status=ReviewAgentRunStatus(row["status"]),
        error_code=row["error_code"],
        error_message=row["error_message"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        result_json=json.loads(result_json_raw) if result_json_raw is not None else None,
        execution_context_json=(
            json.loads(execution_context_json_raw)
            if execution_context_json_raw is not None
            else None
        ),
    )


def _review_suggestion_from_row(row: sqlite3.Row) -> ReviewSuggestionRecord:
    raw_rule_code = row["validation_rule_code"]
    raw_rule_status = row["validation_rule_status"]
    return ReviewSuggestionRecord(
        suggestion_id=row["suggestion_id"],
        review_agent_run_id=row["review_agent_run_id"],
        project_id=row["project_id"],
        matrix_item_id=row["matrix_item_id"],
        reason_code=ReviewSuggestionReasonCode(row["reason_code"]),
        suggested_action=ReviewSuggestionAction(row["suggested_action"]),
        message=row["message"],
        evidence_refs=_evidence_refs_from_json(row["evidence_refs_json"]),
        validation_rule_code=RuleCode(raw_rule_code) if raw_rule_code is not None else None,
        validation_rule_status=RuleStatus(raw_rule_status) if raw_rule_status is not None else None,
        created_at=row["created_at"],
    )


def _evidence_refs_from_json(value: str) -> list[EvidenceReference]:
    raw_refs: list[dict[str, object]] = json.loads(value)
    return [EvidenceReference.model_validate(ref) for ref in raw_refs]


def _evidence_refs_payload(evidence_refs: list[EvidenceReference]) -> str:
    return json.dumps(
        [ref.model_dump(mode="json") for ref in evidence_refs],
        ensure_ascii=False,
        sort_keys=True,
    )


def _bounding_box_from_json(value: str | None) -> BoundingBox | None:
    if value is None:
        return None
    return BoundingBox.model_validate_json(value)
