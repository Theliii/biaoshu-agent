"""SQLite repository for projects."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from uuid import uuid4

from domain import DataLevel, DeploymentMode, ProjectCreateInput, ProjectRecord, ProjectStatus

from .migrations import SQLITE_BUSY_TIMEOUT_SECONDS, migrate_database


class ProjectRepository:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        migrate_database(db_path)

    def create_project(self, project: ProjectCreateInput) -> ProjectRecord:
        record = ProjectRecord(
            project_id=f"proj-{uuid4().hex}",
            name=project.name,
            data_level=project.data_level,
            deployment_mode=project.deployment_mode
            or (
                DeploymentMode.PUBLIC_DEMO
                if project.data_level is DataLevel.PUBLIC
                else DeploymentMode.PRIVATE
            ),
            status=ProjectStatus.ACTIVE,
            created_at="",
            updated_at="",
        )
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO projects(
                    project_id, name, data_level, deployment_mode, status
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    record.project_id,
                    record.name,
                    record.data_level.value,
                    record.deployment_mode.value,
                    record.status.value,
                ),
            )
            row = connection.execute(
                "SELECT * FROM projects WHERE project_id = ?",
                (record.project_id,),
            ).fetchone()
        if row is None:
            raise RuntimeError("project insert did not produce a readable row")
        return _project_from_row(row)

    def get_project(self, *, project_id: str) -> ProjectRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
        return _project_from_row(row) if row is not None else None

    def list_projects(self) -> list[ProjectRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM projects
                ORDER BY updated_at DESC, project_id DESC
                """
            ).fetchall()
        return [_project_from_row(row) for row in rows]

    def delete_project(self, *, project_id: str) -> bool:
        """Physically remove the project row.

        A single document keeps a tombstone when deleted, but a project delete is a full
        purge: once this row is gone every project scoped read resolves to a structured
        404, so there is no state left to reconcile.
        """
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM projects WHERE project_id = ?",
                (project_id,),
            )
        return cursor.rowcount > 0

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection


def _project_from_row(row: sqlite3.Row) -> ProjectRecord:
    return ProjectRecord(
        project_id=row["project_id"],
        name=row["name"],
        data_level=DataLevel(row["data_level"]),
        deployment_mode=DeploymentMode(row["deployment_mode"]),
        status=ProjectStatus(row["status"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
