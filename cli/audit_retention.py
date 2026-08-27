"""Run audit retention and archival as an explicit maintenance step.

The repository has no scheduler, cron runner or background job framework, so retention is
not pretended to happen automatically: an operator (or a deployment's own scheduler) invokes
this command, exactly like ``cli.migrate``. Nothing is deleted here - expired events move
into cold storage and stay readable through the audit read route.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from api.main import resolve_database_path
from application import (
    AuditRetentionConfig,
    AuditRetentionConfigError,
    AuditRetentionService,
    build_audit_retention_config_from_environment,
)
from infrastructure import AUDIT_ARCHIVE_BATCH_SIZE, AuditRepository


def run_audit_retention(
    *,
    data_dir: Path | str | None = None,
    retention_days: int | None = None,
    batch_size: int = AUDIT_ARCHIVE_BATCH_SIZE,
    dry_run: bool = False,
) -> dict[str, object]:
    """Archive expired audit events and return a log-safe result summary.

    An explicit ``retention_days`` wins over the environment. When neither is configured the
    command refuses instead of guessing a window: silently archiving on a made-up retention
    period would move audit an operator never agreed to move.
    """
    if retention_days is None:
        config = build_audit_retention_config_from_environment(batch_size=batch_size)
    else:
        config = AuditRetentionConfig(retention_days=retention_days, batch_size=batch_size)
    database_path = resolve_database_path(data_dir)
    if config is None:
        return {
            "action": "audit-retention",
            "database_filename": database_path.name,
            "result": "not_configured",
            "reason": "AUDIT_RETENTION_NOT_CONFIGURED",
            "archived": 0,
        }
    service = AuditRetentionService(audit_repository=AuditRepository(database_path))
    summary = service.archive_expired_events(config=config, dry_run=dry_run)
    return {
        "action": "audit-retention",
        "database_filename": database_path.name,
        "result": "succeeded",
        **summary.as_payload(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Archive audit events that fell outside the retention window."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Data directory holding the SQLite database. Defaults to BID_AGENT_DATA_DIR.",
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=None,
        help="Retention window in days. Defaults to BID_AGENT_AUDIT_RETENTION_DAYS.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=AUDIT_ARCHIVE_BATCH_SIZE,
        help="How many events one archival transaction moves.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report how many events are expired without moving anything.",
    )
    args = parser.parse_args()

    data_dir = args.data_dir or os.environ.get("BID_AGENT_DATA_DIR")
    try:
        result = run_audit_retention(
            data_dir=data_dir,
            retention_days=args.retention_days,
            batch_size=args.batch_size,
            dry_run=args.dry_run,
        )
    except AuditRetentionConfigError as exc:
        # A rejected window must be loud and must not archive anything.
        print(
            json.dumps(
                {
                    "action": "audit-retention",
                    "result": "rejected",
                    "reason": "AUDIT_RETENTION_INVALID_CONFIG",
                    "message": str(exc),
                    "archived": 0,
                },
                ensure_ascii=True,
                sort_keys=True,
            )
        )
        return 2
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0 if result["result"] == "succeeded" else 1


if __name__ == "__main__":
    raise SystemExit(main())
