"""SQLite repository for the audit trail."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from uuid import uuid4

from domain import DataLevel, DeploymentMode
from domain.audit import (
    AuditAction,
    AuditDetail,
    AuditEventRecord,
    AuditResult,
    validate_audit_detail,
)

from .migrations import SQLITE_BUSY_TIMEOUT_SECONDS, migrate_database

# A project can accumulate many events; reads are capped so a single request can never
# stream an unbounded trail back to a client.
AUDIT_EVENT_PAGE_LIMIT = 200

# How many events one archival transaction moves. Retention runs batch by batch so a large
# backlog never turns into a single long write lock on the shared database file.
AUDIT_ARCHIVE_BATCH_SIZE = 500
AUDIT_ARCHIVE_MAX_BATCH_SIZE = 5000

_EVENT_COLUMNS = (
    "event_id, project_id, request_id, actor, action, result, "
    "deployment_mode, data_level, detail_json, created_at, updated_at"
)


class AuditWriteError(RuntimeError):
    """Raised when an audit event cannot be persisted.

    Callers decide what a failed write means for their operation: a destructive project
    delete refuses to run without a trail, a read-only export logs and proceeds.
    """


class AuditRepository:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        migrate_database(db_path)

    def record_event(
        self,
        *,
        project_id: str,
        request_id: str,
        actor: str,
        action: AuditAction,
        result: AuditResult,
        deployment_mode: DeploymentMode,
        data_level: DataLevel,
        detail: AuditDetail | None = None,
    ) -> AuditEventRecord:
        payload = validate_audit_detail(detail or {})
        event_id = f"audit-{uuid4().hex}"
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO audit_events(
                        event_id, project_id, request_id, actor, action, result,
                        deployment_mode, data_level, detail_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        project_id,
                        request_id,
                        actor,
                        action.value,
                        result.value,
                        deployment_mode.value,
                        data_level.value,
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM audit_events WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise AuditWriteError("audit event could not be written") from exc
        if row is None:
            raise AuditWriteError("audit insert did not produce a readable row")
        return _event_from_row(row, archived=False)

    def complete_event(
        self,
        *,
        event_id: str,
        result: AuditResult,
        detail: AuditDetail | None = None,
    ) -> AuditEventRecord | None:
        """Settle a previously reserved event with its outcome."""
        payload = validate_audit_detail(detail or {})
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    UPDATE audit_events
                    SET result = ?, detail_json = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE event_id = ?
                    """,
                    (
                        result.value,
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        event_id,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM audit_events WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise AuditWriteError("audit event could not be updated") from exc
        return _event_from_row(row, archived=False) if row is not None else None

    def list_events(
        self,
        *,
        project_id: str,
        action: AuditAction | None = None,
        actor: str | None = None,
        limit: int = AUDIT_EVENT_PAGE_LIMIT,
    ) -> list[AuditEventRecord]:
        """Read one project's trail across the hot table and the archive.

        The project id is always part of the predicate, so a caller asking for project A
        can never observe project B's events. Unknown project ids simply return an empty
        list: the trail must not become a probe for project existence. Archived events are
        included, which is what keeps a project delete readable after retention moved it.
        """
        capped = max(1, min(limit, AUDIT_EVENT_PAGE_LIMIT))
        conditions = ["project_id = ?"]
        parameters: list[object] = [project_id]
        if action is not None:
            conditions.append("action = ?")
            parameters.append(action.value)
        if actor is not None:
            conditions.append("actor = ?")
            parameters.append(actor)
        predicate = " AND ".join(conditions)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT {_EVENT_COLUMNS}, 0 AS archived
                FROM audit_events
                WHERE {predicate}
                UNION ALL
                SELECT {_EVENT_COLUMNS}, 1 AS archived
                FROM audit_events_archive
                WHERE {predicate}
                ORDER BY created_at DESC, event_id DESC
                LIMIT ?
                """,
                (*parameters, *parameters, capped),
            ).fetchall()
        return [_event_from_row(row, archived=bool(row["archived"])) for row in rows]

    def count_expired_events(self, *, retention_days: int) -> int:
        """Count events that are older than the retention window.

        ``created_at`` is written by SQLite's ``CURRENT_TIMESTAMP``, which is UTC in
        ``YYYY-MM-DD HH:MM:SS`` form, and the cutoff is computed by SQLite itself, so the
        comparison never depends on the caller's local timezone.
        """
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS total
                FROM audit_events
                WHERE created_at <= datetime('now', ?)
                """,
                (f"-{int(retention_days)} days",),
            ).fetchone()
        return int(row["total"])

    def archive_expired_events(
        self,
        *,
        retention_days: int,
        batch_size: int = AUDIT_ARCHIVE_BATCH_SIZE,
    ) -> int:
        """Move one batch of expired events into the archive and return how many moved.

        Insert and delete share a single transaction, so a failure rolls both back and no
        event can be lost between the two tables. ``INSERT OR IGNORE`` on the archive
        primary key makes a repeated run a no-op instead of a duplicate.
        """
        capped = max(1, min(int(batch_size), AUDIT_ARCHIVE_MAX_BATCH_SIZE))
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    """
                    SELECT event_id
                    FROM audit_events
                    WHERE created_at <= datetime('now', ?)
                    ORDER BY created_at ASC, event_id ASC
                    LIMIT ?
                    """,
                    (f"-{int(retention_days)} days", capped),
                ).fetchall()
                if not rows:
                    return 0
                event_ids = [row["event_id"] for row in rows]
                placeholders = ",".join("?" for _ in event_ids)
                connection.execute(
                    f"""
                    INSERT OR IGNORE INTO audit_events_archive(
                        {_EVENT_COLUMNS}
                    )
                    SELECT {_EVENT_COLUMNS}
                    FROM audit_events
                    WHERE event_id IN ({placeholders})
                    """,
                    tuple(event_ids),
                )
                connection.execute(
                    f"DELETE FROM audit_events WHERE event_id IN ({placeholders})",
                    tuple(event_ids),
                )
        except sqlite3.Error as exc:
            raise AuditWriteError("expired audit events could not be archived") from exc
        return len(event_ids)

    def count_live_events(self) -> int:
        with self._connect() as connection:
            row = connection.execute("SELECT COUNT(*) AS total FROM audit_events").fetchone()
        return int(row["total"])

    def count_archived_events(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM audit_events_archive"
            ).fetchone()
        return int(row["total"])

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection


def _event_from_row(row: sqlite3.Row, *, archived: bool) -> AuditEventRecord:
    raw_detail = json.loads(row["detail_json"])
    detail: AuditDetail = raw_detail if isinstance(raw_detail, dict) else {}
    return AuditEventRecord(
        event_id=row["event_id"],
        project_id=row["project_id"],
        request_id=row["request_id"],
        actor=row["actor"],
        action=AuditAction(row["action"]),
        result=AuditResult(row["result"]),
        deployment_mode=DeploymentMode(row["deployment_mode"]),
        data_level=DataLevel(row["data_level"]),
        detail=detail,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        archived=archived,
    )
