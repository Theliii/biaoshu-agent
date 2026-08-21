"""SQLite repository for uploaded documents and parsed blocks."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from domain.document import (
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
)

from .migrations import SQLITE_BUSY_TIMEOUT_SECONDS, migrate_database

RUN_LEASE_SECONDS_DEFAULT = 300
RUN_MAX_ATTEMPTS_DEFAULT = 3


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

    def insert_document_if_absent(self, record: DocumentRecord) -> DocumentRecord:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO documents(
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
                    json.dumps(record.result_json, sort_keys=True) if record.result_json is not None else None,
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
            document_status = (
                DocumentStatus.OCR_REQUIRED.value
                if error_type is ParseErrorType.OCR_REQUIRED
                else DocumentStatus.FAILED.value
            )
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
            raise RuntimeError("ocr task not found after marking running")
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


def _bounding_box_from_json(value: str | None) -> BoundingBox | None:
    if value is None:
        return None
    return BoundingBox.model_validate_json(value)
