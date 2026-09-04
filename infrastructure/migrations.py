"""SQLite migrations for local integration tests and demo runs."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from domain.document import (
    AnalysisRunStatus,
    OcrTaskStatus,
    RequirementRunStatus,
    ScoringRunStatus,
    TechnicalParameterRunStatus,
)
from domain.requirements import ReviewAgentRunStatus

SCHEMA_VERSION = 21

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

CREATE TABLE IF NOT EXISTS technical_parameter_runs (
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

CREATE TABLE IF NOT EXISTS analysis_runs (
    run_id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    operation_name TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    stages_json TEXT NOT NULL,
    result_json TEXT,
    error_code TEXT,
    error_message TEXT,
    created_sequence INTEGER,
    lease_owner TEXT,
    lease_expires_at TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    execution_context_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(project_id, operation_name, idempotency_key)
);

CREATE TABLE IF NOT EXISTS review_agent_runs (
    run_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    operation_name TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT,
    error_code TEXT,
    error_message TEXT,
    execution_context_json TEXT,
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

CREATE TABLE IF NOT EXISTS technical_parameter_items (
    parameter_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    technical_parameter_run_id TEXT NOT NULL
        REFERENCES technical_parameter_runs(run_id) ON DELETE CASCADE,
    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(project_id, parameter_id)
);

CREATE INDEX IF NOT EXISTS idx_technical_parameter_items_project
ON technical_parameter_items(project_id, created_at DESC, parameter_id DESC);

CREATE TABLE IF NOT EXISTS response_matrix_items (
    matrix_item_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    requirement_id TEXT NOT NULL REFERENCES requirement_items(requirement_id) ON DELETE CASCADE,
    payload_json TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(project_id, requirement_id)
);

CREATE INDEX IF NOT EXISTS idx_response_matrix_project
ON response_matrix_items(project_id, updated_at DESC, matrix_item_id DESC);

-- Append-only review history for response matrix items. Rows record who moved an item
-- between review states and why, and are never updated or deleted, so a rejected or
-- reopened decision stays auditable. Only ids, states, the reviewer identity, the
-- request id and the reviewer's own comment are stored: no document text, no provider
-- output.
CREATE TABLE IF NOT EXISTS response_matrix_reviews (
    review_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    matrix_item_id TEXT NOT NULL
        REFERENCES response_matrix_items(matrix_item_id) ON DELETE CASCADE,
    previous_status TEXT NOT NULL,
    new_status TEXT NOT NULL,
    reviewer_id TEXT NOT NULL,
    review_comment TEXT,
    request_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_response_matrix_reviews_item
ON response_matrix_reviews(project_id, matrix_item_id, created_at DESC);

CREATE TABLE IF NOT EXISTS review_suggestions (
    suggestion_id TEXT PRIMARY KEY,
    review_agent_run_id TEXT NOT NULL REFERENCES review_agent_runs(run_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    matrix_item_id TEXT NOT NULL REFERENCES response_matrix_items(matrix_item_id) ON DELETE CASCADE,
    reason_code TEXT NOT NULL,
    suggested_action TEXT NOT NULL,
    message TEXT NOT NULL,
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    validation_rule_code TEXT,
    validation_rule_status TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_review_suggestions_project
ON review_suggestions(project_id, created_at DESC, suggestion_id DESC);

CREATE INDEX IF NOT EXISTS idx_review_suggestions_run
ON review_suggestions(project_id, review_agent_run_id, created_at, suggestion_id);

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
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    email TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS project_members (
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (project_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_project_members_user ON project_members(user_id, project_id);
CREATE INDEX IF NOT EXISTS idx_project_members_project ON project_members(project_id, role);
CREATE TABLE IF NOT EXISTS export_runs (
    export_run_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    export_type TEXT NOT NULL,
    export_mode TEXT NOT NULL,
    status TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    idempotency_key TEXT,
    snapshot_version TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    artifact_id TEXT,
    safe_error_code TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_export_runs_idempotency
ON export_runs(project_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_export_runs_project
ON export_runs(project_id, status, created_at DESC);
CREATE TABLE IF NOT EXISTS export_artifacts (
    artifact_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    export_run_id TEXT NOT NULL REFERENCES export_runs(export_run_id) ON DELETE CASCADE,
    file_name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    storage_key TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    created_by TEXT,
    scan_status TEXT NOT NULL DEFAULT 'NOT_SCANNED',
    scanner_name TEXT,
    scanner_version TEXT,
    scan_started_at TEXT,
    scan_completed_at TEXT,
    scan_error_code TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TEXT
);
CREATE TABLE IF NOT EXISTS task_runs (
    task_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    task_type TEXT NOT NULL,
    status TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    request_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    provider_name TEXT,
    provider_operation TEXT,
    input_snapshot_id TEXT,
    input_hash TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    execution_context_json TEXT NOT NULL DEFAULT '{}',
    execution_context_hash TEXT NOT NULL,
    checkpoint_json TEXT NOT NULL DEFAULT '{}',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    next_retry_at TEXT,
    started_at TEXT,
    heartbeat_at TEXT,
    lease_owner TEXT,
    lease_expires_at TEXT,
    lease_version INTEGER NOT NULL DEFAULT 0,
    completed_at TEXT,
    failed_at TEXT,
    error_code TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(project_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_task_runs_ready
ON task_runs(status, next_retry_at, created_at);
CREATE INDEX IF NOT EXISTS idx_task_runs_project
ON task_runs(project_id, created_at DESC, task_id DESC);
"""


def migrate_database(db_path: Path) -> int:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(MIGRATION_SQL)
        _ensure_requirement_run_created_sequence(connection)
        _ensure_scoring_run_created_sequence(connection)
        _ensure_technical_parameter_run_created_sequence(connection)
        _ensure_analysis_run_created_sequence(connection)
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
        _ensure_run_lease_columns(
            connection,
            table="technical_parameter_runs",
            running_status=TechnicalParameterRunStatus.RUNNING.value,
        )
        _ensure_run_lease_columns(
            connection,
            table="analysis_runs",
            running_status=AnalysisRunStatus.RUNNING.value,
        )
        _ensure_review_agent_tables(connection)
        _ensure_analysis_run_execution_context_column(connection)
        _ensure_ocr_task_columns(connection)
        _ensure_response_matrix_version_column(connection)
        _ensure_artifact_scan_columns(connection)
        _ensure_export_artifact_actor_column(connection)
        _ensure_task_run_columns(connection)
        _ensure_user_email_column(connection)
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (?)",
            (SCHEMA_VERSION,),
        )
    return SCHEMA_VERSION


_ARTIFACT_SCAN_COLUMNS = (
    ("scan_status", "TEXT NOT NULL DEFAULT 'NOT_SCANNED'"),
    ("scanner_name", "TEXT"),
    ("scanner_version", "TEXT"),
    ("scan_started_at", "TEXT"),
    ("scan_completed_at", "TEXT"),
    ("scan_error_code", "TEXT"),
)


def _ensure_artifact_scan_columns(connection: sqlite3.Connection) -> None:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(export_artifacts)")}
    for column_name, column_type in _ARTIFACT_SCAN_COLUMNS:
        if column_name not in columns:
            connection.execute(
                f"ALTER TABLE export_artifacts ADD COLUMN {column_name} {column_type}"
            )


def _ensure_export_artifact_actor_column(connection: sqlite3.Connection) -> None:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(export_artifacts)")}
    if "created_by" not in columns:
        connection.execute("ALTER TABLE export_artifacts ADD COLUMN created_by TEXT")
    connection.execute(
        """
        UPDATE export_artifacts
        SET created_by = (
            SELECT requested_by
            FROM export_runs
            WHERE export_runs.export_run_id = export_artifacts.export_run_id
        )
        WHERE created_by IS NULL
        """
    )


_TASK_RUN_COLUMNS = (
    ("request_fingerprint", "TEXT NOT NULL DEFAULT ''"),
    ("execution_context_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("execution_context_hash", "TEXT NOT NULL DEFAULT ''"),
    ("lease_owner", "TEXT"),
    ("lease_expires_at", "TEXT"),
    ("lease_version", "INTEGER NOT NULL DEFAULT 0"),
)


def _ensure_task_run_columns(connection: sqlite3.Connection) -> None:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(task_runs)")}
    for column_name, column_type in _TASK_RUN_COLUMNS:
        if column_name not in columns:
            connection.execute(f"ALTER TABLE task_runs ADD COLUMN {column_name} {column_type}")
    connection.execute(
        """
        UPDATE task_runs
        SET request_fingerprint = CASE
                WHEN request_fingerprint = '' THEN lower(hex(randomblob(32)))
                ELSE request_fingerprint
            END,
            execution_context_hash = CASE
                WHEN execution_context_hash = '' THEN lower(hex(randomblob(32)))
                ELSE execution_context_hash
            END
        WHERE request_fingerprint = '' OR execution_context_hash = ''
        """
    )
    connection.execute(
        """
        UPDATE task_runs
        SET lease_owner = COALESCE(lease_owner, ?),
            lease_expires_at = COALESCE(lease_expires_at, datetime('now'))
        WHERE status = 'RUNNING'
        """,
        (LEGACY_LEASE_OWNER,),
    )


def _ensure_user_email_column(connection: sqlite3.Connection) -> None:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(users)").fetchall()}
    if "email" not in columns:
        connection.execute("ALTER TABLE users ADD COLUMN email TEXT")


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


def _ensure_technical_parameter_run_created_sequence(connection: sqlite3.Connection) -> None:
    columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(technical_parameter_runs)").fetchall()
    }
    if "created_sequence" not in columns:
        connection.execute(
            "ALTER TABLE technical_parameter_runs ADD COLUMN created_sequence INTEGER"
        )
    connection.execute(
        """
        UPDATE technical_parameter_runs
        SET created_sequence = rowid
        WHERE created_sequence IS NULL
        """
    )


_RUN_LEASE_COLUMNS = (
    ("lease_owner", "TEXT"),
    ("lease_expires_at", "TEXT"),
    ("attempt_count", "INTEGER NOT NULL DEFAULT 0"),
)


def _ensure_analysis_run_created_sequence(connection: sqlite3.Connection) -> None:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(analysis_runs)").fetchall()}
    if "created_sequence" not in columns:
        connection.execute("ALTER TABLE analysis_runs ADD COLUMN created_sequence INTEGER")
    connection.execute(
        """
        UPDATE analysis_runs
        SET created_sequence = rowid
        WHERE created_sequence IS NULL
        """
    )


_LEASED_RUN_TABLES = frozenset(
    {"requirement_runs", "scoring_runs", "technical_parameter_runs", "analysis_runs"}
)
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


def _ensure_analysis_run_execution_context_column(connection: sqlite3.Connection) -> None:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(analysis_runs)").fetchall()}
    if "execution_context_json" not in columns:
        connection.execute("ALTER TABLE analysis_runs ADD COLUMN execution_context_json TEXT")


def _ensure_review_agent_tables(connection: sqlite3.Connection) -> None:
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(review_agent_runs)").fetchall()
    }
    if "execution_context_json" not in columns:
        connection.execute("ALTER TABLE review_agent_runs ADD COLUMN execution_context_json TEXT")
    connection.execute(
        """
        UPDATE review_agent_runs
        SET status = ?
        WHERE status = ?
        """,
        (ReviewAgentRunStatus.FAILED.value, ReviewAgentRunStatus.RUNNING.value),
    )


def _ensure_response_matrix_version_column(connection: sqlite3.Connection) -> None:
    """Add the optimistic-lock column to databases created before schema version 11.

    Rows written before the column existed have no version, so they are adopted at 1:
    the first conditional update then has a token to compare against instead of
    silently overwriting a concurrent review decision.
    """
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(response_matrix_items)").fetchall()
    }
    if "version" not in columns:
        connection.execute(
            "ALTER TABLE response_matrix_items ADD COLUMN version INTEGER NOT NULL DEFAULT 1"
        )
    connection.execute("UPDATE response_matrix_items SET version = 1 WHERE version IS NULL")
