from __future__ import annotations

import socket
from collections.abc import Sequence

import pytest

from application import (
    DataRetention,
    DeploymentScope,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
    SecurityErrorCode,
    validate_startup_security,
    validate_task_security,
)
from domain import (
    DataLevel,
    DeploymentMode,
    ExecutionContext,
    ExportApprovalPolicy,
    NetworkEgressPolicy,
    ProviderKind,
    RetentionPolicy,
    TracingPolicy,
)

_PRIVATE_ALLOWLIST = NetworkAllowlist(
    allowed_domains=("svc.cluster.local", "internal.example.com", "localhost"),
    allowed_cidrs=(
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "::1/128",
        "fd00::/8",
    ),
)


def _resolver(host: str, port: int | None) -> Sequence[str]:
    records = {
        "llm.svc.cluster.local": ("10.1.2.3",),
        "ocr.svc.cluster.local": ("172.16.1.8",),
        "embed.svc.cluster.local": ("192.168.10.9",),
        "rerank.svc.cluster.local": ("10.5.6.7",),
        "storage.internal.example.com": ("10.9.0.5",),
        "vector.internal.example.com": ("fd00::10",),
        "localhost": ("127.0.0.1", "::1"),
        "api.openai.com": ("104.18.1.1",),
        "evil.svc.cluster.local": ("10.1.2.3", "8.8.8.8"),
        "unlisted.internal.local": ("10.1.2.3",),
    }
    if host not in records:
        raise socket.gaierror(host)
    return records[host]


def _provider(
    *,
    kind: ProviderKind = ProviderKind.LLM,
    endpoint: str = "https://llm.svc.cluster.local",
    scope: DeploymentScope = DeploymentScope.PRIVATE,
    retention: DataRetention = DataRetention.ENTERPRISE_CONTROLLED,
    telemetry: bool = False,
    redirects: bool = False,
    name: str = "provider-a",
) -> ProviderEndpointConfig:
    return ProviderEndpointConfig(
        kind=kind,
        name=name,
        endpoint=endpoint,
        deployment_scope=scope,
        data_retention=retention,
        telemetry_enabled=telemetry,
        allow_redirects=redirects,
    )


def _private_config(
    providers: tuple[ProviderEndpointConfig, ...],
    environment: dict[str, str] | None = None,
) -> RuntimeSecurityConfig:
    return RuntimeSecurityConfig(
        mode=DeploymentMode.PRIVATE,
        providers=providers,
        private_allowlist=_PRIVATE_ALLOWLIST,
        environment=environment or {},
    )


def _public_config(
    providers: tuple[ProviderEndpointConfig, ...],
) -> RuntimeSecurityConfig:
    return RuntimeSecurityConfig(mode=DeploymentMode.PUBLIC_DEMO, providers=providers)


@pytest.mark.parametrize(
    ("provider", "expected_allowed", "expected_code"),
    [
        (_provider(), True, None),
        (
            _provider(endpoint="https://api.openai.com", scope=DeploymentScope.PUBLIC),
            False,
            SecurityErrorCode.PUBLIC_PROVIDER_IN_PRIVATE,
        ),
        (
            _provider(endpoint="https://api.openai.com", scope=DeploymentScope.PRIVATE),
            False,
            SecurityErrorCode.PRIVATE_ENDPOINT_NOT_ALLOWED,
        ),
        (
            _provider(endpoint="https://evil.svc.cluster.local"),
            False,
            SecurityErrorCode.PRIVATE_ENDPOINT_NOT_ALLOWED,
        ),
        (
            _provider(endpoint="https://unlisted.internal.local"),
            False,
            SecurityErrorCode.PRIVATE_ENDPOINT_NOT_ALLOWED,
        ),
        (
            _provider(endpoint="https://localhost"),
            True,
            None,
        ),
        (
            _provider(
                endpoint="https://vector.internal.example.com",
                kind=ProviderKind.VECTOR_STORE,
            ),
            True,
            None,
        ),
        (
            _provider(endpoint="not-a-url"),
            False,
            SecurityErrorCode.INVALID_PROVIDER_ENDPOINT,
        ),
        (
            _provider(endpoint="https://missing.svc.cluster.local"),
            False,
            SecurityErrorCode.DNS_RESOLUTION_FAILED,
        ),
        (
            _provider(telemetry=True),
            False,
            SecurityErrorCode.PRIVATE_TELEMETRY_ENABLED,
        ),
        (
            _provider(kind=ProviderKind.TRACE),
            False,
            SecurityErrorCode.PRIVATE_TELEMETRY_ENABLED,
        ),
        (
            _provider(retention=DataRetention.PROVIDER_RETAINED),
            False,
            SecurityErrorCode.PRIVATE_PROVIDER_RETENTION_NOT_ALLOWED,
        ),
        (
            _provider(redirects=True),
            False,
            SecurityErrorCode.PRIVATE_REDIRECTS_DENIED,
        ),
    ],
)
def test_private_startup_security_table(
    provider: ProviderEndpointConfig,
    expected_allowed: bool,
    expected_code: SecurityErrorCode | None,
) -> None:
    result = validate_startup_security(_private_config((provider,)), dns_resolver=_resolver)

    assert result.allowed is expected_allowed
    if expected_code is not None:
        assert expected_code in {violation.code for violation in result.violations}
    assert result.audit_event.allowed is expected_allowed
    assert result.audit_event.provider_kinds == (provider.kind,)


def test_public_demo_allows_explicit_public_provider() -> None:
    provider = _provider(
        endpoint="https://api.openai.com",
        scope=DeploymentScope.PUBLIC,
        retention=DataRetention.PROVIDER_RETAINED,
        telemetry=True,
    )

    result = validate_startup_security(_public_config((provider,)), dns_resolver=_resolver)

    assert result.allowed is True
    assert result.violations == ()


@pytest.mark.parametrize(
    ("environment", "expected_code"),
    [
        (
            {"HTTPS_PROXY": "http://proxy.example.com:8080"},
            SecurityErrorCode.PRIVATE_PROXY_ENV_DENIED,
        ),
        (
            {"http_proxy": "http://proxy.example.com:8080"},
            SecurityErrorCode.PRIVATE_PROXY_ENV_DENIED,
        ),
        (
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://otel.example.com"},
            SecurityErrorCode.PRIVATE_TELEMETRY_ENV_DENIED,
        ),
        (
            {"LANGCHAIN_TRACING_V2": "true"},
            SecurityErrorCode.PRIVATE_TELEMETRY_ENV_DENIED,
        ),
        (
            {"DD_TRACE_ENABLED": "1"},
            SecurityErrorCode.PRIVATE_TELEMETRY_ENV_DENIED,
        ),
    ],
)
def test_private_environment_blocks_proxy_and_telemetry(
    environment: dict[str, str],
    expected_code: SecurityErrorCode,
) -> None:
    result = validate_startup_security(
        _private_config((_provider(),), environment=environment),
        dns_resolver=_resolver,
    )

    assert result.allowed is False
    assert expected_code in {violation.code for violation in result.violations}


def test_private_startup_checks_process_environment_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:8080")
    config = RuntimeSecurityConfig(
        mode=DeploymentMode.PRIVATE,
        providers=(_provider(),),
        private_allowlist=_PRIVATE_ALLOWLIST,
        environment=None,
    )

    result = validate_startup_security(config, dns_resolver=_resolver)

    assert result.allowed is False
    assert SecurityErrorCode.PRIVATE_PROXY_ENV_DENIED in {
        violation.code for violation in result.violations
    }


def test_security_errors_do_not_include_secret_connection_string() -> None:
    provider = _provider(
        endpoint="https://user:secret-token@api.openai.com/v1?api_key=secret",
        scope=DeploymentScope.PUBLIC,
    )

    result = validate_startup_security(_private_config((provider,)), dns_resolver=_resolver)

    rendered_parts = [violation.message for violation in result.violations]
    rendered_parts.append(str(result.audit_event))
    rendered = " ".join(rendered_parts)
    assert "secret-token" not in rendered
    assert "api_key" not in rendered
    assert "user:" not in rendered


def test_task_security_uses_execution_context_provider_allowlist() -> None:
    context = ExecutionContext(
        project_id="project-001",
        request_id="request-001",
        mode=DeploymentMode.PRIVATE,
        data_level=DataLevel.INTERNAL,
        allowed_providers=(ProviderKind.LLM,),
        network_egress_policy=NetworkEgressPolicy.INTERNAL_ONLY,
        tracing_policy=TracingPolicy.INTERNAL_ONLY,
        export_approval_policy=ExportApprovalPolicy.REQUIRED,
        retention_policy=RetentionPolicy(30),
    )
    config = _private_config(
        (
            _provider(
                kind=ProviderKind.OCR,
                endpoint="https://ocr.svc.cluster.local",
            ),
        )
    )

    result = validate_task_security(config=config, context=context, dns_resolver=_resolver)

    assert result.allowed is False
    assert SecurityErrorCode.PROVIDER_NOT_IN_TASK_CONTEXT in {
        violation.code for violation in result.violations
    }
    assert result.audit_event.project_id == "project-001"
    assert result.audit_event.request_id == "request-001"


def test_private_flow_denies_before_external_network_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    external_attempts: list[str] = []

    def blocked_connect(*args: object, **kwargs: object) -> None:
        external_attempts.append("connect")
        raise AssertionError("external request attempted")

    monkeypatch.setattr(socket, "create_connection", blocked_connect)
    config = _private_config(
        (
            _provider(
                endpoint="https://api.openai.com",
                scope=DeploymentScope.PUBLIC,
            ),
        )
    )
    result = validate_startup_security(config, dns_resolver=_resolver)

    if result.allowed:
        socket.create_connection(("api.openai.com", 443))

    assert result.allowed is False
    assert external_attempts == []
