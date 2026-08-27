"""Audit retention and archival.

AGENTS.md section 10 requires the audit trail to stay queryable and section 11 requires a
project delete to leave a record behind. Retention therefore never deletes an event: it
moves events that fell out of the retention window into cold storage, where the read route
still finds them. The hot table stays small, and no key event (project delete, export
approval grant or refusal) can be lost.

There is no scheduler, cron runner or background job framework in this repository, and one
is not invented here. Retention is an explicit maintenance operation exposed through
``cli.audit_retention``, the same shape as the existing ``cli.migrate`` deployment step.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from infrastructure.audit_repository import (
    AUDIT_ARCHIVE_BATCH_SIZE,
    AUDIT_ARCHIVE_MAX_BATCH_SIZE,
    AuditRepository,
)

AUDIT_RETENTION_ENV_VAR = "BID_AGENT_AUDIT_RETENTION_DAYS"

# A window shorter than a day would archive events that an operator is still triaging, and
# an unbounded window makes the setting meaningless.
AUDIT_RETENTION_MIN_DAYS = 1
AUDIT_RETENTION_MAX_DAYS = 3650

# Guards a runaway loop if the clock or the data moves under us. 200 batches at the default
# batch size is 100k events in one run, far beyond any realistic backlog.
AUDIT_ARCHIVE_MAX_BATCHES = 200


class AuditRetentionConfigError(RuntimeError):
    """Raised when the configured retention window cannot be trusted."""


@dataclass(frozen=True, slots=True)
class AuditRetentionConfig:
    retention_days: int
    batch_size: int = AUDIT_ARCHIVE_BATCH_SIZE

    def __post_init__(self) -> None:
        if self.retention_days < AUDIT_RETENTION_MIN_DAYS:
            raise AuditRetentionConfigError(
                f"{AUDIT_RETENTION_ENV_VAR} must be at least {AUDIT_RETENTION_MIN_DAYS}"
            )
        if self.retention_days > AUDIT_RETENTION_MAX_DAYS:
            raise AuditRetentionConfigError(
                f"{AUDIT_RETENTION_ENV_VAR} must not exceed {AUDIT_RETENTION_MAX_DAYS}"
            )
        if not 1 <= self.batch_size <= AUDIT_ARCHIVE_MAX_BATCH_SIZE:
            raise AuditRetentionConfigError(
                f"batch size must be between 1 and {AUDIT_ARCHIVE_MAX_BATCH_SIZE}"
            )


@dataclass(frozen=True, slots=True)
class AuditRetentionSummary:
    retention_days: int
    batch_size: int
    expired_before_run: int
    archived: int
    batches: int
    live_events: int
    archived_events: int
    dry_run: bool

    def as_payload(self) -> dict[str, object]:
        """Log-safe summary: counts and settings only, no ids, paths or content."""
        return {
            "retention_days": self.retention_days,
            "batch_size": self.batch_size,
            "expired_before_run": self.expired_before_run,
            "archived": self.archived,
            "batches": self.batches,
            "live_events": self.live_events,
            "archived_events": self.archived_events,
            "dry_run": self.dry_run,
        }


def build_audit_retention_config_from_environment(
    *,
    environment: Mapping[str, str] | None = None,
    batch_size: int = AUDIT_ARCHIVE_BATCH_SIZE,
) -> AuditRetentionConfig | None:
    """Build the retention config, or ``None`` when the deployment did not configure one.

    An unset window returns ``None`` rather than a default: guessing a retention period
    would move audit events an operator never agreed to move. Callers must treat ``None`` as
    "do nothing".
    """
    env = os.environ if environment is None else environment
    raw = env.get(AUDIT_RETENTION_ENV_VAR)
    if raw is None or not raw.strip():
        return None
    try:
        retention_days = int(raw.strip())
    except ValueError as exc:
        raise AuditRetentionConfigError(
            f"{AUDIT_RETENTION_ENV_VAR} must be an integer number of days"
        ) from exc
    return AuditRetentionConfig(retention_days=retention_days, batch_size=batch_size)


@dataclass(frozen=True, slots=True)
class AuditRetentionService:
    audit_repository: AuditRepository

    def archive_expired_events(
        self,
        *,
        config: AuditRetentionConfig,
        dry_run: bool = False,
    ) -> AuditRetentionSummary:
        """Move every expired event into the archive, batch by batch.

        Each batch is its own transaction, so an interrupted run leaves a consistent
        database and the next run simply continues. Re-running after everything is archived
        moves nothing, which makes the operation idempotent.
        """
        expired = self.audit_repository.count_expired_events(retention_days=config.retention_days)
        archived = 0
        batches = 0
        if not dry_run:
            while batches < AUDIT_ARCHIVE_MAX_BATCHES:
                moved = self.audit_repository.archive_expired_events(
                    retention_days=config.retention_days,
                    batch_size=config.batch_size,
                )
                if moved == 0:
                    break
                archived += moved
                batches += 1
        return AuditRetentionSummary(
            retention_days=config.retention_days,
            batch_size=config.batch_size,
            expired_before_run=expired,
            archived=archived,
            batches=batches,
            live_events=self.audit_repository.count_live_events(),
            archived_events=self.audit_repository.count_archived_events(),
            dry_run=dry_run,
        )
