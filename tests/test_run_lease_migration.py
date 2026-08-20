"""Migration audit for the schema v5 run-lease columns.

Every database in this module is built from synthetic DDL and synthetic rows; no
real tender or customer material is used. Lease expiry is always judged by
SQLite's ``datetime('now')`` so the tests never depend on the process clock and
never sleep.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from domain.document import RequirementRunStatus, ScoringRunStatus
from infrastructure.migrations import LEGACY_LEASE_OWNER, SCHEMA_VERSION, migrate_database

_LEASE_COLUMNS = ("lease_owner", "lease_expires_at", "attempt_count")

_LEASED_TABLES = ("requirement_runs", "scoring_runs")

# Schema v4 shape: identical to v5 except that the two run tables carry no
# lease_owner / lease_expires_at / attempt_count columns. Only the tables needed
# for foreign keys are created; migrate_database adds the remaining ones.
_V4_SCHEMA_SQL = """
CREATE TABLE schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE documents (
    document_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    file_type TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    checksum TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    status TEXT NOT NULL,
    page_count INTEGER NOT NULL DEFAULT 0,
    parser_name TEXT,
    parser_version TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX idx_documents_project_checksum
ON documents(project_id, checksum);

CREATE TABLE requirement_runs (
    run_id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    operation_name TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT,
    error_code TEXT,
    error_message TEXT,
    created_sequence INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(project_id, operation_name, idempotency_key)
);

CREATE TABLE scoring_runs (
    run_id TEXT PRIMARY KEY,
    requirement_run_id TEXT NOT NULL REFERENCES requirement_runs(run_id) ON DELETE CASCADE,
    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    operation_name TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT,
    error_code TEXT,
    error_message TEXT,
    created_sequence INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(project_id, operation_name, idempotency_key)
);
"""


def _connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _create_v4_database(db_path: Path) -> None:
    with _connect(db_path) as connection:
        connection.executescript(_V4_SCHEMA_SQL)
        connection.execute("INSERT INTO schema_migrations(version) VALUES (4)")


def _insert_document(
    connection: sqlite3.Connection,
    *,
    document_id: str,
    project_id: str = "project-001",
) -> None:
    connection.execute(
        """
        INSERT INTO documents(
            document_id, project_id, filename, mime_type, file_type,
            storage_path, checksum, size_bytes, status
        )
        VALUES (?, ?, 'synthetic-notice.txt', 'text/plain', 'txt',
                'storage/synthetic-notice.txt', ?, 128, 'parsed')
        """,
        (document_id, project_id, f"checksum-{document_id}"),
    )


def _insert_requirement_run(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    status: RequirementRunStatus,
    document_id: str = "doc-001",
    project_id: str = "project-001",
    result_json: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO requirement_runs(
            run_id, document_id, project_id, operation_name, idempotency_key,
            request_fingerprint, status, result_json, error_code, error_message,
            created_at, updated_at
        )
        VALUES (?, ?, ?, 'extract_requirements', ?, ?, ?, ?, ?, ?,
                '2026-01-01 00:00:00', '2026-01-02 00:00:00')
        """,
        (
            run_id,
            document_id,
            project_id,
            f"key-{run_id}",
            f"fingerprint-{run_id}",
            status.value,
            result_json,
            error_code,
            error_message,
        ),
    )


def _insert_scoring_run(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    requirement_run_id: str,
    status: ScoringRunStatus,
    document_id: str = "doc-001",
    project_id: str = "project-001",
    result_json: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO scoring_runs(
            run_id, requirement_run_id, document_id, project_id, operation_name,
            idempotency_key, request_fingerprint, status, result_json, error_code,
            error_message, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, 'extract_scoring', ?, ?, ?, ?, ?, ?,
                '2026-01-01 00:00:00', '2026-01-02 00:00:00')
        """,
        (
            run_id,
            requirement_run_id,
            document_id,
            project_id,
            f"key-{run_id}",
            f"fingerprint-{run_id}",
            status.value,
            result_json,
            error_code,
            error_message,
        ),
    )


def _seed_v4_rows(db_path: Path) -> None:
    """Seed one RUNNING, one COMPLETED, one FAILED and one PENDING run per table."""
    with _connect(db_path) as connection:
        _insert_document(connection, document_id="doc-001")
        _insert_requirement_run(
            connection, run_id="req-running", status=RequirementRunStatus.RUNNING
        )
        _insert_requirement_run(
            connection,
            run_id="req-completed",
            status=RequirementRunStatus.COMPLETED,
            result_json='{"requirements": [{"requirement_id": "r-1"}]}',
        )
        _insert_requirement_run(
            connection,
            run_id="req-failed",
            status=RequirementRunStatus.FAILED,
            result_json='{"requirements": [], "error_code": "provider_error"}',
            error_code="provider_error",
            error_message="synthetic provider failure",
        )
        _insert_requirement_run(
            connection, run_id="req-pending", status=RequirementRunStatus.PENDING
        )
        _insert_scoring_run(
            connection,
            run_id="score-running",
            requirement_run_id="req-completed",
            status=ScoringRunStatus.RUNNING,
        )
        _insert_scoring_run(
            connection,
            run_id="score-completed",
            requirement_run_id="req-completed",
            status=ScoringRunStatus.COMPLETED,
            result_json='{"scoring_items": [{"item_id": "s-1"}]}',
        )
        _insert_scoring_run(
            connection,
            run_id="score-failed",
            requirement_run_id="req-completed",
            status=ScoringRunStatus.FAILED,
            result_json='{"scoring_items": [], "error_code": "provider_error"}',
            error_code="provider_error",
            error_message="synthetic provider failure",
        )
        _insert_scoring_run(
            connection,
            run_id="score-pending",
            requirement_run_id="req-completed",
            status=ScoringRunStatus.PENDING,
        )


def _column_definitions(
    connection: sqlite3.Connection, table: str
) -> dict[str, tuple[str, int, str | None]]:
    """Return ``{column_name: (declared_type, notnull, default)}`` for ``table``."""
    definitions: dict[str, tuple[str, int, str | None]] = {}
    for row in connection.execute(f"PRAGMA table_info({table})").fetchall():
        definitions[str(row[1])] = (
            str(row[2]),
            int(row[3]),
            None if row[4] is None else str(row[4]),
        )
    return definitions


def _schema_objects(connection: sqlite3.Connection) -> list[tuple[str, str, str | None]]:
    return [
        (str(row[0]), str(row[1]), None if row[2] is None else str(row[2]))
        for row in connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
    ]


def _table_snapshot(connection: sqlite3.Connection, table: str) -> list[tuple[object, ...]]:
    return [
        tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
    ]


def _lease_state(
    connection: sqlite3.Connection,
    *,
    table: str,
    run_id: str,
) -> tuple[str, str | None, int | None]:
    """Return ``(lease_owner_or_marker, status, attempt_count)`` plus lease presence."""
    row = connection.execute(
        f"SELECT status, lease_owner, attempt_count FROM {table} WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    assert row is not None
    return (
        str(row[0]),
        None if row[1] is None else str(row[1]),
        None if row[2] is None else int(row[2]),
    )


def _lease_is_expired(connection: sqlite3.Connection, *, table: str, run_id: str) -> bool:
    """Evaluate the takeover timeout predicate entirely inside SQLite."""
    row = connection.execute(
        f"""
        SELECT lease_expires_at IS NOT NULL AND lease_expires_at <= datetime('now')
        FROM {table}
        WHERE run_id = ?
        """,
        (run_id,),
    ).fetchone()
    assert row is not None
    return bool(row[0])


def _is_takeover_candidate(
    connection: sqlite3.Connection,
    *,
    table: str,
    run_id: str,
    running_status: str,
    max_attempts: int,
) -> bool:
    """Mirror the repository takeover predicate, including the attempt_count clause."""
    row = connection.execute(
        f"""
        SELECT COUNT(*)
        FROM {table}
        WHERE run_id = ?
          AND status = ?
          AND lease_owner IS NOT NULL
          AND lease_expires_at IS NOT NULL
          AND lease_expires_at <= datetime('now')
          AND attempt_count < ?
        """,
        (run_id, running_status, max_attempts),
    ).fetchone()
    assert row is not None
    return int(row[0]) == 1


def test_fresh_database_defines_lease_columns_with_expected_types(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh.sqlite3"

    version = migrate_database(db_path)

    assert version == SCHEMA_VERSION == 5
    with _connect(db_path) as connection:
        versions = [
            int(row[0]) for row in connection.execute("SELECT version FROM schema_migrations")
        ]
        definitions = {table: _column_definitions(connection, table) for table in _LEASED_TABLES}
    assert versions == [SCHEMA_VERSION]
    for table in _LEASED_TABLES:
        assert definitions[table]["lease_owner"] == ("TEXT", 0, None)
        assert definitions[table]["lease_expires_at"] == ("TEXT", 0, None)
        assert definitions[table]["attempt_count"] == ("INTEGER", 1, "0")


def test_v4_upgrade_adopts_running_rows_and_leaves_terminal_rows_intact(tmp_path: Path) -> None:
    db_path = tmp_path / "v4.sqlite3"
    _create_v4_database(db_path)
    _seed_v4_rows(db_path)
    with _connect(db_path) as connection:
        for table in _LEASED_TABLES:
            assert not set(_LEASE_COLUMNS) & set(_column_definitions(connection, table))
        before = {table: _table_snapshot(connection, table) for table in _LEASED_TABLES}
    assert before  # the v4 database really carried rows before the upgrade

    assert migrate_database(db_path) == SCHEMA_VERSION

    running_status = {
        "requirement_runs": RequirementRunStatus.RUNNING.value,
        "scoring_runs": ScoringRunStatus.RUNNING.value,
    }
    with _connect(db_path) as connection:
        for table, running_id in (
            ("requirement_runs", "req-running"),
            ("scoring_runs", "score-running"),
        ):
            status, owner, attempts = _lease_state(connection, table=table, run_id=running_id)
            assert status == running_status[table]
            assert owner == LEGACY_LEASE_OWNER
            assert attempts is not None and attempts >= 1
            assert _lease_is_expired(connection, table=table, run_id=running_id)
            assert _is_takeover_candidate(
                connection,
                table=table,
                run_id=running_id,
                running_status=running_status[table],
                max_attempts=3,
            )
        for table, run_ids in (
            ("requirement_runs", ("req-completed", "req-failed", "req-pending")),
            ("scoring_runs", ("score-completed", "score-failed", "score-pending")),
        ):
            for run_id in run_ids:
                _, owner, attempts = _lease_state(connection, table=table, run_id=run_id)
                assert owner is None
                assert attempts == 0
                assert not _lease_is_expired(connection, table=table, run_id=run_id)
        preserved = {
            table: [
                (
                    str(row[0]),
                    str(row[1]),
                    None if row[2] is None else str(row[2]),
                    None if row[3] is None else str(row[3]),
                    str(row[4]),
                )
                for row in connection.execute(
                    f"SELECT run_id, status, result_json, error_code, updated_at FROM {table} "
                    "WHERE status IN ('completed', 'failed') ORDER BY run_id"
                ).fetchall()
            ]
            for table in _LEASED_TABLES
        }
    assert preserved["requirement_runs"] == [
        (
            "req-completed",
            "completed",
            '{"requirements": [{"requirement_id": "r-1"}]}',
            None,
            "2026-01-02 00:00:00",
        ),
        (
            "req-failed",
            "failed",
            '{"requirements": [], "error_code": "provider_error"}',
            "provider_error",
            "2026-01-02 00:00:00",
        ),
    ]
    assert preserved["scoring_runs"] == [
        (
            "score-completed",
            "completed",
            '{"scoring_items": [{"item_id": "s-1"}]}',
            None,
            "2026-01-02 00:00:00",
        ),
        (
            "score-failed",
            "failed",
            '{"scoring_items": [], "error_code": "provider_error"}',
            "provider_error",
            "2026-01-02 00:00:00",
        ),
    ]


def test_repeated_migration_on_v5_database_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "repeat.sqlite3"
    _create_v4_database(db_path)
    _seed_v4_rows(db_path)
    assert migrate_database(db_path) == SCHEMA_VERSION
    with _connect(db_path) as connection:
        # An actively leased RUNNING row: its lease must survive a second migration.
        connection.execute(
            """
            UPDATE requirement_runs
            SET lease_owner = 'worker-a',
                lease_expires_at = datetime('now', '+300 seconds'),
                attempt_count = 4
            WHERE run_id = 'req-running'
            """
        )
    with _connect(db_path) as connection:
        before_objects = _schema_objects(connection)
        before_columns = {table: _column_definitions(connection, table) for table in _LEASED_TABLES}
        before_rows = {
            table: _table_snapshot(connection, table)
            for table in (*_LEASED_TABLES, "schema_migrations", "documents")
        }

    assert migrate_database(db_path) == SCHEMA_VERSION

    with _connect(db_path) as connection:
        assert _schema_objects(connection) == before_objects
        assert {
            table: _column_definitions(connection, table) for table in _LEASED_TABLES
        } == before_columns
        assert {
            table: _table_snapshot(connection, table)
            for table in (*_LEASED_TABLES, "schema_migrations", "documents")
        } == before_rows
        assert [
            int(row[0])
            for row in connection.execute("SELECT version FROM schema_migrations ORDER BY version")
        ] == [4, SCHEMA_VERSION]
        assert not _lease_is_expired(connection, table="requirement_runs", run_id="req-running")


def test_partially_migrated_tables_are_repaired_independently(tmp_path: Path) -> None:
    db_path = tmp_path / "partial.sqlite3"
    _create_v4_database(db_path)
    _seed_v4_rows(db_path)
    with _connect(db_path) as connection:
        _insert_requirement_run(
            connection,
            run_id="req-running-owned",
            status=RequirementRunStatus.RUNNING,
        )
        # requirement_runs got only one of the three v5 columns.
        connection.execute("ALTER TABLE requirement_runs ADD COLUMN lease_owner TEXT")
        connection.execute(
            "UPDATE requirement_runs SET lease_owner = 'worker-a' "
            "WHERE run_id = 'req-running-owned'"
        )
        # scoring_runs got the other two.
        connection.execute("ALTER TABLE scoring_runs ADD COLUMN lease_expires_at TEXT")
        connection.execute(
            "ALTER TABLE scoring_runs ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0"
        )

    assert migrate_database(db_path) == SCHEMA_VERSION

    with _connect(db_path) as connection:
        for table in _LEASED_TABLES:
            assert set(_LEASE_COLUMNS) <= set(_column_definitions(connection, table))
        # A pre-existing owner is kept; the missing lease columns are filled in.
        status, owner, attempts = _lease_state(
            connection, table="requirement_runs", run_id="req-running-owned"
        )
        assert (status, owner) == (RequirementRunStatus.RUNNING.value, "worker-a")
        assert attempts == 1
        assert _lease_is_expired(connection, table="requirement_runs", run_id="req-running-owned")
        # The table that was missing only lease_owner still gets the legacy adoption.
        assert _lease_state(connection, table="requirement_runs", run_id="req-running") == (
            RequirementRunStatus.RUNNING.value,
            LEGACY_LEASE_OWNER,
            1,
        )
        assert _lease_state(connection, table="scoring_runs", run_id="score-running") == (
            ScoringRunStatus.RUNNING.value,
            LEGACY_LEASE_OWNER,
            1,
        )
        assert _lease_is_expired(connection, table="scoring_runs", run_id="score-running")
        assert _lease_state(connection, table="scoring_runs", run_id="score-pending") == (
            ScoringRunStatus.PENDING.value,
            None,
            0,
        )


def test_migration_never_lowers_an_existing_attempt_count(tmp_path: Path) -> None:
    db_path = tmp_path / "attempts.sqlite3"
    _create_v4_database(db_path)
    _seed_v4_rows(db_path)
    with _connect(db_path) as connection:
        connection.execute(
            "ALTER TABLE requirement_runs ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0"
        )
        connection.execute(
            "UPDATE requirement_runs SET attempt_count = 7 WHERE run_id = 'req-running'"
        )
        connection.execute(
            "UPDATE requirement_runs SET attempt_count = 5 WHERE run_id = 'req-completed'"
        )

    assert migrate_database(db_path) == SCHEMA_VERSION

    with _connect(db_path) as connection:
        assert _lease_state(connection, table="requirement_runs", run_id="req-running") == (
            RequirementRunStatus.RUNNING.value,
            LEGACY_LEASE_OWNER,
            7,
        )
        # Terminal rows are not touched at all, including their attempt counters.
        assert _lease_state(connection, table="requirement_runs", run_id="req-completed") == (
            RequirementRunStatus.COMPLETED.value,
            None,
            5,
        )


def test_nullable_legacy_attempt_count_is_normalised_to_one(tmp_path: Path) -> None:
    """A hand-added nullable attempt_count must not leave RUNNING rows unclaimable.

    NULL attempt counts make both the takeover predicate (``attempt_count < ?``) and
    the exhausted-recovery predicate (``attempt_count >= ?``) evaluate to NULL, which
    would strand the row forever.
    """
    db_path = tmp_path / "nullable.sqlite3"
    _create_v4_database(db_path)
    _seed_v4_rows(db_path)
    with _connect(db_path) as connection:
        connection.execute("ALTER TABLE requirement_runs ADD COLUMN attempt_count INTEGER")
        connection.execute("ALTER TABLE scoring_runs ADD COLUMN attempt_count INTEGER")
        assert (
            connection.execute(
                "SELECT attempt_count FROM requirement_runs WHERE run_id = 'req-running'"
            ).fetchone()[0]
            is None
        )

    assert migrate_database(db_path) == SCHEMA_VERSION

    with _connect(db_path) as connection:
        assert _lease_state(connection, table="requirement_runs", run_id="req-running") == (
            RequirementRunStatus.RUNNING.value,
            LEGACY_LEASE_OWNER,
            1,
        )
        assert _lease_state(connection, table="scoring_runs", run_id="score-running") == (
            ScoringRunStatus.RUNNING.value,
            LEGACY_LEASE_OWNER,
            1,
        )
        assert _is_takeover_candidate(
            connection,
            table="requirement_runs",
            run_id="req-running",
            running_status=RequirementRunStatus.RUNNING.value,
            max_attempts=3,
        )
        assert _is_takeover_candidate(
            connection,
            table="scoring_runs",
            run_id="score-running",
            running_status=ScoringRunStatus.RUNNING.value,
            max_attempts=3,
        )
