"""Persistence for users and project memberships."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from domain import ProjectRole

from .migrations import migrate_database


class IdentityRepository:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        migrate_database(db_path)

    def upsert_user(self, *, user_id: str, display_name: str) -> None:
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                """INSERT INTO users(user_id, display_name) VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name,
                updated_at=CURRENT_TIMESTAMP""",
                (user_id, display_name),
            )

    def set_project_member(self, *, project_id: str, user_id: str, role: ProjectRole) -> None:
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                """INSERT INTO project_members(project_id, user_id, role) VALUES (?, ?, ?)
                ON CONFLICT(project_id, user_id) DO UPDATE SET role=excluded.role,
                updated_at=CURRENT_TIMESTAMP""",
                (project_id, user_id, role.value),
            )

    def get_project_role(self, *, project_id: str, user_id: str) -> ProjectRole | None:
        with sqlite3.connect(self.db_path) as db:
            row = db.execute(
                "SELECT role FROM project_members WHERE project_id=? AND user_id=?",
                (project_id, user_id),
            ).fetchone()
        return None if row is None else ProjectRole(row[0])

    def remove_project_member(self, *, project_id: str, user_id: str) -> bool:
        with sqlite3.connect(self.db_path) as db:
            result = db.execute(
                "DELETE FROM project_members WHERE project_id=? AND user_id=?",
                (project_id, user_id),
            )
        return result.rowcount > 0

    def list_project_ids_for_user(self, *, user_id: str) -> frozenset[str]:
        with sqlite3.connect(self.db_path) as db:
            rows = db.execute(
                "SELECT project_id FROM project_members WHERE user_id=?",
                (user_id,),
            ).fetchall()
        return frozenset(row[0] for row in rows)

    def list_project_members(self, *, project_id: str) -> list[dict[str, str]]:
        with sqlite3.connect(self.db_path) as db:
            rows = db.execute(
                """SELECT pm.user_id, u.display_name, pm.role
                FROM project_members pm JOIN users u ON u.user_id = pm.user_id
                WHERE pm.project_id=? ORDER BY pm.created_at, pm.user_id""",
                (project_id,),
            ).fetchall()
        return [{"user_id": row[0], "display_name": row[1], "role": row[2]} for row in rows]
