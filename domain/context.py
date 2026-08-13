"""Immutable execution context and audit metadata."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from .types import (
    DataLevel,
    DeploymentMode,
    ExportApprovalPolicy,
    NetworkEgressPolicy,
    PolicyAction,
    ProviderKind,
    TracingPolicy,
)


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """Short-term retention policy expressed in days."""

    days: int

    def __post_init__(self) -> None:
        if self.days <= 0:
            raise ValueError("retention days must be positive")

    @property
    def duration(self) -> timedelta:
        return timedelta(days=self.days)


@dataclass(frozen=True, slots=True)
class PolicyAuditMetadata:
    """Non-content audit metadata for policy decisions."""

    action: PolicyAction
    project_id: str
    request_id: str
    mode: DeploymentMode
    data_level: DataLevel
    allowed_providers: tuple[ProviderKind, ...]
    network_egress_policy: NetworkEgressPolicy
    tracing_policy: TracingPolicy
    export_approval_policy: ExportApprovalPolicy
    retention_policy: RetentionPolicy


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Immutable execution context derived from policy decisions."""

    project_id: str
    request_id: str
    mode: DeploymentMode
    data_level: DataLevel
    allowed_providers: tuple[ProviderKind, ...]
    network_egress_policy: NetworkEgressPolicy
    tracing_policy: TracingPolicy
    export_approval_policy: ExportApprovalPolicy
    retention_policy: RetentionPolicy

    def __post_init__(self) -> None:
        if not self.project_id.strip():
            raise ValueError("project_id must be a non-empty string")
        if not self.request_id.strip():
            raise ValueError("request_id must be a non-empty string")
        if not self.allowed_providers:
            raise ValueError("allowed_providers must not be empty")
        if any(not isinstance(provider, ProviderKind) for provider in self.allowed_providers):
            raise ValueError("allowed_providers must contain only ProviderKind values")
        if self.mode is DeploymentMode.PUBLIC_DEMO:
            if self.network_egress_policy is not NetworkEgressPolicy.PUBLIC_AND_INTERNAL:
                raise ValueError(
                    "PUBLIC_DEMO contexts must use PUBLIC_AND_INTERNAL network egress policy"
                )
            if self.tracing_policy is not TracingPolicy.PUBLIC_ALLOWED:
                raise ValueError("PUBLIC_DEMO contexts must allow public tracing")
            if self.export_approval_policy is not ExportApprovalPolicy.OPTIONAL:
                raise ValueError("PUBLIC_DEMO contexts must use OPTIONAL export approval policy")
        elif self.mode is DeploymentMode.PRIVATE:
            if self.network_egress_policy is not NetworkEgressPolicy.INTERNAL_ONLY:
                raise ValueError("PRIVATE contexts must use INTERNAL_ONLY network egress policy")
            if self.tracing_policy is not TracingPolicy.INTERNAL_ONLY:
                raise ValueError("PRIVATE contexts must use INTERNAL_ONLY tracing policy")
            if self.export_approval_policy is not ExportApprovalPolicy.REQUIRED:
                raise ValueError("PRIVATE contexts must use REQUIRED export approval policy")

    def audit_metadata(self, action: PolicyAction) -> PolicyAuditMetadata:
        return PolicyAuditMetadata(
            action=action,
            project_id=self.project_id,
            request_id=self.request_id,
            mode=self.mode,
            data_level=self.data_level,
            allowed_providers=self.allowed_providers,
            network_egress_policy=self.network_egress_policy,
            tracing_policy=self.tracing_policy,
            export_approval_policy=self.export_approval_policy,
            retention_policy=self.retention_policy,
        )
