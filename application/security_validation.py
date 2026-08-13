"""Application-level startup and task security validation."""

from __future__ import annotations

import ipaddress
import os
import socket
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

from domain import DeploymentMode, ExecutionContext, ProviderKind


class DeploymentScope(StrEnum):
    PUBLIC = "PUBLIC"
    PRIVATE = "PRIVATE"


class DataRetention(StrEnum):
    NONE = "NONE"
    SHORT_TERM = "SHORT_TERM"
    ENTERPRISE_CONTROLLED = "ENTERPRISE_CONTROLLED"
    PROVIDER_RETAINED = "PROVIDER_RETAINED"


class SecurityErrorCode(StrEnum):
    MISSING_PROVIDER_ENDPOINT = "MISSING_PROVIDER_ENDPOINT"
    INVALID_PROVIDER_ENDPOINT = "INVALID_PROVIDER_ENDPOINT"
    PUBLIC_PROVIDER_IN_PRIVATE = "PUBLIC_PROVIDER_IN_PRIVATE"
    PRIVATE_ENDPOINT_NOT_ALLOWED = "PRIVATE_ENDPOINT_NOT_ALLOWED"
    PRIVATE_TELEMETRY_ENABLED = "PRIVATE_TELEMETRY_ENABLED"
    PRIVATE_PROVIDER_RETENTION_NOT_ALLOWED = "PRIVATE_PROVIDER_RETENTION_NOT_ALLOWED"
    PRIVATE_PROXY_ENV_DENIED = "PRIVATE_PROXY_ENV_DENIED"
    PRIVATE_REDIRECTS_DENIED = "PRIVATE_REDIRECTS_DENIED"
    PRIVATE_TELEMETRY_ENV_DENIED = "PRIVATE_TELEMETRY_ENV_DENIED"
    DNS_RESOLUTION_FAILED = "DNS_RESOLUTION_FAILED"
    PROVIDER_NOT_IN_TASK_CONTEXT = "PROVIDER_NOT_IN_TASK_CONTEXT"
    RUNTIME_MODE_MISMATCH = "RUNTIME_MODE_MISMATCH"


@dataclass(frozen=True, slots=True)
class NetworkAllowlist:
    allowed_domains: tuple[str, ...] = ()
    allowed_cidrs: tuple[str, ...] = ()

    def normalized_domains(self) -> tuple[str, ...]:
        return tuple(domain.lower().strip(".") for domain in self.allowed_domains)

    def networks(self) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        return tuple(ipaddress.ip_network(cidr, strict=False) for cidr in self.allowed_cidrs)


@dataclass(frozen=True, slots=True)
class ProviderEndpointConfig:
    kind: ProviderKind
    name: str
    endpoint: str
    deployment_scope: DeploymentScope
    data_retention: DataRetention
    telemetry_enabled: bool
    allow_redirects: bool = False


@dataclass(frozen=True, slots=True)
class RuntimeSecurityConfig:
    mode: DeploymentMode
    providers: tuple[ProviderEndpointConfig, ...]
    private_allowlist: NetworkAllowlist = NetworkAllowlist()
    environment: Mapping[str, str] | None = None


@dataclass(frozen=True, slots=True)
class ResolvedEndpoint:
    host: str
    port: int | None
    addresses: tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]
    is_local: bool = False


@dataclass(frozen=True, slots=True)
class SecurityViolation:
    code: SecurityErrorCode
    message: str
    provider_kind: ProviderKind | None = None
    provider_name: str | None = None


@dataclass(frozen=True, slots=True)
class SecurityAuditEvent:
    action: str
    allowed: bool
    mode: DeploymentMode
    project_id: str | None
    request_id: str | None
    provider_kinds: tuple[ProviderKind, ...]
    violation_codes: tuple[SecurityErrorCode, ...]


@dataclass(frozen=True, slots=True)
class SecurityValidationResult:
    allowed: bool
    violations: tuple[SecurityViolation, ...]
    audit_event: SecurityAuditEvent

    def raise_if_denied(self) -> None:
        if not self.allowed:
            raise SecurityValidationError(self.violations)


class SecurityValidationError(RuntimeError):
    def __init__(self, violations: Sequence[SecurityViolation]) -> None:
        codes = ", ".join(violation.code.value for violation in violations)
        super().__init__(f"security validation denied: {codes}")
        self.violations = tuple(violations)


DnsResolver = Callable[[str, int | None], Sequence[str]]


_PROXY_ENV_KEYS = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
    }
)
_COMMON_TELEMETRY_ENV_KEYS = frozenset(
    {
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_TRACES_EXPORTER",
        "LANGCHAIN_TRACING_V2",
        "LANGCHAIN_ENDPOINT",
        "SENTRY_DSN",
        "DD_TRACE_ENABLED",
        "DATADOG_TRACE_ENABLED",
        "WANDB_API_KEY",
        "WANDB_BASE_URL",
        "MLFLOW_TRACKING_URI",
        "ARIZE_SPACE_KEY",
        "PHOENIX_COLLECTOR_ENDPOINT",
    }
)
_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "enabled"})
_DISABLED_VALUES = frozenset({"", "0", "false", "no", "off", "none", "null", "disabled"})


class SecurityValidator:
    def __init__(self, dns_resolver: DnsResolver | None = None) -> None:
        self._dns_resolver = dns_resolver or self._default_dns_resolver

    def validate_startup(self, config: RuntimeSecurityConfig) -> SecurityValidationResult:
        return self._validate(config=config, context=None, action="STARTUP_SECURITY_VALIDATION")

    def validate_task(
        self,
        *,
        config: RuntimeSecurityConfig,
        context: ExecutionContext,
    ) -> SecurityValidationResult:
        return self._validate(config=config, context=context, action="TASK_SECURITY_VALIDATION")

    def resolve_endpoint(self, endpoint: str) -> ResolvedEndpoint:
        host, port, is_local = self._parse_endpoint(endpoint)
        if is_local:
            return ResolvedEndpoint(host=host, port=port, addresses=(), is_local=True)
        raw_addresses = self._dns_resolver(host, port)
        if not raw_addresses:
            raise ValueError("endpoint DNS resolution returned no addresses")
        addresses = tuple(ipaddress.ip_address(address) for address in raw_addresses)
        return ResolvedEndpoint(host=host, port=port, addresses=addresses)

    def _validate(
        self,
        *,
        config: RuntimeSecurityConfig,
        context: ExecutionContext | None,
        action: str,
    ) -> SecurityValidationResult:
        violations: list[SecurityViolation] = []
        if context is not None:
            violations.extend(self._validate_context(config=config, context=context))
        if config.mode is DeploymentMode.PRIVATE:
            violations.extend(self._validate_private_environment(self._environment_for(config)))
        for provider in config.providers:
            violations.extend(self._validate_provider(config=config, provider=provider))

        audit_event = SecurityAuditEvent(
            action=action,
            allowed=not violations,
            mode=config.mode,
            project_id=context.project_id if context else None,
            request_id=context.request_id if context else None,
            provider_kinds=tuple(provider.kind for provider in config.providers),
            violation_codes=tuple(violation.code for violation in violations),
        )
        return SecurityValidationResult(
            allowed=not violations,
            violations=tuple(violations),
            audit_event=audit_event,
        )

    def _environment_for(self, config: RuntimeSecurityConfig) -> Mapping[str, str]:
        if config.environment is not None:
            return config.environment
        return os.environ

    def _validate_context(
        self,
        *,
        config: RuntimeSecurityConfig,
        context: ExecutionContext,
    ) -> tuple[SecurityViolation, ...]:
        violations: list[SecurityViolation] = []
        if config.mode is not context.mode:
            violations.append(
                SecurityViolation(
                    code=SecurityErrorCode.RUNTIME_MODE_MISMATCH,
                    message="runtime mode must match execution context mode.",
                )
            )
        configured_kinds = {provider.kind for provider in config.providers}
        for provider_kind in configured_kinds:
            if provider_kind not in context.allowed_providers:
                violations.append(
                    SecurityViolation(
                        code=SecurityErrorCode.PROVIDER_NOT_IN_TASK_CONTEXT,
                        message="configured provider kind is not allowed by execution context.",
                        provider_kind=provider_kind,
                    )
                )
        return tuple(violations)

    def _validate_private_environment(
        self, environment: Mapping[str, str]
    ) -> tuple[SecurityViolation, ...]:
        violations: list[SecurityViolation] = []
        normalized = {key.upper(): value for key, value in environment.items()}
        for key in sorted(_PROXY_ENV_KEYS):
            value = normalized.get(key)
            if value:
                violations.append(
                    SecurityViolation(
                        code=SecurityErrorCode.PRIVATE_PROXY_ENV_DENIED,
                        message=f"{key} must be unset in PRIVATE mode.",
                    )
                )
        for key in sorted(_COMMON_TELEMETRY_ENV_KEYS):
            value = normalized.get(key)
            if self._telemetry_env_enabled(key=key, value=value):
                violations.append(
                    SecurityViolation(
                        code=SecurityErrorCode.PRIVATE_TELEMETRY_ENV_DENIED,
                        message=f"{key} enables telemetry and is denied in PRIVATE mode.",
                    )
                )
        return tuple(violations)

    def _validate_provider(
        self,
        *,
        config: RuntimeSecurityConfig,
        provider: ProviderEndpointConfig,
    ) -> tuple[SecurityViolation, ...]:
        violations: list[SecurityViolation] = []
        if not provider.endpoint.strip():
            return (
                self._provider_violation(
                    SecurityErrorCode.MISSING_PROVIDER_ENDPOINT,
                    "provider endpoint must be configured.",
                    provider,
                ),
            )

        if config.mode is DeploymentMode.PRIVATE:
            if provider.deployment_scope is DeploymentScope.PUBLIC:
                violations.append(
                    self._provider_violation(
                        SecurityErrorCode.PUBLIC_PROVIDER_IN_PRIVATE,
                        "PUBLIC provider deployment scope is denied in PRIVATE mode.",
                        provider,
                    )
                )
            if provider.telemetry_enabled or provider.kind is ProviderKind.TRACE:
                violations.append(
                    self._provider_violation(
                        SecurityErrorCode.PRIVATE_TELEMETRY_ENABLED,
                        "provider telemetry is denied in PRIVATE mode.",
                        provider,
                    )
                )
            if provider.data_retention is DataRetention.PROVIDER_RETAINED:
                violations.append(
                    self._provider_violation(
                        SecurityErrorCode.PRIVATE_PROVIDER_RETENTION_NOT_ALLOWED,
                        "provider-retained data is denied in PRIVATE mode.",
                        provider,
                    )
                )
            if provider.allow_redirects:
                violations.append(
                    self._provider_violation(
                        SecurityErrorCode.PRIVATE_REDIRECTS_DENIED,
                        "provider redirects must be disabled in PRIVATE mode.",
                        provider,
                    )
                )
            endpoint_violation = self._validate_private_endpoint(config, provider)
            if endpoint_violation is not None:
                violations.append(endpoint_violation)
        else:
            endpoint_violation = self._validate_public_endpoint(provider)
            if endpoint_violation is not None:
                violations.append(endpoint_violation)
        return tuple(violations)

    def _validate_private_endpoint(
        self,
        config: RuntimeSecurityConfig,
        provider: ProviderEndpointConfig,
    ) -> SecurityViolation | None:
        try:
            resolved = self.resolve_endpoint(provider.endpoint)
        except ValueError:
            return self._provider_violation(
                SecurityErrorCode.INVALID_PROVIDER_ENDPOINT,
                "provider endpoint is invalid.",
                provider,
            )
        except OSError:
            return self._provider_violation(
                SecurityErrorCode.DNS_RESOLUTION_FAILED,
                "provider endpoint DNS resolution failed.",
                provider,
            )

        if resolved.is_local:
            return None

        allowed_domains = config.private_allowlist.normalized_domains()
        domain_allowed = self._domain_allowed(resolved.host, allowed_domains)
        cidr_allowed = self._addresses_allowed(
            resolved.addresses,
            config.private_allowlist.networks(),
        )
        all_addresses_internal = all(
            self._is_internal_address(address) for address in resolved.addresses
        )
        if not (domain_allowed and cidr_allowed and all_addresses_internal):
            return self._provider_violation(
                SecurityErrorCode.PRIVATE_ENDPOINT_NOT_ALLOWED,
                "provider endpoint is not in the PRIVATE allowlist or internal network range.",
                provider,
            )
        return None

    def _validate_public_endpoint(
        self,
        provider: ProviderEndpointConfig,
    ) -> SecurityViolation | None:
        try:
            self.resolve_endpoint(provider.endpoint)
        except ValueError:
            return self._provider_violation(
                SecurityErrorCode.INVALID_PROVIDER_ENDPOINT,
                "provider endpoint is invalid.",
                provider,
            )
        except OSError:
            return self._provider_violation(
                SecurityErrorCode.DNS_RESOLUTION_FAILED,
                "provider endpoint DNS resolution failed.",
                provider,
            )
        return None

    def _parse_endpoint(self, endpoint: str) -> tuple[str, int | None, bool]:
        parsed = urlsplit(endpoint)
        if parsed.scheme == "local":
            host = parsed.netloc or parsed.path.lstrip("/")
            if not host:
                raise ValueError("local endpoint must include a provider name")
            return host.lower().strip("."), None, True
        if not parsed.scheme or not parsed.hostname:
            raise ValueError("endpoint must include scheme and hostname")
        if parsed.scheme not in {"http", "https", "grpc", "grpcs"}:
            raise ValueError("endpoint scheme is not supported")
        return parsed.hostname.lower().strip("."), parsed.port, False

    def _default_dns_resolver(self, host: str, port: int | None) -> Sequence[str]:
        query_port = 443 if port is None else port
        results = socket.getaddrinfo(host, query_port, type=socket.SOCK_STREAM)
        return tuple(str(result[4][0]) for result in results)

    def _domain_allowed(self, host: str, allowed_domains: Sequence[str]) -> bool:
        host = host.lower().strip(".")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return any(host == domain or host.endswith(f".{domain}") for domain in allowed_domains)
        return True

    def _addresses_allowed(
        self,
        addresses: Sequence[ipaddress.IPv4Address | ipaddress.IPv6Address],
        allowed_networks: Sequence[ipaddress.IPv4Network | ipaddress.IPv6Network],
    ) -> bool:
        if not allowed_networks:
            return False
        return all(any(address in network for network in allowed_networks) for address in addresses)

    def _is_internal_address(self, address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return address.is_private or address.is_loopback or address.is_link_local

    def _telemetry_env_enabled(self, *, key: str, value: str | None) -> bool:
        if value is None:
            return False
        normalized = value.strip().lower()
        if normalized in _DISABLED_VALUES:
            return False
        if key in {"DD_TRACE_ENABLED", "DATADOG_TRACE_ENABLED", "LANGCHAIN_TRACING_V2"}:
            return normalized in _TRUE_VALUES
        return True

    def _provider_violation(
        self,
        code: SecurityErrorCode,
        message: str,
        provider: ProviderEndpointConfig,
    ) -> SecurityViolation:
        return SecurityViolation(
            code=code,
            message=message,
            provider_kind=provider.kind,
            provider_name=provider.name,
        )


def validate_startup_security(
    config: RuntimeSecurityConfig,
    *,
    dns_resolver: DnsResolver | None = None,
) -> SecurityValidationResult:
    return SecurityValidator(dns_resolver=dns_resolver).validate_startup(config)


def validate_task_security(
    *,
    config: RuntimeSecurityConfig,
    context: ExecutionContext,
    dns_resolver: DnsResolver | None = None,
) -> SecurityValidationResult:
    return SecurityValidator(dns_resolver=dns_resolver).validate_task(
        config=config,
        context=context,
    )
