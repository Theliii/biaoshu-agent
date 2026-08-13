"""Deterministic policy engine for mode selection and execution context creation."""

from __future__ import annotations

from dataclasses import dataclass

from .context import ExecutionContext, PolicyAuditMetadata, RetentionPolicy
from .types import (
    DataLevel,
    DeploymentMode,
    ExportApprovalPolicy,
    NetworkEgressPolicy,
    PolicyAction,
    PolicyErrorCode,
    ProviderKind,
    TracingPolicy,
)


@dataclass(frozen=True, slots=True)
class PolicyError:
    code: PolicyErrorCode
    message: str
    details: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PolicyDecision[T]:
    allowed: bool
    value: T | None
    error: PolicyError | None
    audit: PolicyAuditMetadata

    def unwrap(self) -> T:
        if not self.allowed or self.value is None:
            if self.error is None:
                raise RuntimeError("policy decision denied without error")
            raise PolicyViolationError(self.error)
        return self.value


class PolicyViolationError(RuntimeError):
    def __init__(self, error: PolicyError) -> None:
        super().__init__(f"{error.code}: {error.message}")
        self.error = error


class PolicyEngine:
    """Pure deterministic policy engine.

    The engine contains no network access, no model calls, and no external side effects.
    """

    _DEFAULT_PUBLIC_RETENTION_DAYS = 7
    _DEFAULT_PRIVATE_RETENTION_DAYS = 30
    _ALLOWED_PROVIDER_KINDS = (
        ProviderKind.LLM,
        ProviderKind.DOCUMENT_PARSER,
        ProviderKind.OCR,
        ProviderKind.EMBEDDING,
        ProviderKind.OBJECT_STORAGE,
        ProviderKind.VECTOR_STORE,
        ProviderKind.TRACE,
    )

    def build_execution_context(
        self,
        *,
        project_id: str,
        request_id: str,
        data_level: DataLevel,
        requested_mode: DeploymentMode | None = None,
        retention_days: int | None = None,
    ) -> PolicyDecision[ExecutionContext]:
        project_id_value = project_id.strip() if isinstance(project_id, str) else ""
        request_id_value = request_id.strip() if isinstance(request_id, str) else ""

        if not isinstance(data_level, DataLevel):
            return self._deny_context(
                project_id=project_id_value,
                request_id=request_id_value,
                data_level=DataLevel.PUBLIC,
                code=PolicyErrorCode.INVALID_DATA_LEVEL,
                message="data_level must be a valid DataLevel enum value.",
            )
        if requested_mode is not None and not isinstance(requested_mode, DeploymentMode):
            return self._deny_context(
                project_id=project_id_value,
                request_id=request_id_value,
                data_level=data_level,
                code=PolicyErrorCode.INVALID_REQUESTED_MODE,
                message="requested_mode must be a valid DeploymentMode enum value.",
            )
        if not project_id_value:
            return self._deny_context(
                project_id=project_id_value,
                request_id=request_id_value,
                data_level=data_level,
                code=PolicyErrorCode.INVALID_PROJECT_ID,
                message="project_id must be a non-empty string.",
            )
        if not request_id_value:
            return self._deny_context(
                project_id=project_id_value,
                request_id=request_id_value,
                data_level=data_level,
                code=PolicyErrorCode.INVALID_REQUEST_ID,
                message="request_id must be a non-empty string.",
            )

        mode_decision = self.resolve_mode(
            project_id=project_id_value,
            request_id=request_id_value,
            data_level=data_level,
            requested_mode=requested_mode,
        )
        if not mode_decision.allowed or mode_decision.value is None:
            return PolicyDecision(
                allowed=False,
                value=None,
                error=mode_decision.error,
                audit=mode_decision.audit,
            )

        mode = mode_decision.value
        default_retention_days = (
            self._DEFAULT_PUBLIC_RETENTION_DAYS
            if mode is DeploymentMode.PUBLIC_DEMO
            else self._DEFAULT_PRIVATE_RETENTION_DAYS
        )
        retention_days_value = default_retention_days if retention_days is None else retention_days
        if not isinstance(retention_days_value, int) or isinstance(retention_days_value, bool):
            return self._deny_context(
                project_id=project_id_value,
                request_id=request_id_value,
                data_level=data_level,
                mode=mode,
                code=PolicyErrorCode.INVALID_RETENTION_DAYS,
                message="retention_days must be a positive integer.",
            )
        if retention_days_value <= 0:
            return self._deny_context(
                project_id=project_id_value,
                request_id=request_id_value,
                data_level=data_level,
                mode=mode,
                code=PolicyErrorCode.INVALID_RETENTION_DAYS,
                message="retention_days must be positive.",
            )

        if mode is DeploymentMode.PUBLIC_DEMO:
            network_policy = NetworkEgressPolicy.PUBLIC_AND_INTERNAL
            tracing_policy = TracingPolicy.PUBLIC_ALLOWED
            export_policy = ExportApprovalPolicy.OPTIONAL
        else:
            network_policy = NetworkEgressPolicy.INTERNAL_ONLY
            tracing_policy = TracingPolicy.INTERNAL_ONLY
            export_policy = ExportApprovalPolicy.REQUIRED

        context = ExecutionContext(
            project_id=project_id_value,
            request_id=request_id_value,
            mode=mode,
            data_level=data_level,
            allowed_providers=self._ALLOWED_PROVIDER_KINDS,
            network_egress_policy=network_policy,
            tracing_policy=tracing_policy,
            export_approval_policy=export_policy,
            retention_policy=RetentionPolicy(retention_days_value),
        )
        return PolicyDecision(
            allowed=True,
            value=context,
            error=None,
            audit=context.audit_metadata(PolicyAction.BUILD_EXECUTION_CONTEXT),
        )

    def resolve_mode(
        self,
        *,
        project_id: str,
        request_id: str,
        data_level: DataLevel,
        requested_mode: DeploymentMode | None = None,
    ) -> PolicyDecision[DeploymentMode]:
        if not isinstance(data_level, DataLevel):
            return self._deny_mode(
                project_id=project_id,
                request_id=request_id,
                data_level=DataLevel.PUBLIC,
                code=PolicyErrorCode.INVALID_DATA_LEVEL,
                message="data_level must be a valid DataLevel enum value.",
            )
        if requested_mode is not None and not isinstance(requested_mode, DeploymentMode):
            return self._deny_mode(
                project_id=project_id,
                request_id=request_id,
                data_level=data_level,
                code=PolicyErrorCode.INVALID_REQUESTED_MODE,
                message="requested_mode must be a valid DeploymentMode enum value.",
            )

        mode = self._default_mode_for(data_level) if requested_mode is None else requested_mode
        audit = self._audit_stub(
            action=PolicyAction.BUILD_EXECUTION_CONTEXT,
            project_id=project_id,
            request_id=request_id,
            data_level=data_level,
            mode=mode,
        )

        if data_level is DataLevel.RESTRICTED:
            return PolicyDecision(
                allowed=False,
                value=None,
                error=PolicyError(
                    code=PolicyErrorCode.RESTRICTED_DATA_DENIED,
                    message="restricted data cannot be processed.",
                ),
                audit=audit,
            )
        if data_level is DataLevel.CONFIDENTIAL and mode is not DeploymentMode.PRIVATE:
            return PolicyDecision(
                allowed=False,
                value=None,
                error=PolicyError(
                    code=PolicyErrorCode.CONFIDENTIAL_DATA_REQUIRES_PRIVATE,
                    message="confidential data can only be routed to PRIVATE.",
                ),
                audit=audit,
            )
        if data_level is DataLevel.INTERNAL and mode is not DeploymentMode.PRIVATE:
            return PolicyDecision(
                allowed=False,
                value=None,
                error=PolicyError(
                    code=PolicyErrorCode.INTERNAL_DATA_REQUIRES_PRIVATE,
                    message="internal data can only be routed to PRIVATE.",
                ),
                audit=audit,
            )
        if data_level is DataLevel.PUBLIC and mode not in (
            DeploymentMode.PUBLIC_DEMO,
            DeploymentMode.PRIVATE,
        ):
            return PolicyDecision(
                allowed=False,
                value=None,
                error=PolicyError(
                    code=PolicyErrorCode.INVALID_REQUESTED_MODE,
                    message="requested mode is not supported for public data.",
                ),
                audit=audit,
            )

        return PolicyDecision(allowed=True, value=mode, error=None, audit=audit)

    def authorize_provider(
        self,
        *,
        context: ExecutionContext,
        provider_kind: ProviderKind,
    ) -> PolicyDecision[None]:
        audit = context.audit_metadata(PolicyAction.AUTHORIZE_PROVIDER)
        if (
            not isinstance(provider_kind, ProviderKind)
            or provider_kind not in context.allowed_providers
        ):
            return PolicyDecision(
                allowed=False,
                value=None,
                error=PolicyError(
                    code=PolicyErrorCode.PROVIDER_KIND_NOT_ALLOWED,
                    message=f"provider kind {provider_kind} is not allowed in this context.",
                ),
                audit=audit,
            )
        return PolicyDecision(allowed=True, value=None, error=None, audit=audit)

    def authorize_network_egress(
        self,
        *,
        context: ExecutionContext,
        target_is_internal: bool = False,
    ) -> PolicyDecision[None]:
        audit = context.audit_metadata(PolicyAction.AUTHORIZE_NETWORK_EGRESS)
        if context.network_egress_policy is NetworkEgressPolicy.DENY_ALL:
            return self._deny_from_context(
                context=context,
                action=PolicyAction.AUTHORIZE_NETWORK_EGRESS,
                code=PolicyErrorCode.PRIVATE_EGRESS_BLOCKED,
                message="network egress is blocked by policy.",
            )
        if (
            context.network_egress_policy is NetworkEgressPolicy.INTERNAL_ONLY
            and not target_is_internal
        ):
            return self._deny_from_context(
                context=context,
                action=PolicyAction.AUTHORIZE_NETWORK_EGRESS,
                code=PolicyErrorCode.PRIVATE_EGRESS_BLOCKED,
                message="network egress target is outside the internal-only boundary.",
            )
        return PolicyDecision(allowed=True, value=None, error=None, audit=audit)

    def authorize_tracing(self, *, context: ExecutionContext) -> PolicyDecision[None]:
        audit = context.audit_metadata(PolicyAction.AUTHORIZE_TRACING)
        if context.tracing_policy is TracingPolicy.DISABLED:
            return self._deny_from_context(
                context=context,
                action=PolicyAction.AUTHORIZE_TRACING,
                code=PolicyErrorCode.PRIVATE_TRACING_BLOCKED,
                message="tracing is disabled by policy.",
            )
        return PolicyDecision(allowed=True, value=None, error=None, audit=audit)

    def authorize_export(
        self,
        *,
        context: ExecutionContext,
        approved: bool,
    ) -> PolicyDecision[None]:
        audit = context.audit_metadata(PolicyAction.AUTHORIZE_EXPORT)
        if context.export_approval_policy is ExportApprovalPolicy.REQUIRED and not approved:
            return self._deny_from_context(
                context=context,
                action=PolicyAction.AUTHORIZE_EXPORT,
                code=PolicyErrorCode.EXPORT_APPROVAL_REQUIRED,
                message="export approval is required before export can proceed.",
            )
        if context.export_approval_policy is ExportApprovalPolicy.DISABLED:
            return self._deny_from_context(
                context=context,
                action=PolicyAction.AUTHORIZE_EXPORT,
                code=PolicyErrorCode.EXPORT_DISABLED,
                message="export is disabled by policy.",
            )
        return PolicyDecision(allowed=True, value=None, error=None, audit=audit)

    def _default_mode_for(self, data_level: DataLevel) -> DeploymentMode:
        if data_level is DataLevel.PUBLIC:
            return DeploymentMode.PUBLIC_DEMO
        return DeploymentMode.PRIVATE

    def _audit_stub(
        self,
        *,
        action: PolicyAction,
        project_id: str,
        request_id: str,
        data_level: DataLevel,
        mode: DeploymentMode = DeploymentMode.PUBLIC_DEMO,
    ) -> PolicyAuditMetadata:
        if mode is DeploymentMode.PUBLIC_DEMO:
            network_policy = NetworkEgressPolicy.PUBLIC_AND_INTERNAL
            tracing_policy = TracingPolicy.PUBLIC_ALLOWED
            export_policy = ExportApprovalPolicy.OPTIONAL
            retention_policy = RetentionPolicy(self._DEFAULT_PUBLIC_RETENTION_DAYS)
        else:
            network_policy = NetworkEgressPolicy.INTERNAL_ONLY
            tracing_policy = TracingPolicy.INTERNAL_ONLY
            export_policy = ExportApprovalPolicy.REQUIRED
            retention_policy = RetentionPolicy(self._DEFAULT_PRIVATE_RETENTION_DAYS)

        return PolicyAuditMetadata(
            action=action,
            project_id=project_id,
            request_id=request_id,
            mode=mode,
            data_level=data_level,
            allowed_providers=self._ALLOWED_PROVIDER_KINDS,
            network_egress_policy=network_policy,
            tracing_policy=tracing_policy,
            export_approval_policy=export_policy,
            retention_policy=retention_policy,
        )

    def _deny_context(
        self,
        *,
        project_id: str,
        request_id: str,
        data_level: DataLevel,
        code: PolicyErrorCode,
        message: str,
        mode: DeploymentMode = DeploymentMode.PUBLIC_DEMO,
    ) -> PolicyDecision[ExecutionContext]:
        return PolicyDecision(
            allowed=False,
            value=None,
            error=PolicyError(code=code, message=message),
            audit=self._audit_stub(
                action=PolicyAction.BUILD_EXECUTION_CONTEXT,
                project_id=project_id,
                request_id=request_id,
                data_level=data_level,
                mode=mode,
            ),
        )

    def _deny_mode(
        self,
        *,
        project_id: str,
        request_id: str,
        data_level: DataLevel,
        code: PolicyErrorCode,
        message: str,
        mode: DeploymentMode = DeploymentMode.PUBLIC_DEMO,
    ) -> PolicyDecision[DeploymentMode]:
        return PolicyDecision(
            allowed=False,
            value=None,
            error=PolicyError(code=code, message=message),
            audit=self._audit_stub(
                action=PolicyAction.BUILD_EXECUTION_CONTEXT,
                project_id=project_id,
                request_id=request_id,
                data_level=data_level,
                mode=mode,
            ),
        )

    def _deny_from_context(
        self,
        *,
        context: ExecutionContext,
        action: PolicyAction,
        code: PolicyErrorCode,
        message: str,
    ) -> PolicyDecision[None]:
        return PolicyDecision(
            allowed=False,
            value=None,
            error=PolicyError(code=code, message=message),
            audit=context.audit_metadata(action),
        )
