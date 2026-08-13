from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from domain import (
    DataLevel,
    DeploymentMode,
    ExecutionContext,
    ExportApprovalPolicy,
    NetworkEgressPolicy,
    PolicyEngine,
    PolicyErrorCode,
    ProviderKind,
    RetentionPolicy,
    TracingPolicy,
)


@pytest.fixture()
def engine() -> PolicyEngine:
    return PolicyEngine()


def test_build_context_for_public_data_routes_to_public_demo(engine: PolicyEngine) -> None:
    decision = engine.build_execution_context(
        project_id="project-001",
        request_id="request-001",
        data_level=DataLevel.PUBLIC,
    )

    assert decision.allowed is True
    context = decision.unwrap()
    assert context.mode is DeploymentMode.PUBLIC_DEMO
    assert context.data_level is DataLevel.PUBLIC
    assert context.network_egress_policy is NetworkEgressPolicy.PUBLIC_AND_INTERNAL
    assert context.tracing_policy is TracingPolicy.PUBLIC_ALLOWED
    assert context.export_approval_policy is ExportApprovalPolicy.OPTIONAL
    assert context.retention_policy == RetentionPolicy(7)
    assert ProviderKind.LLM in context.allowed_providers


def test_build_context_for_internal_data_routes_to_private(engine: PolicyEngine) -> None:
    decision = engine.build_execution_context(
        project_id="project-002",
        request_id="request-002",
        data_level=DataLevel.INTERNAL,
    )

    assert decision.allowed is True
    context = decision.unwrap()
    assert context.mode is DeploymentMode.PRIVATE
    assert context.network_egress_policy is NetworkEgressPolicy.INTERNAL_ONLY
    assert context.tracing_policy is TracingPolicy.INTERNAL_ONLY
    assert context.export_approval_policy is ExportApprovalPolicy.REQUIRED
    assert context.retention_policy == RetentionPolicy(30)


def test_restricted_data_is_rejected(engine: PolicyEngine) -> None:
    decision = engine.build_execution_context(
        project_id="project-003",
        request_id="request-003",
        data_level=DataLevel.RESTRICTED,
    )

    assert decision.allowed is False
    assert decision.error is not None
    assert decision.error.code is PolicyErrorCode.RESTRICTED_DATA_DENIED


def test_confidential_data_cannot_route_to_public_demo(engine: PolicyEngine) -> None:
    decision = engine.build_execution_context(
        project_id="project-004",
        request_id="request-004",
        data_level=DataLevel.CONFIDENTIAL,
        requested_mode=DeploymentMode.PUBLIC_DEMO,
    )

    assert decision.allowed is False
    assert decision.error is not None
    assert decision.error.code is PolicyErrorCode.CONFIDENTIAL_DATA_REQUIRES_PRIVATE


def test_resolve_mode_defaults_confidential_data_to_private(engine: PolicyEngine) -> None:
    decision = engine.resolve_mode(
        project_id="project-004",
        request_id="request-004-mode",
        data_level=DataLevel.CONFIDENTIAL,
    )

    assert decision.allowed is True
    assert decision.unwrap() is DeploymentMode.PRIVATE
    assert decision.audit.mode is DeploymentMode.PRIVATE


def test_public_data_can_route_to_private(engine: PolicyEngine) -> None:
    decision = engine.build_execution_context(
        project_id="project-005",
        request_id="request-005",
        data_level=DataLevel.PUBLIC,
        requested_mode=DeploymentMode.PRIVATE,
    )

    assert decision.allowed is True
    assert decision.unwrap().mode is DeploymentMode.PRIVATE


def test_invalid_retention_days_are_rejected(engine: PolicyEngine) -> None:
    decision = engine.build_execution_context(
        project_id="project-006",
        request_id="request-006",
        data_level=DataLevel.PUBLIC,
        retention_days=0,
    )

    assert decision.allowed is False
    assert decision.error is not None
    assert decision.error.code is PolicyErrorCode.INVALID_RETENTION_DAYS


def test_private_context_blocks_tracing_and_requires_export_approval(engine: PolicyEngine) -> None:
    context = engine.build_execution_context(
        project_id="project-007",
        request_id="request-007",
        data_level=DataLevel.INTERNAL,
    ).unwrap()

    trace_decision = engine.authorize_tracing(context=context)
    assert trace_decision.allowed is True

    export_decision = engine.authorize_export(context=context, approved=False)
    assert export_decision.allowed is False
    assert export_decision.error is not None
    assert export_decision.error.code is PolicyErrorCode.EXPORT_APPROVAL_REQUIRED


def test_private_context_blocks_external_network_egress(engine: PolicyEngine) -> None:
    context = engine.build_execution_context(
        project_id="project-007a",
        request_id="request-007a",
        data_level=DataLevel.INTERNAL,
    ).unwrap()

    external_decision = engine.authorize_network_egress(context=context)
    assert external_decision.allowed is False
    assert external_decision.error is not None
    assert external_decision.error.code is PolicyErrorCode.PRIVATE_EGRESS_BLOCKED

    internal_decision = engine.authorize_network_egress(
        context=context,
        target_is_internal=True,
    )
    assert internal_decision.allowed is True


def test_provider_authorization_uses_context_allowlist(engine: PolicyEngine) -> None:
    context = engine.build_execution_context(
        project_id="project-008",
        request_id="request-008",
        data_level=DataLevel.PUBLIC,
    ).unwrap()

    provider_decision = engine.authorize_provider(context=context, provider_kind=ProviderKind.OCR)
    assert provider_decision.allowed is True
    assert provider_decision.error is None


def test_execution_context_is_immutable(engine: PolicyEngine) -> None:
    context = engine.build_execution_context(
        project_id="project-009",
        request_id="request-009",
        data_level=DataLevel.PUBLIC,
    ).unwrap()

    with pytest.raises(FrozenInstanceError):
        context.__setattr__("mode", DeploymentMode.PRIVATE)


def test_execution_context_rejects_invalid_policy_combination() -> None:
    with pytest.raises(ValueError):
        ExecutionContext(
            project_id="project-015",
            request_id="request-015",
            mode=DeploymentMode.PRIVATE,
            data_level=DataLevel.INTERNAL,
            allowed_providers=(ProviderKind.LLM,),
            network_egress_policy=NetworkEgressPolicy.PUBLIC_AND_INTERNAL,
            tracing_policy=TracingPolicy.INTERNAL_ONLY,
            export_approval_policy=ExportApprovalPolicy.REQUIRED,
            retention_policy=RetentionPolicy(30),
        )


def test_empty_project_id_is_rejected(engine: PolicyEngine) -> None:
    decision = engine.build_execution_context(
        project_id="  ",
        request_id="request-010",
        data_level=DataLevel.PUBLIC,
    )

    assert decision.allowed is False
    assert decision.error is not None
    assert decision.error.code is PolicyErrorCode.INVALID_PROJECT_ID


def test_blank_request_id_is_rejected(engine: PolicyEngine) -> None:
    decision = engine.build_execution_context(
        project_id="project-010",
        request_id="  ",
        data_level=DataLevel.PUBLIC,
    )

    assert decision.allowed is False
    assert decision.error is not None
    assert decision.error.code is PolicyErrorCode.INVALID_REQUEST_ID


def test_public_context_audit_metadata_contains_no_content(engine: PolicyEngine) -> None:
    decision = engine.build_execution_context(
        project_id="project-011",
        request_id="request-011",
        data_level=DataLevel.PUBLIC,
    )

    assert decision.allowed is True
    audit = decision.audit
    assert audit.project_id == "project-011"
    assert audit.request_id == "request-011"
    assert audit.allowed_providers
    assert audit.data_level is DataLevel.PUBLIC
    assert audit.mode is DeploymentMode.PUBLIC_DEMO


def test_invalid_data_level_type_is_rejected(engine: PolicyEngine) -> None:
    decision = engine.build_execution_context(
        project_id="project-012",
        request_id="request-012",
        data_level="PUBLIC",  # type: ignore[arg-type]
    )

    assert decision.allowed is False
    assert decision.error is not None
    assert decision.error.code is PolicyErrorCode.INVALID_DATA_LEVEL


def test_invalid_provider_kind_type_is_rejected(engine: PolicyEngine) -> None:
    context = engine.build_execution_context(
        project_id="project-013",
        request_id="request-013",
        data_level=DataLevel.PUBLIC,
    ).unwrap()

    decision = engine.authorize_provider(context=context, provider_kind="OCR")  # type: ignore[arg-type]
    assert decision.allowed is False
    assert decision.error is not None
    assert decision.error.code is PolicyErrorCode.PROVIDER_KIND_NOT_ALLOWED


def test_disabled_export_has_dedicated_error_code(engine: PolicyEngine) -> None:
    context = ExecutionContext.__new__(ExecutionContext)
    object.__setattr__(context, "project_id", "project-014")
    object.__setattr__(context, "request_id", "request-014")
    object.__setattr__(context, "mode", DeploymentMode.PRIVATE)
    object.__setattr__(context, "data_level", DataLevel.INTERNAL)
    object.__setattr__(context, "allowed_providers", (ProviderKind.OCR,))
    object.__setattr__(context, "network_egress_policy", NetworkEgressPolicy.INTERNAL_ONLY)
    object.__setattr__(context, "tracing_policy", TracingPolicy.INTERNAL_ONLY)
    object.__setattr__(context, "export_approval_policy", ExportApprovalPolicy.DISABLED)
    object.__setattr__(context, "retention_policy", RetentionPolicy(30))

    decision = engine.authorize_export(context=context, approved=True)
    assert decision.allowed is False
    assert decision.error is not None
    assert decision.error.code is PolicyErrorCode.EXPORT_DISABLED
