"""Audit events for export approval and project deletion.

The audit trail is metadata only. AGENTS.md section 10 allows ids, states, action codes
and error types, and forbids document text, prompts, provider responses and secrets, so
the detail payload is restricted to scalars and is length capped below.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .types import DataLevel, DeploymentMode

# Values longer than this are rejected instead of truncated: a long value in an audit
# detail is a sign that content is leaking into the trail, not something to silently cut.
AUDIT_DETAIL_MAX_VALUE_LENGTH = 120

# No authentication layer exists in this repository yet, so an actor identity cannot be
# derived from the request. The trail records this fixed placeholder instead of inventing
# a user, and docs/security.md states the limitation.
AUDIT_ACTOR_UNAUTHENTICATED = "unauthenticated-api-client"

AuditDetail = dict[str, str | int | bool]


class AuditAction(StrEnum):
    PROJECT_DELETE = "PROJECT_DELETE"
    PROJECT_EXPORT = "PROJECT_EXPORT"
    RESPONSE_MATRIX_REVIEW = "RESPONSE_MATRIX_REVIEW"


class AuditResult(StrEnum):
    STARTED = "STARTED"
    SUCCEEDED = "SUCCEEDED"
    DENIED = "DENIED"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class AuditEventRecord:
    event_id: str
    project_id: str
    request_id: str
    actor: str
    action: AuditAction
    result: AuditResult
    deployment_mode: DeploymentMode
    data_level: DataLevel
    detail: AuditDetail
    created_at: str
    updated_at: str
    # True once retention moved the event into cold storage. The event stays readable; the
    # flag only tells a reader which table answered.
    archived: bool = False


def validate_audit_detail(detail: AuditDetail) -> AuditDetail:
    """Reject anything that is not a short scalar before it reaches the audit table."""
    for key, value in detail.items():
        if not key or not key.strip():
            raise ValueError("audit detail keys must be non-empty")
        if isinstance(value, bool | int):
            continue
        if isinstance(value, str):
            if len(value) > AUDIT_DETAIL_MAX_VALUE_LENGTH:
                raise ValueError(f"audit detail value for {key!r} is too long to be metadata")
            continue
        raise ValueError(f"audit detail value for {key!r} must be a string, int or bool")
    return dict(detail)
