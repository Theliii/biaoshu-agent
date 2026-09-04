"""Persistence for auditable exports."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, cast

from .migrations import migrate_database


class ExportRepository:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        migrate_database(db_path)

    def create_run(self, values: dict[str, Any]) -> None:
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                f"INSERT INTO export_runs({columns}) VALUES ({marks})",
                tuple(values.values()),
            )

    def get_by_idempotency(self, *, project_id: str, idempotency_key: str) -> sqlite3.Row | None:
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            return cast(
                sqlite3.Row | None,
                db.execute(
                    "SELECT r.*, a.file_name, a.media_type, a.size_bytes, a.sha256, "
                    "a.created_by AS artifact_created_by, "
                    "a.scan_status, a.scanner_name, a.scanner_version, a.scan_error_code "
                    "FROM export_runs AS r LEFT JOIN export_artifacts AS a "
                    "ON a.artifact_id=r.artifact_id "
                    "WHERE r.project_id=? AND r.idempotency_key=?",
                    (project_id, idempotency_key),
                ).fetchone(),
            )

    def get_run(self, *, export_run_id: str) -> sqlite3.Row | None:
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            return cast(
                sqlite3.Row | None,
                db.execute(
                    "SELECT r.*, a.file_name, a.media_type, a.size_bytes, a.sha256, "
                    "a.created_by AS artifact_created_by, "
                    "a.scan_status, a.scanner_name, a.scanner_version, a.scan_error_code "
                    "FROM export_runs AS r LEFT JOIN export_artifacts AS a "
                    "ON a.artifact_id=r.artifact_id WHERE r.export_run_id=?",
                    (export_run_id,),
                ).fetchone(),
            )

    def list_runs(self, *, project_id: str) -> list[sqlite3.Row]:
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                "SELECT r.*, a.file_name, a.media_type, a.size_bytes, a.sha256, "
                "a.created_by AS artifact_created_by, "
                "a.scan_status, a.scanner_name, a.scanner_version, a.scan_error_code "
                "FROM export_runs AS r LEFT JOIN export_artifacts AS a "
                "ON a.artifact_id=r.artifact_id WHERE r.project_id=? "
                "ORDER BY r.created_at DESC, r.rowid DESC",
                (project_id,),
            ).fetchall()

    def complete_run(self, *, export_run_id: str, artifact_id: str) -> None:
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "UPDATE export_runs SET status='COMPLETED', artifact_id=?, "
                "completed_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP "
                "WHERE export_run_id=?",
                (artifact_id, export_run_id),
            )

    def fail_run(self, *, export_run_id: str, safe_error_code: str) -> None:
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "DELETE FROM export_artifacts WHERE export_run_id=?",
                (export_run_id,),
            )
            db.execute(
                "UPDATE export_runs SET status='FAILED', artifact_id=NULL, safe_error_code=?, "
                "completed_at=NULL, updated_at=CURRENT_TIMESTAMP WHERE export_run_id=?",
                (safe_error_code, export_run_id),
            )

    def create_artifact(self, values: dict[str, Any]) -> None:
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                f"INSERT INTO export_artifacts({columns}) VALUES ({marks})",
                tuple(values.values()),
            )

    def update_scan(
        self,
        *,
        artifact_id: str,
        scan_status: str,
        scanner_name: str,
        scanner_version: str,
        scan_error_code: str | None = None,
    ) -> None:
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "UPDATE export_artifacts SET scan_status=?, scanner_name=?, "
                "scanner_version=?, scan_started_at=COALESCE(scan_started_at, CURRENT_TIMESTAMP), "
                "scan_completed_at=CURRENT_TIMESTAMP, scan_error_code=? WHERE artifact_id=?",
                (
                    scan_status,
                    scanner_name,
                    scanner_version,
                    scan_error_code,
                    artifact_id,
                ),
            )

    def get_artifact(self, *, artifact_id: str, project_id: str) -> sqlite3.Row | None:
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            return cast(
                sqlite3.Row | None,
                db.execute(
                    "SELECT * FROM export_artifacts WHERE artifact_id=? AND project_id=?",
                    (artifact_id, project_id),
                ).fetchone(),
            )

    def get_artifact_project_id(self, *, artifact_id: str) -> str | None:
        with sqlite3.connect(self.db_path) as db:
            row = db.execute(
                "SELECT project_id FROM export_artifacts WHERE artifact_id=?",
                (artifact_id,),
            ).fetchone()
        return None if row is None else str(row[0])

    def get_artifact_with_run(self, *, artifact_id: str, project_id: str) -> sqlite3.Row | None:
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            return cast(
                sqlite3.Row | None,
                db.execute(
                    "SELECT a.*, r.project_id AS run_project_id, r.status AS run_status, "
                    "r.safe_error_code AS run_error_code "
                    "FROM export_artifacts AS a JOIN export_runs AS r "
                    "ON r.export_run_id=a.export_run_id "
                    "WHERE a.artifact_id=? AND a.project_id=?",
                    (artifact_id, project_id),
                ).fetchone(),
            )

    def list_artifacts(self, *, project_id: str) -> list[sqlite3.Row]:
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                "SELECT a.*, r.project_id AS run_project_id, r.status AS run_status "
                "FROM export_artifacts AS a JOIN export_runs AS r "
                "ON r.export_run_id=a.export_run_id WHERE a.project_id=? "
                "ORDER BY a.created_at, a.artifact_id",
                (project_id,),
            ).fetchall()

    def list_project_ids(self) -> tuple[str, ...]:
        with sqlite3.connect(self.db_path) as db:
            return tuple(
                str(row[0])
                for row in db.execute(
                    "SELECT project_id FROM projects WHERE status != 'DELETED' ORDER BY project_id"
                ).fetchall()
            )

    def artifact_governance_counts(self) -> dict[str, int]:
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM export_artifacts) AS artifacts,
                    (SELECT COUNT(*) FROM export_artifacts
                     WHERE scan_status='NOT_SCANNED') AS not_scanned,
                    (SELECT COUNT(*) FROM export_artifacts
                     WHERE scan_status='SCANNING') AS scanning,
                    (SELECT COUNT(*) FROM export_artifacts
                     WHERE scan_status='CLEAN') AS clean,
                    (SELECT COUNT(*) FROM export_artifacts
                     WHERE scan_status='INFECTED') AS infected,
                    (SELECT COUNT(*) FROM export_artifacts
                     WHERE scan_status='SCAN_FAILED') AS scan_failed,
                    (SELECT COUNT(*) FROM export_artifacts
                     WHERE scan_status='SCAN_UNAVAILABLE') AS scan_unavailable,
                    (SELECT COUNT(*) FROM export_runs WHERE status='EXPIRED') AS expired,
                    (SELECT COUNT(*) FROM export_runs WHERE status='FAILED') AS failed
                """
            ).fetchone()
            return {key: int(row[key]) for key in row.keys()} if row is not None else {}

    def mark_expired(self, *, export_run_id: str) -> None:
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "UPDATE export_runs SET status='EXPIRED', safe_error_code=NULL, "
                "updated_at=CURRENT_TIMESTAMP WHERE export_run_id=?",
                (export_run_id,),
            )

    def mark_invalid(self, *, export_run_id: str, safe_error_code: str) -> None:
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "UPDATE export_runs SET status='FAILED', safe_error_code=?, "
                "updated_at=CURRENT_TIMESTAMP WHERE export_run_id=?",
                (safe_error_code, export_run_id),
            )
