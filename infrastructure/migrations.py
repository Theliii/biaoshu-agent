"""SQLite migrations for local integration tests and demo runs."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from domain.document import OcrTaskStatus, RequirementRunStatus, ScoringRunStatus

SCHEMA_VERSION = 10

LEGACY_LEASE_OWNER = "legacy"

# How long a connection waits for SQLite's database-level write lock before giving up
# with ``OperationalError: database is locked``. The value equals the sqlite3 module
# default and is stated explicitly so the lock-wait budget is a deliberate setting
# instead of an implicit library default. Every write here is a short single-statement
# transaction, so waiting inside the driver's busy handler is sufficient and no
# application-level retry loop is added on top of it.
SQLITE_BUSY_TIMEOUT_SECONDS = 5.0


MIGRATION_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    data_level TEXT NOT NULL,
    deployment_mode TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS documents (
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

CREATE UNIQUE INDEX IF NOT EXISTS idx_documents_project_checksum
ON documents(project_id, checksum);

CREATE TABLE IF NOT EXISTS parse_tasks (
    task_id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    status TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    error_type TEXT,
    error_message TEXT,
    retryable INTEGER NOT NULL DEFAULT 0,
    parser_name TEXT,
    parser_version TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(document_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS ocr_tasks (
    task_id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    source_parse_task_id TEXT NOT NULL REFERENCES parse_tasks(task_id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    retryable INTEGER NOT NULL DEFAULT 0,
    provider_name TEXT,
    provider_version TEXT,
    result_json TEXT,
    lease_owner TEXT,
    lease_expires_at TEXT,
    execution_context_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(document_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS document_blocks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    page_number INTEGER NOT NULL,
    block_id TEXT NOT NULL,
    block_type TEXT NOT NULL,
    text TEXT NOT NULL,
    bounding_box_json TEXT,
    parser_name TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(document_id, block_id)
);

CREATE TABLE IF NOT EXISTS document_tables (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    table_id TEXT NOT NULL,
    page_number INTEGER NOT NULL,
    rows_json TEXT NOT NULL,
    cells_json TEXT NOT NULL,
    bounding_box_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(document_id, table_id)
);

CREATE TABLE IF NOT EXISTS requirement_runs (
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
    lease_owner TEXT,
    lease_expires_at TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(project_id, operation_name, idempotency_key)
);

CREATE TABLE IF NOT EXISTS scoring_runs (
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
    lease_owner TEXT,
    lease_expires_at TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(project_id, operation_name, idempotency_key)
);

CREATE TABLE IF NOT EXISTS requirement_items (
    requirement_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    requirement_run_id TEXT NOT NULL REFERENCES requirement_runs(run_id) ON DELETE CASCADE,
    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(project_id, requirement_id)
);

CREATE INDEX IF NOT EXISTS idx_requirement_items_project
ON requirement_items(project_id, created_at DESC, requirement_id DESC);

CREATE TABLE IF NOT EXISTS response_matrix_items (
    matrix_item_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    requirement_id TEXT NOT NULL REFERENCES requirement_items(requirement_id) ON DELETE CASCADE,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(project_id, requirement_id)
);

CREATE INDEX IF NOT EXISTS idx_response_matrix_project
ON response_matrix_items(project_id, updated_at DESC, matrix_item_id DESC);

-- Audit trail for export approval decisions and project deletions. The table has no
-- foreign key to projects on purpose: a project delete purges every row the project
-- owns, and the record of that deletion has to outlive the project it describes.
-- Only ids, action codes, counts and policy metadata are stored here, never document
-- text, prompts or provider responses.
CREATE TABLE IF NOT EXISTS audit_events (
    event_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    result TEXT NOT NULL,
    deployment_mode TEXT NOT NULL,
    data_level TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_audit_events_project
ON audit_events(project_id, created_at DESC, event_id DESC);

CREATE INDEX IF NOT EXISTS idx_audit_events_action
ON audit_events(action, created_at DESC);

-- Cold storage for audit events that fell out of the retention window. Retention moves
-- rows here instead of deleting them, so the trail (in particular the record of a project
-- deletion) stays readable forever while the hot table stays small. Same columns as
-- audit_events plus the archival timestamp; event_id stays the primary key so re-running
-- the maintenance command can never duplicate an event.
CREATE TABLE IF NOT EXISTS audit_events_archive (
    event_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    result TEXT NOT NULL,
    deployment_mode TEXT NOT NULL,
    data_level TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_audit_events_archive_project
ON audit_events_archive(project_id, created_at DESC, event_id DESC);
"""


def migrate_database(db_path: Path) -> int:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(MIGRATION_SQL)
        _ensure_requirement_run_created_sequence(connection)
        _ensure_scoring_run_created_sequence(connection)
        _ensure_run_lease_columns(
            connection,
            table="requirement_runs",
            running_status=RequirementRunStatus.RUNNING.value,
        )
        _ensure_run_lease_columns(
            connection,
            table="scoring_runs",
            running_status=ScoringRunStatus.RUNNING.value,
        )
        _ensure_ocr_task_columns(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (?)",
            (SCHEMA_VERSION,),
        )
    return SCHEMA_VERSION


def _ensure_requirement_run_created_sequence(connection: sqlite3.Connection) -> None:
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(requirement_runs)").fetchall()
    }
    if "created_sequence" not in columns:
        connection.execute("ALTER TABLE requirement_runs ADD COLUMN created_sequence INTEGER")
    connection.execute(
        """
        UPDATE requirement_runs
        SET created_sequence = rowid
        WHERE created_sequence IS NULL
        """
    )


def _ensure_scoring_run_created_sequence(connection: sqlite3.Connection) -> None:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(scoring_runs)").fetchall()}
    if "created_sequence" not in columns:
        connection.execute("ALTER TABLE scoring_runs ADD COLUMN created_sequence INTEGER")
    connection.execute(
        """
        UPDATE scoring_runs
        SET created_sequence = rowid
        WHERE created_sequence IS NULL
        """
    )


_RUN_LEASE_COLUMNS = (
    ("lease_owner", "TEXT"),
    ("lease_expires_at", "TEXT"),
    ("attempt_count", "INTEGER NOT NULL DEFAULT 0"),
)

_LEASED_RUN_TABLES = frozenset({"requirement_runs", "scoring_runs"})
_OCR_TASK_COLUMNS = (
    ("lease_owner", "TEXT"),
    ("lease_expires_at", "TEXT"),
    ("execution_context_json", "TEXT"),
)


def _ensure_run_lease_columns(
    connection: sqlite3.Connection,
    *,
    table: str,
    running_status: str,
) -> None:
    """Add the lease/attempt columns used by RUNNING recovery, then adopt legacy rows.

    Rows that were already RUNNING before this migration have no lease, so nothing
    could ever fence or finish them. They are backfilled with an immediately expired
    legacy lease, which makes them takeover candidates instead of permanent orphans.

    ``attempt_count`` is coalesced before the comparison because SQLite's scalar
    ``max()`` returns NULL for a NULL argument. A legacy database whose column was
    added without ``NOT NULL`` would otherwise keep NULL attempt counts, and both the
    takeover predicate (``attempt_count < ?``) and the exhausted-recovery predicate
    (``attempt_count >= ?``) evaluate to NULL for such rows, stranding them forever.
    """
    if table not in _LEASED_RUN_TABLES:
        raise ValueError(f"unsupported leased run table: {table}")
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}
    for column_name, column_type in _RUN_LEASE_COLUMNS:
        if column_name not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column_name} {column_type}")
    connection.execute(
        f"""
        UPDATE {table}
        SET lease_owner = COALESCE(lease_owner, ?),
            lease_expires_at = COALESCE(lease_expires_at, datetime('now')),
            attempt_count = MAX(COALESCE(attempt_count, 0), 1)
        WHERE status = ?
        """,
        (LEGACY_LEASE_OWNER, running_status),
    )


def _ensure_ocr_task_columns(connection: sqlite3.Connection) -> None:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(ocr_tasks)").fetchall()}
    for column_name, column_type in _OCR_TASK_COLUMNS:
        if column_name not in columns:
            connection.execute(f"ALTER TABLE ocr_tasks ADD COLUMN {column_name} {column_type}")
    connection.execute(
        """
        UPDATE ocr_tasks
        SET lease_owner = COALESCE(lease_owner, ?),
            lease_expires_at = COALESCE(lease_expires_at, datetime('now')),
            attempt_count = MAX(COALESCE(attempt_count, 0), 1)
        WHERE status = ?
        """,
        (LEGACY_LEASE_OWNER, OcrTaskStatus.RUNNING.value),
    )
