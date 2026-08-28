"""Durable SQLite persistence for generic asynchronous task runs."""

from __future__ import annotations

import builtins
import json
import sqlite3
from pathlib import Path
from typing import cast
from uuid import uuid4

from domain import TaskRunStatus

from .migrations import SQLITE_BUSY_TIMEOUT_SECONDS, migrate_database


class TaskRepository:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        migrate_database(db_path)

    def create_if_absent(self, values: dict[str, object]) -> sqlite3.Row:
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        with self._connect() as db:
            db.execute(
                f"INSERT OR IGNORE INTO task_runs({columns}) VALUES ({marks})",
                tuple(values.values()),
            )
            row = db.execute(
                "SELECT * FROM task_runs WHERE project_id=? AND idempotency_key=?",
                (values["project_id"], values["idempotency_key"]),
            ).fetchone()
            if row is not None and row["request_fingerprint"] != values["request_fingerprint"]:
                raise ValueError("IDEMPOTENCY_KEY_CONFLICT")
        if row is None:
            raise RuntimeError("task run insert did not produce a readable row")
        return cast(sqlite3.Row, row)

    def get(self, *, task_id: str, project_id: str) -> sqlite3.Row | None:
        with self._connect() as db:
            return cast(
                sqlite3.Row | None,
                db.execute(
                    "SELECT * FROM task_runs WHERE task_id=? AND project_id=?",
                    (task_id, project_id),
                ).fetchone(),
            )

    def list(self, *, project_id: str) -> builtins.list[sqlite3.Row]:
        with self._connect() as db:
            return db.execute(
                "SELECT * FROM task_runs WHERE project_id=? ORDER BY created_at DESC, task_id DESC",
                (project_id,),
            ).fetchall()

    def list_ready(self, *, limit: int) -> builtins.list[sqlite3.Row]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        with self._connect() as db:
            return db.execute(
                "SELECT * FROM task_runs WHERE status=? OR "
                "(status=? AND (next_retry_at IS NULL OR next_retry_at <= CURRENT_TIMESTAMP)) "
                "ORDER BY created_at, task_id LIMIT ?",
                (TaskRunStatus.PENDING.value, TaskRunStatus.RETRY_WAIT.value, limit),
            ).fetchall()

    def claim(
        self,
        *,
        task_id: str,
        lease_seconds: int = 300,
        lease_owner: str | None = None,
    ) -> bool:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        owner = lease_owner or f"worker_{uuid4().hex}"
        with self._connect() as db:
            cursor = db.execute(
                """
                UPDATE task_runs
                SET status=?,
                    attempt_count=attempt_count+1,
                    started_at=COALESCE(started_at, CURRENT_TIMESTAMP),
                    heartbeat_at=CURRENT_TIMESTAMP,
                    lease_owner=?,
                    lease_expires_at=datetime('now', ? || ' seconds'),
                    lease_version=lease_version+1,
                    updated_at=CURRENT_TIMESTAMP
                WHERE task_id=? AND (
                    status=? OR (status=? AND next_retry_at <= CURRENT_TIMESTAMP)
                ) AND attempt_count < max_attempts
                """,
                (
                    TaskRunStatus.RUNNING.value,
                    owner,
                    str(lease_seconds),
                    task_id,
                    TaskRunStatus.PENDING.value,
                    TaskRunStatus.RETRY_WAIT.value,
                ),
            )
            return cursor.rowcount == 1

    def heartbeat(
        self,
        *,
        task_id: str,
        lease_seconds: int = 300,
        lease_owner: str | None = None,
        lease_version: int | None = None,
    ) -> bool:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        predicates = "task_id=? AND status=?"
        parameters: list[object] = [task_id, TaskRunStatus.RUNNING.value]
        if lease_owner is not None and lease_version is not None:
            predicates += " AND lease_owner=? AND lease_version=?"
            parameters.extend((lease_owner, lease_version))
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE task_runs SET heartbeat_at=CURRENT_TIMESTAMP, "
                "lease_expires_at=datetime('now', ? || ' seconds'), "
                "updated_at=CURRENT_TIMESTAMP WHERE " + predicates,
                [str(lease_seconds), *parameters],
            )
        return cursor.rowcount == 1

    def lease(self, *, task_id: str) -> tuple[str, int] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT lease_owner, lease_version FROM task_runs WHERE task_id=?",
                (task_id,),
            ).fetchone()
        if row is None or row["lease_owner"] is None:
            return None
        return str(row["lease_owner"]), int(row["lease_version"])

    def is_cancel_requested(self, *, task_id: str) -> bool:
        with self._connect() as db:
            row = db.execute("SELECT status FROM task_runs WHERE task_id=?", (task_id,)).fetchone()
        return row is not None and row["status"] == TaskRunStatus.CANCEL_REQUESTED.value

    def complete(
        self,
        *,
        task_id: str,
        checkpoint: dict[str, object] | None = None,
        lease_owner: str | None = None,
        lease_version: int | None = None,
    ) -> bool:
        return self._transition(
            task_id=task_id,
            status=TaskRunStatus.COMPLETED,
            checkpoint=checkpoint,
            terminal_time="completed_at",
            lease_owner=lease_owner,
            lease_version=lease_version,
        )

    def fail(
        self,
        *,
        task_id: str,
        error_code: str,
        lease_owner: str | None = None,
        lease_version: int | None = None,
    ) -> bool:
        predicates = "task_id=?"
        parameters: list[object] = [TaskRunStatus.FAILED.value, error_code, task_id]
        if lease_owner is not None and lease_version is not None:
            predicates += " AND status=? AND lease_owner=? AND lease_version=?"
            parameters.extend((TaskRunStatus.RUNNING.value, lease_owner, lease_version))
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE task_runs SET status=?, error_code=?, failed_at=CURRENT_TIMESTAMP, "
                "lease_owner=NULL, lease_expires_at=NULL, updated_at=CURRENT_TIMESTAMP "
                "WHERE " + predicates,
                parameters,
            )
        return cursor.rowcount == 1

    def retry(
        self,
        *,
        task_id: str,
        error_code: str,
        delay_seconds: int,
        lease_owner: str | None = None,
        lease_version: int | None = None,
    ) -> bool:
        if delay_seconds < 0:
            raise ValueError("retry delay must not be negative")
        predicates = "task_id=? AND status=? AND attempt_count < max_attempts"
        parameters: list[object] = [
            TaskRunStatus.RETRY_WAIT.value,
            error_code,
            str(delay_seconds),
            task_id,
            TaskRunStatus.RUNNING.value,
        ]
        if lease_owner is not None and lease_version is not None:
            predicates += " AND lease_owner=? AND lease_version=?"
            parameters.extend((lease_owner, lease_version))
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE task_runs SET status=?, error_code=?, "
                "next_retry_at=datetime('now', ? || ' seconds'), "
                "lease_owner=NULL, lease_expires_at=NULL, updated_at=CURRENT_TIMESTAMP "
                "WHERE " + predicates,
                parameters,
            )
        return cursor.rowcount == 1

    def request_cancel(self, *, task_id: str) -> bool:
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE task_runs SET status=?, lease_owner=NULL, lease_expires_at=NULL, "
                "updated_at=CURRENT_TIMESTAMP "
                "WHERE task_id=? AND status IN (?, ?, ?)",
                (
                    TaskRunStatus.CANCEL_REQUESTED.value,
                    task_id,
                    TaskRunStatus.PENDING.value,
                    TaskRunStatus.RUNNING.value,
                    TaskRunStatus.RETRY_WAIT.value,
                ),
            )
            return cursor.rowcount == 1

    def requeue(self, *, task_id: str) -> bool:
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE task_runs SET status=?, error_code=NULL, next_retry_at=NULL, "
                "lease_owner=NULL, lease_expires_at=NULL, "
                "updated_at=CURRENT_TIMESTAMP WHERE task_id=? AND status IN (?, ?)",
                (
                    TaskRunStatus.PENDING.value,
                    task_id,
                    TaskRunStatus.STALE.value,
                    TaskRunStatus.FAILED.value,
                ),
            )
            return cursor.rowcount == 1

    def cancel(self, *, task_id: str) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE task_runs SET status=?, lease_owner=NULL, lease_expires_at=NULL, "
                "WHERE task_id=? AND status=?",
                (TaskRunStatus.CANCELLED.value, task_id, TaskRunStatus.CANCEL_REQUESTED.value),
            )

    def recover_stale(self, *, stale_after_seconds: int) -> int:
        if stale_after_seconds <= 0:
            raise ValueError("stale_after_seconds must be positive")
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE task_runs SET status=?, lease_owner=NULL, lease_expires_at=NULL, "
                "lease_version=lease_version+1, updated_at=CURRENT_TIMESTAMP "
                "WHERE status=? AND lease_expires_at < CURRENT_TIMESTAMP",
                (
                    TaskRunStatus.STALE.value,
                    TaskRunStatus.RUNNING.value,
                ),
            )
            return cursor.rowcount

    def _transition(
        self,
        *,
        task_id: str,
        status: TaskRunStatus,
        checkpoint: dict[str, object] | None,
        terminal_time: str,
        lease_owner: str | None,
        lease_version: int | None,
    ) -> bool:
        checkpoint_json = json.dumps(checkpoint or {}, ensure_ascii=False, sort_keys=True)
        predicates = "task_id=?"
        parameters: list[object] = [status.value, checkpoint_json, task_id]
        if lease_owner is not None and lease_version is not None:
            predicates += " AND status=? AND lease_owner=? AND lease_version=?"
            parameters.extend((TaskRunStatus.RUNNING.value, lease_owner, lease_version))
        with self._connect() as db:
            cursor = db.execute(
                f"UPDATE task_runs SET status=?, checkpoint_json=?, "
                f"{terminal_time}=CURRENT_TIMESTAMP, "
                "lease_owner=NULL, lease_expires_at=NULL, "
                "updated_at=CURRENT_TIMESTAMP WHERE " + predicates,
                parameters,
            )
        return cursor.rowcount == 1

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        connection.row_factory = sqlite3.Row
        return connection
