"""Immutable execution context and audit metadata."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from collections.abc import Mapping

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


def execution_context_to_json(context: ExecutionContext) -> dict[str, object]:
    return {
        "project_id": context.project_id,
        "request_id": context.request_id,
        "mode": context.mode.value,
        "data_level": context.data_level.value,
        "allowed_providers": [provider.value for provider in context.allowed_providers],
        "network_egress_policy": context.network_egress_policy.value,
        "tracing_policy": context.tracing_policy.value,
        "export_approval_policy": context.export_approval_policy.value,
        "retention_days": context.retention_policy.days,
    }


def execution_context_from_json(payload: Mapping[str, object]) -> ExecutionContext:
    project_id = _require_str(payload, "project_id")
    request_id = _require_str(payload, "request_id")
    mode = DeploymentMode(_require_str(payload, "mode"))
    data_level = DataLevel(_require_str(payload, "data_level"))
    allowed_providers_raw = payload.get("allowed_providers")
    if not isinstance(allowed_providers_raw, list) or not allowed_providers_raw:
        raise ValueError("allowed_providers must be a non-empty list")
    allowed_providers = tuple(
        ProviderKind(_require_text(provider, "allowed_providers"))
        for provider in allowed_providers_raw
    )
    network_egress_policy = NetworkEgressPolicy(
        _require_str(payload, "network_egress_policy")
    )
    tracing_policy = TracingPolicy(_require_str(payload, "tracing_policy"))
    export_approval_policy = ExportApprovalPolicy(
        _require_str(payload, "export_approval_policy")
    )
    retention_days_raw = payload.get("retention_days")
    if not isinstance(retention_days_raw, int) or retention_days_raw <= 0:
        raise ValueError("retention_days must be a positive integer")
    return ExecutionContext(
        project_id=project_id,
        request_id=request_id,
        mode=mode,
        data_level=data_level,
        allowed_providers=allowed_providers,
        network_egress_policy=network_egress_policy,
        tracing_policy=tracing_policy,
        export_approval_policy=export_approval_policy,
        retention_policy=RetentionPolicy(retention_days_raw),
    )


def _require_str(payload: Mapping[str, object], key: str) -> str:
    value = payload.get(key)
    return _require_text(value, key)


def _require_text(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    return value.strip()
