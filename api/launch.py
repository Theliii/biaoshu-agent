"""Deployment entrypoint for the HTTP backend."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from fastapi import FastAPI
from uvicorn import run

from api.main import (
    build_requirement_extraction_service,
    build_technical_parameter_extraction_service,
    create_app,
    resolve_data_root,
    resolve_database_path,
)
from application import (
    CLAMAV_MAX_SCAN_BYTES_DEFAULT,
    ArtifactSecurityScanner,
    AuthenticationService,
    AuthMode,
    ClamAVArtifactSecurityScanner,
    DataRetention,
    DeploymentScope,
    DocumentRetrievalService,
    HybridRetrievalConfig,
    HybridRetrievalService,
    NetworkAllowlist,
    OidcJwtAuthProvider,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
    ScoringExtractionService,
    TechnicalParameterExtractionService,
    VectorRetrievalService,
    build_authentication_service_from_environment,
    build_export_approval_config_from_environment,
    validate_startup_security,
)
from domain import DeploymentMode, ProviderKind
from infrastructure import (
    ArtifactStorageProvider,
    DocumentRepository,
    LocalArtifactStorageProvider,
    S3ArtifactStorageProvider,
)
from providers import (
    DeterministicScoringLLMProvider,
    EmbeddingProvider,
    FakeOCRProvider,
    HttpEmbeddingProvider,
    HttpEmbeddingProviderConfig,
    HttpRequirementLLMProvider,
    HttpRequirementLLMProviderConfig,
    HttpScoringLLMProvider,
    HttpScoringLLMProviderConfig,
    HttpTechnicalParameterLLMProvider,
    HttpTechnicalParameterLLMProviderConfig,
    HttpTraceProvider,
    HttpTraceProviderConfig,
    InMemoryTraceProvider,
    InMemoryVectorStoreProvider,
    LLMProvider,
    LocalHashEmbeddingProvider,
    LoggingTraceProvider,
    NoopTraceProvider,
    OCRProvider,
    ProviderRegistry,
    TraceProvider,
    VectorStoreProvider,
    build_ocr_provider_from_environment,
    build_requirement_llm_provider_from_environment,
    build_scoring_llm_provider_from_environment,
    build_technical_parameter_llm_provider_from_environment,
)

_LOCAL_DOCUMENT_PARSER_ENDPOINT = "local://local-document-parser"
_LOCAL_DOCUMENT_PARSER_NAME = "local-document-parser"
_LOCAL_DOCUMENT_PARSER_VERSION = "builtin"
_RETRIEVAL_MODES = frozenset({"keyword", "vector", "hybrid"})
_LOCAL_VECTOR_STORE_KINDS = frozenset({"memory", "in_memory"})
_DISABLED_PROVIDER_KINDS = frozenset({"none", "disabled"})
_REMOTE_VECTOR_STORE_KINDS = frozenset({"qdrant", "milvus", "pgvector"})
_STAND_IN_VECTOR_STORE_KINDS = _DISABLED_PROVIDER_KINDS | {"fake"}
_LOCAL_HASH_EMBEDDING_KINDS = frozenset({"local_hash"})
_STAND_IN_EMBEDDING_KINDS = _DISABLED_PROVIDER_KINDS | {"fake"}
_REMOTE_EMBEDDING_PROVIDER_KINDS = frozenset({"http", "vendor"})
_LOCAL_TRACE_PROVIDER_KINDS = frozenset({"noop", "logging", "memory", "in_memory"})
_DISABLED_TRACE_PROVIDER_KINDS = _DISABLED_PROVIDER_KINDS | {"off"}
_REMOTE_TRACE_PROVIDER_KINDS = frozenset({"http", "otlp"})
_LOCAL_SCORING_PROVIDER_KINDS = frozenset({"fake", "local", "heuristic", "local_heuristic"})
_REMOTE_SCORING_PROVIDER_KINDS = frozenset({"http", "vendor"})
_LOCAL_REQUIREMENT_PROVIDER_KINDS = frozenset({"fake", "local", "heuristic", "local_heuristic"})
_REMOTE_REQUIREMENT_PROVIDER_KINDS = frozenset({"http", "vendor"})
_TECHNICAL_PARAMETER_PROVIDER_KIND_KEY = "BID_AGENT_TECHNICAL_PROVIDER_KIND"
_LEGACY_TECHNICAL_PARAMETER_PROVIDER_KIND_KEY = "BID_AGENT_TECHNICAL_PARAMETER_PROVIDER_KIND"
_LOCAL_TECHNICAL_PARAMETER_PROVIDER_KINDS = frozenset(
    {"fake", "local", "heuristic", "local_heuristic"}
)
_REMOTE_TECHNICAL_PARAMETER_PROVIDER_KINDS = frozenset({"http", "vendor"})


@dataclass(frozen=True, slots=True)
class RetrievalDeploymentConfig:
    mode: str
    embedding_provider: EmbeddingProvider | None = None
    embedding_provider_kind: str | None = None
    embedding_remote_kind: str | None = None
    vector_store_kind: str | None = None
    vector_store_endpoint: str | None = None
    vector_dimension: int | None = None

    @property
    def enabled(self) -> bool:
        return self.mode in {"vector", "hybrid"}


@dataclass(frozen=True, slots=True)
class RetrievalDeploymentServices:
    vector_retrieval_service: VectorRetrievalService | None = None
    hybrid_retrieval_service: HybridRetrievalService | None = None
    provider_registry: ProviderRegistry | None = None


@dataclass(frozen=True, slots=True)
class TraceDeploymentConfig:
    kind: str
    trace_provider: TraceProvider | None = None
    provider_name: str | None = None
    endpoint: str | None = None
    remote_kind: str | None = None

    @property
    def enabled(self) -> bool:
        return self.trace_provider is not None or self.endpoint is not None


@dataclass(frozen=True, slots=True)
class ScoringDeploymentConfig:
    kind: str
    provider: LLMProvider | None = None
    provider_name: str | None = None
    endpoint: str | None = None
    remote_kind: str | None = None

    @property
    def enabled(self) -> bool:
        return self.provider is not None or self.endpoint is not None


@dataclass(frozen=True, slots=True)
class RequirementDeploymentConfig:
    kind: str
    provider: LLMProvider | None = None
    provider_name: str | None = None
    endpoint: str | None = None
    remote_kind: str | None = None

    @property
    def enabled(self) -> bool:
        return self.provider is not None or self.endpoint is not None


@dataclass(frozen=True, slots=True)
class TechnicalParameterDeploymentConfig:
    kind: str
    provider: LLMProvider | None = None
    provider_name: str | None = None
    endpoint: str | None = None
    remote_kind: str | None = None

    @property
    def enabled(self) -> bool:
        return self.provider is not None or self.endpoint is not None


def _required_environment_value(environment: Mapping[str, str], key: str, *, when: str) -> str:
    value = environment.get(key, "").strip()
    if not value:
        raise RuntimeError(f"{key} is required when {when}")
    return value


def _parse_int_environment_value(
    environment: Mapping[str, str],
    key: str,
    *,
    default: str,
    minimum: int,
    maximum: int,
) -> int:
    raw = environment.get(key, default).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{key} must be an integer") from exc
    if value < minimum or value > maximum:
        raise RuntimeError(f"{key} must be between {minimum} and {maximum}")
    return value


def _parse_required_int_environment_value(
    environment: Mapping[str, str],
    key: str,
    *,
    when: str,
    minimum: int,
    maximum: int,
) -> int:
    raw = _required_environment_value(environment, key, when=when)
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{key} must be an integer") from exc
    if value < minimum or value > maximum:
        raise RuntimeError(f"{key} must be between {minimum} and {maximum}")
    return value


def _parse_float_environment_value(
    environment: Mapping[str, str],
    key: str,
    *,
    default: str,
    minimum: float,
) -> float:
    raw = environment.get(key, default).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise RuntimeError(f"{key} must be a number") from exc
    if value < minimum:
        raise RuntimeError(f"{key} must be at least {minimum:g}")
    return value


def _parse_required_float_environment_value(
    environment: Mapping[str, str],
    key: str,
    *,
    when: str,
    minimum: float,
) -> float:
    raw = _required_environment_value(environment, key, when=when)
    try:
        value = float(raw)
    except ValueError as exc:
        raise RuntimeError(f"{key} must be a number") from exc
    if value < minimum:
        raise RuntimeError(f"{key} must be at least {minimum:g}")
    return value


def _normalized_provider_kind(value: str) -> str:
    return value.strip().lower().replace("-", "_")


def _trace_provider_allowed(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> bool:
    deployment_environment = environment.get("BID_AGENT_ENVIRONMENT", "development").strip().lower()
    return mode is DeploymentMode.PUBLIC_DEMO and deployment_environment in {"development", "test"}


def _local_scoring_provider_allowed(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> bool:
    deployment_environment = environment.get("BID_AGENT_ENVIRONMENT", "development").strip().lower()
    return mode is DeploymentMode.PUBLIC_DEMO and deployment_environment in {"development", "test"}


def _local_requirement_provider_allowed(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> bool:
    deployment_environment = environment.get("BID_AGENT_ENVIRONMENT", "development").strip().lower()
    return mode is DeploymentMode.PUBLIC_DEMO and deployment_environment in {"development", "test"}


def _local_technical_parameter_provider_allowed(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> bool:
    deployment_environment = environment.get("BID_AGENT_ENVIRONMENT", "development").strip().lower()
    return mode is DeploymentMode.PUBLIC_DEMO and deployment_environment in {"development", "test"}


def _validate_scoring_secret(environment: Mapping[str, str], key: str, *, when: str) -> None:
    raw = environment.get(key)
    if raw is None or not raw.strip():
        raise RuntimeError(f"{key} is required when {when}")
    if raw != raw.strip() or len(raw) < 16 or not raw.isprintable():
        raise RuntimeError(
            f"{key} must be at least 16 printable characters with no surrounding whitespace"
        )


def _validate_remote_scoring_provider_config(
    *,
    environment: Mapping[str, str],
    kind: str,
) -> ScoringDeploymentConfig:
    when = f"BID_AGENT_SCORING_PROVIDER_KIND={kind}"
    endpoint = _required_environment_value(environment, "BID_AGENT_SCORING_ENDPOINT", when=when)
    model_name = _required_environment_value(environment, "BID_AGENT_SCORING_MODEL_NAME", when=when)
    tenant_id = _required_environment_value(environment, "BID_AGENT_SCORING_TENANT_ID", when=when)
    _validate_scoring_secret(environment, "BID_AGENT_SCORING_AUTH_TOKEN", when=when)
    _validate_scoring_secret(environment, "BID_AGENT_SCORING_VENDOR_KEY", when=when)
    timeout_seconds = _parse_required_float_environment_value(
        environment,
        "BID_AGENT_SCORING_TIMEOUT_SECONDS",
        when=when,
        minimum=0.001,
    )
    provider = HttpScoringLLMProvider(
        HttpScoringLLMProviderConfig(
            endpoint=endpoint,
            model_name=model_name,
            tenant_id=tenant_id,
            auth_token=environment["BID_AGENT_SCORING_AUTH_TOKEN"],
            vendor_key=environment["BID_AGENT_SCORING_VENDOR_KEY"],
            timeout_seconds=timeout_seconds,
        )
    )
    return ScoringDeploymentConfig(
        kind=kind,
        provider=provider,
        provider_name=provider.provider_name,
        endpoint=endpoint,
        remote_kind=kind,
    )


def _validate_requirement_secret(environment: Mapping[str, str], key: str, *, when: str) -> None:
    raw = environment.get(key)
    if raw is None or not raw.strip():
        raise RuntimeError(f"{key} is required when {when}")
    if raw != raw.strip() or len(raw) < 16 or not raw.isprintable():
        raise RuntimeError(
            f"{key} must be at least 16 printable characters with no surrounding whitespace"
        )


def _validate_remote_requirement_provider_config(
    *,
    environment: Mapping[str, str],
    kind: str,
) -> RequirementDeploymentConfig:
    when = f"BID_AGENT_REQUIREMENT_PROVIDER_KIND={kind}"
    endpoint = _required_environment_value(environment, "BID_AGENT_REQUIREMENT_ENDPOINT", when=when)
    model_name = _required_environment_value(
        environment,
        "BID_AGENT_REQUIREMENT_MODEL_NAME",
        when=when,
    )
    tenant_id = _required_environment_value(
        environment,
        "BID_AGENT_REQUIREMENT_TENANT_ID",
        when=when,
    )
    _validate_requirement_secret(environment, "BID_AGENT_REQUIREMENT_AUTH_TOKEN", when=when)
    _validate_requirement_secret(environment, "BID_AGENT_REQUIREMENT_VENDOR_KEY", when=when)
    timeout_seconds = _parse_required_float_environment_value(
        environment,
        "BID_AGENT_REQUIREMENT_TIMEOUT_SECONDS",
        when=when,
        minimum=0.001,
    )
    provider = HttpRequirementLLMProvider(
        HttpRequirementLLMProviderConfig(
            endpoint=endpoint,
            model_name=model_name,
            tenant_id=tenant_id,
            auth_token=environment["BID_AGENT_REQUIREMENT_AUTH_TOKEN"],
            vendor_key=environment["BID_AGENT_REQUIREMENT_VENDOR_KEY"],
            timeout_seconds=timeout_seconds,
        )
    )
    return RequirementDeploymentConfig(
        kind=kind,
        provider=provider,
        provider_name=provider.provider_name,
        endpoint=endpoint,
        remote_kind=kind,
    )


def _technical_parameter_environment_raw(
    environment: Mapping[str, str],
    key: str,
    aliases: tuple[str, ...] = (),
) -> tuple[str, str] | None:
    for candidate in (key, *aliases):
        raw = environment.get(candidate)
        if raw is not None and raw.strip():
            return candidate, raw
    return None


def _validate_technical_parameter_secret(
    environment: Mapping[str, str],
    key: str,
    *,
    when: str,
    aliases: tuple[str, ...] = (),
) -> str:
    resolved = _technical_parameter_environment_raw(environment, key, aliases)
    if resolved is None:
        raise RuntimeError(f"{key} is required when {when}")
    resolved_key, raw = resolved
    if raw != raw.strip() or len(raw) < 16 or not raw.isprintable():
        raise RuntimeError(
            f"{resolved_key} must be at least 16 printable characters "
            "with no surrounding whitespace"
        )
    return raw


def _required_technical_parameter_environment_value(
    environment: Mapping[str, str],
    key: str,
    *,
    when: str,
    aliases: tuple[str, ...] = (),
) -> str:
    resolved = _technical_parameter_environment_raw(environment, key, aliases)
    if resolved is not None:
        return resolved[1].strip()
    raise RuntimeError(f"{key} is required when {when}")


def _parse_required_technical_parameter_float_environment_value(
    environment: Mapping[str, str],
    key: str,
    *,
    when: str,
    minimum: float,
    aliases: tuple[str, ...] = (),
) -> float:
    raw = _required_technical_parameter_environment_value(
        environment,
        key,
        when=when,
        aliases=aliases,
    )
    try:
        value = float(raw)
    except ValueError as exc:
        raise RuntimeError(f"{key} must be a number") from exc
    if value < minimum:
        raise RuntimeError(f"{key} must be at least {minimum:g}")
    return value


def _validate_remote_technical_parameter_provider_config(
    *,
    environment: Mapping[str, str],
    kind: str,
) -> TechnicalParameterDeploymentConfig:
    when = f"{_TECHNICAL_PARAMETER_PROVIDER_KIND_KEY}={kind}"
    endpoint = _required_technical_parameter_environment_value(
        environment,
        "BID_AGENT_TECHNICAL_ENDPOINT",
        when=when,
        aliases=("BID_AGENT_TECHNICAL_PARAMETER_ENDPOINT",),
    )
    model_name = _required_technical_parameter_environment_value(
        environment,
        "BID_AGENT_TECHNICAL_MODEL_NAME",
        when=when,
        aliases=("BID_AGENT_TECHNICAL_PARAMETER_MODEL_NAME",),
    )
    tenant_id = _required_technical_parameter_environment_value(
        environment,
        "BID_AGENT_TECHNICAL_TENANT_ID",
        when=when,
        aliases=("BID_AGENT_TECHNICAL_PARAMETER_TENANT_ID",),
    )
    auth_token = _validate_technical_parameter_secret(
        environment,
        "BID_AGENT_TECHNICAL_AUTH_TOKEN",
        when=when,
        aliases=("BID_AGENT_TECHNICAL_PARAMETER_AUTH_TOKEN",),
    )
    vendor_key = _validate_technical_parameter_secret(
        environment,
        "BID_AGENT_TECHNICAL_VENDOR_KEY",
        when=when,
        aliases=("BID_AGENT_TECHNICAL_PARAMETER_VENDOR_KEY",),
    )
    timeout_seconds = _parse_required_technical_parameter_float_environment_value(
        environment,
        "BID_AGENT_TECHNICAL_TIMEOUT_SECONDS",
        when=when,
        minimum=0.001,
        aliases=("BID_AGENT_TECHNICAL_PARAMETER_TIMEOUT_SECONDS",),
    )
    provider = HttpTechnicalParameterLLMProvider(
        HttpTechnicalParameterLLMProviderConfig(
            endpoint=endpoint,
            model_name=model_name,
            tenant_id=tenant_id,
            auth_token=auth_token,
            vendor_key=vendor_key,
            timeout_seconds=timeout_seconds,
        )
    )
    return TechnicalParameterDeploymentConfig(
        kind=kind,
        provider=provider,
        provider_name=provider.provider_name,
        endpoint=endpoint,
        remote_kind=kind,
    )


def _validate_trace_auth_token(environment: Mapping[str, str], *, when: str) -> None:
    key = "BID_AGENT_TRACE_AUTH_TOKEN"
    raw = environment.get(key)
    if raw is None or not raw.strip():
        raise RuntimeError(f"{key} is required when {when}")
    if raw != raw.strip() or len(raw) < 16 or not raw.isprintable():
        raise RuntimeError(
            "BID_AGENT_TRACE_AUTH_TOKEN must be at least 16 printable characters "
            "with no surrounding whitespace"
        )


def _parse_trace_headers(environment: Mapping[str, str], *, when: str) -> dict[str, str]:
    key = "BID_AGENT_TRACE_HEADERS"
    raw = _required_environment_value(environment, key, when=when)
    headers: dict[str, str] = {}
    for item in raw.split(","):
        if ":" not in item:
            raise RuntimeError("BID_AGENT_TRACE_HEADERS must be comma-separated name:value pairs")
        name, value = (part.strip() for part in item.split(":", 1))
        if not name or not value:
            raise RuntimeError("BID_AGENT_TRACE_HEADERS must be comma-separated name:value pairs")
        if name.lower() in {"authorization", "proxy-authorization"}:
            raise RuntimeError(
                "BID_AGENT_TRACE_HEADERS must not include authorization headers; "
                "use BID_AGENT_TRACE_AUTH_TOKEN"
            )
        if any(ord(char) < 33 or ord(char) > 126 or char == ":" for char in name):
            raise RuntimeError("BID_AGENT_TRACE_HEADERS contains an invalid header name")
        if "\r" in value or "\n" in value or not value.isprintable():
            raise RuntimeError("BID_AGENT_TRACE_HEADERS contains an invalid header value")
        headers[name] = value
    return headers


def _build_local_trace_provider(kind: str) -> TraceProvider:
    if kind == "logging":
        return LoggingTraceProvider()
    if kind in {"memory", "in_memory"}:
        return InMemoryTraceProvider()
    return NoopTraceProvider()


def _build_trace_deployment_config(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> TraceDeploymentConfig:
    raw_kind = environment.get("BID_AGENT_TRACE_PROVIDER_KIND")
    if raw_kind is None or not raw_kind.strip():
        if _trace_provider_allowed(mode=mode, environment=environment):
            provider: TraceProvider = NoopTraceProvider()
            return TraceDeploymentConfig(
                kind="noop",
                trace_provider=provider,
                provider_name=provider.provider_name,
                endpoint=provider.endpoint,
            )
        return TraceDeploymentConfig(kind="disabled")

    kind = _normalized_provider_kind(raw_kind)
    if kind in _DISABLED_TRACE_PROVIDER_KINDS:
        return TraceDeploymentConfig(kind=kind)
    if kind in _LOCAL_TRACE_PROVIDER_KINDS:
        if not _trace_provider_allowed(mode=mode, environment=environment):
            raise RuntimeError(
                f"BID_AGENT_TRACE_PROVIDER_KIND={kind} is not allowed in PRIVATE "
                "or production deployments"
            )
        provider = _build_local_trace_provider(kind)
        return TraceDeploymentConfig(
            kind=kind,
            trace_provider=provider,
            provider_name=provider.provider_name,
            endpoint=provider.endpoint,
        )
    if kind in _REMOTE_TRACE_PROVIDER_KINDS:
        when = f"BID_AGENT_TRACE_PROVIDER_KIND={kind}"
        endpoint = _required_environment_value(environment, "BID_AGENT_TRACE_ENDPOINT", when=when)
        timeout_seconds = _parse_required_float_environment_value(
            environment,
            "BID_AGENT_TRACE_TIMEOUT_SECONDS",
            when=when,
            minimum=0.001,
        )
        headers = _parse_trace_headers(environment, when=when)
        _validate_trace_auth_token(environment, when=when)
        provider = HttpTraceProvider(
            HttpTraceProviderConfig(
                endpoint=endpoint,
                provider_name=f"{kind}-trace",
                timeout_seconds=timeout_seconds,
                headers=headers,
                auth_token=environment["BID_AGENT_TRACE_AUTH_TOKEN"],
                protocol=kind,
            )
        )
        return TraceDeploymentConfig(
            kind=kind,
            trace_provider=provider,
            provider_name=provider.provider_name,
            endpoint=provider.endpoint,
            remote_kind=kind,
        )
    raise RuntimeError(
        "BID_AGENT_TRACE_PROVIDER_KIND must be none, disabled, noop, logging, memory, http, or otlp"
    )


_S3_CLOUD_IDENTITY_ENV_KEYS = frozenset(
    {
        "AWS_ROLE_ARN",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "AWS_PROFILE",
        "AWS_DEFAULT_PROFILE",
    }
)


def _s3_cloud_identity_configured(environment: Mapping[str, str]) -> bool:
    return any(environment.get(key, "").strip() for key in _S3_CLOUD_IDENTITY_ENV_KEYS)


def _resolve_s3_authentication(
    *, environment: Mapping[str, str], when: str
) -> tuple[str | None, str | None]:
    access_key_id = environment.get("BID_AGENT_S3_ACCESS_KEY_ID", "").strip()
    secret_access_key = environment.get("BID_AGENT_S3_SECRET_ACCESS_KEY", "").strip()
    if access_key_id or secret_access_key:
        if not access_key_id:
            raise RuntimeError(f"BID_AGENT_S3_ACCESS_KEY_ID is required when {when}")
        if not secret_access_key:
            raise RuntimeError(f"BID_AGENT_S3_SECRET_ACCESS_KEY is required when {when}")
        return access_key_id, secret_access_key
    if _s3_cloud_identity_configured(environment):
        return None, None
    raise RuntimeError(
        f"{when} requires BID_AGENT_S3_ACCESS_KEY_ID and BID_AGENT_S3_SECRET_ACCESS_KEY, "
        "or a cloud identity such as AWS_ROLE_ARN and AWS_WEB_IDENTITY_TOKEN_FILE"
    )


def _build_artifact_storage(
    *, data_dir: Path, environment: Mapping[str, str]
) -> ArtifactStorageProvider:
    kind = environment.get("BID_AGENT_ARTIFACT_STORAGE", "local").strip().lower()
    if kind == "local":
        return LocalArtifactStorageProvider((data_dir / "exports").resolve().parent)
    if kind != "s3":
        raise RuntimeError("BID_AGENT_ARTIFACT_STORAGE must be local or s3")
    when = "BID_AGENT_ARTIFACT_STORAGE=s3"
    endpoint_url = _required_environment_value(
        environment,
        "BID_AGENT_S3_ENDPOINT_URL",
        when=when,
    )
    access_key_id, secret_access_key = _resolve_s3_authentication(
        environment=environment,
        when=when,
    )
    return S3ArtifactStorageProvider(
        bucket=_required_environment_value(
            environment,
            "BID_AGENT_S3_BUCKET",
            when=when,
        ),
        region=_required_environment_value(
            environment,
            "BID_AGENT_S3_REGION",
            when=when,
        ),
        endpoint_url=endpoint_url,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        prefix=environment.get("BID_AGENT_S3_PREFIX", "").strip(),
        presign_seconds=_parse_int_environment_value(
            environment,
            "BID_AGENT_S3_PRESIGN_SECONDS",
            default="300",
            minimum=1,
            maximum=86400,
        ),
        connect_timeout_seconds=_parse_float_environment_value(
            environment,
            "BID_AGENT_S3_CONNECT_TIMEOUT_SECONDS",
            default="5",
            minimum=0.001,
        ),
        read_timeout_seconds=_parse_float_environment_value(
            environment,
            "BID_AGENT_S3_READ_TIMEOUT_SECONDS",
            default="30",
            minimum=0.001,
        ),
        max_attempts=_parse_int_environment_value(
            environment,
            "BID_AGENT_S3_MAX_ATTEMPTS",
            default="3",
            minimum=1,
            maximum=10,
        ),
    )


def _build_artifact_scanner(
    *, mode: DeploymentMode, environment: Mapping[str, str]
) -> ArtifactSecurityScanner:
    kind = environment.get("BID_AGENT_ARTIFACT_SCANNER", "none").strip().lower()
    if kind not in {"none", "noop", "clamav", "clamd"}:
        raise RuntimeError("BID_AGENT_ARTIFACT_SCANNER must be none, noop, clamav, or clamd")
    if kind in {"clamav", "clamd"}:
        host = environment.get("BID_AGENT_CLAMAV_HOST", "127.0.0.1").strip()
        if not host:
            raise RuntimeError(
                "BID_AGENT_CLAMAV_HOST is required when BID_AGENT_ARTIFACT_SCANNER=clamav"
            )
        return ClamAVArtifactSecurityScanner(
            host=host,
            port=_parse_int_environment_value(
                environment,
                "BID_AGENT_CLAMAV_PORT",
                default="3310",
                minimum=1,
                maximum=65535,
            ),
            timeout_seconds=_parse_float_environment_value(
                environment,
                "BID_AGENT_CLAMAV_TIMEOUT_SECONDS",
                default="5",
                minimum=0.001,
            ),
            max_scan_bytes=_parse_int_environment_value(
                environment,
                "BID_AGENT_CLAMAV_MAX_SCAN_BYTES",
                default=str(CLAMAV_MAX_SCAN_BYTES_DEFAULT),
                minimum=1,
                maximum=1024 * 1024 * 1024,
            ),
        )
    storage_kind = environment.get("BID_AGENT_ARTIFACT_STORAGE", "local").strip().lower()
    deployment_environment = environment.get("BID_AGENT_ENVIRONMENT", "development").strip().lower()
    noop_allowed = (
        mode is DeploymentMode.PUBLIC_DEMO
        and storage_kind == "local"
        and deployment_environment in {"development", "test"}
    )
    if kind in {"none", "noop"} and noop_allowed:
        from application import NoopArtifactSecurityScanner

        return NoopArtifactSecurityScanner()
    raise RuntimeError("production artifact storage requires BID_AGENT_ARTIFACT_SCANNER=clamav")


def _build_retrieval_deployment_config(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> RetrievalDeploymentConfig:
    retrieval_mode = environment.get("BID_AGENT_RETRIEVAL_MODE", "keyword").strip().lower()
    if retrieval_mode not in _RETRIEVAL_MODES:
        raise RuntimeError("BID_AGENT_RETRIEVAL_MODE must be keyword, vector, or hybrid")
    if retrieval_mode == "keyword":
        _validate_unused_retrieval_provider_kinds(environment)
        return RetrievalDeploymentConfig(mode=retrieval_mode)

    when = f"BID_AGENT_RETRIEVAL_MODE={retrieval_mode}"
    embedding_kind = _normalized_provider_kind(
        _required_environment_value(
            environment,
            "BID_AGENT_EMBEDDING_PROVIDER_KIND",
            when=when,
        )
    )
    vector_store_kind = _normalized_provider_kind(
        _required_environment_value(
            environment,
            "BID_AGENT_VECTOR_STORE_KIND",
            when=when,
        )
    )
    embedding_dimension = _parse_required_int_environment_value(
        environment,
        "BID_AGENT_EMBEDDING_DIMENSION",
        when=when,
        minimum=1,
        maximum=65536,
    )
    vector_dimension = _parse_required_int_environment_value(
        environment,
        "BID_AGENT_VECTOR_DIMENSION",
        when=when,
        minimum=1,
        maximum=65536,
    )
    if embedding_dimension != vector_dimension:
        raise RuntimeError("BID_AGENT_EMBEDDING_DIMENSION must match BID_AGENT_VECTOR_DIMENSION")
    embedding_provider = _build_embedding_provider(
        kind=embedding_kind,
        dimensions=embedding_dimension,
        retrieval_mode=retrieval_mode,
        environment=environment,
    )
    vector_store_endpoint = _validate_vector_store_config(
        mode=mode,
        environment=environment,
        kind=vector_store_kind,
        retrieval_mode=retrieval_mode,
    )
    return RetrievalDeploymentConfig(
        mode=retrieval_mode,
        embedding_provider=embedding_provider,
        embedding_provider_kind=embedding_kind,
        embedding_remote_kind=(
            embedding_kind if embedding_kind in _REMOTE_EMBEDDING_PROVIDER_KINDS else None
        ),
        vector_store_kind=vector_store_kind,
        vector_store_endpoint=vector_store_endpoint,
        vector_dimension=vector_dimension,
    )


def _validate_unused_retrieval_provider_kinds(environment: Mapping[str, str]) -> None:
    embedding_kind = environment.get("BID_AGENT_EMBEDDING_PROVIDER_KIND")
    if embedding_kind is not None and _normalized_provider_kind(embedding_kind) not in (
        _LOCAL_HASH_EMBEDDING_KINDS | _REMOTE_EMBEDDING_PROVIDER_KINDS | _STAND_IN_EMBEDDING_KINDS
    ):
        raise RuntimeError(
            "BID_AGENT_EMBEDDING_PROVIDER_KIND must be local_hash, http, vendor, none, or fake"
        )
    vector_store_kind = environment.get("BID_AGENT_VECTOR_STORE_KIND")
    if vector_store_kind is not None and _normalized_provider_kind(vector_store_kind) not in (
        _LOCAL_VECTOR_STORE_KINDS | _REMOTE_VECTOR_STORE_KINDS | _STAND_IN_VECTOR_STORE_KINDS
    ):
        raise RuntimeError(
            "BID_AGENT_VECTOR_STORE_KIND must be none, memory, qdrant, milvus, pgvector, or fake"
        )


def _build_embedding_provider(
    *,
    kind: str,
    dimensions: int,
    retrieval_mode: str,
    environment: Mapping[str, str],
) -> EmbeddingProvider:
    if kind in _STAND_IN_EMBEDDING_KINDS:
        raise RuntimeError(
            f"BID_AGENT_EMBEDDING_PROVIDER_KIND={kind} is not allowed when "
            f"BID_AGENT_RETRIEVAL_MODE={retrieval_mode}"
        )
    if kind in _LOCAL_HASH_EMBEDDING_KINDS:
        return LocalHashEmbeddingProvider(dimensions=dimensions)
    if kind in _REMOTE_EMBEDDING_PROVIDER_KINDS:
        return _build_remote_embedding_provider(
            kind=kind,
            dimensions=dimensions,
            environment=environment,
        )
    raise RuntimeError("BID_AGENT_EMBEDDING_PROVIDER_KIND must be local_hash, http, or vendor")


def _validate_embedding_secret(environment: Mapping[str, str], key: str, *, when: str) -> None:
    raw = environment.get(key)
    if raw is None or not raw.strip():
        raise RuntimeError(f"{key} is required when {when}")
    if raw != raw.strip() or len(raw) < 16 or not raw.isprintable():
        raise RuntimeError(
            f"{key} must be at least 16 printable characters with no surrounding whitespace"
        )


def _build_remote_embedding_provider(
    *,
    kind: str,
    dimensions: int,
    environment: Mapping[str, str],
) -> EmbeddingProvider:
    when = f"BID_AGENT_EMBEDDING_PROVIDER_KIND={kind}"
    endpoint = _required_environment_value(environment, "BID_AGENT_EMBEDDING_ENDPOINT", when=when)
    model_name = _required_environment_value(
        environment,
        "BID_AGENT_EMBEDDING_MODEL_NAME",
        when=when,
    )
    tenant_id = _required_environment_value(
        environment,
        "BID_AGENT_EMBEDDING_TENANT_ID",
        when=when,
    )
    _validate_embedding_secret(environment, "BID_AGENT_EMBEDDING_AUTH_TOKEN", when=when)
    _validate_embedding_secret(environment, "BID_AGENT_EMBEDDING_VENDOR_KEY", when=when)
    timeout_seconds = _parse_required_float_environment_value(
        environment,
        "BID_AGENT_EMBEDDING_TIMEOUT_SECONDS",
        when=when,
        minimum=0.001,
    )
    return HttpEmbeddingProvider(
        HttpEmbeddingProviderConfig(
            endpoint=endpoint,
            model_name=model_name,
            tenant_id=tenant_id,
            auth_token=environment["BID_AGENT_EMBEDDING_AUTH_TOKEN"],
            vendor_key=environment["BID_AGENT_EMBEDDING_VENDOR_KEY"],
            timeout_seconds=timeout_seconds,
            dimensions=dimensions,
        )
    )


def _validate_vector_store_config(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
    kind: str,
    retrieval_mode: str,
) -> str:
    if kind in _STAND_IN_VECTOR_STORE_KINDS:
        raise RuntimeError(
            f"BID_AGENT_VECTOR_STORE_KIND={kind} is not allowed when "
            f"BID_AGENT_RETRIEVAL_MODE={retrieval_mode}"
        )
    if kind in _LOCAL_VECTOR_STORE_KINDS:
        if not _local_vector_store_allowed(mode=mode, environment=environment):
            raise RuntimeError(
                "BID_AGENT_VECTOR_STORE_KIND=memory is not allowed in PRIVATE or production "
                "retrieval deployments"
            )
        return "local://in-memory-vector-store"
    if kind in _REMOTE_VECTOR_STORE_KINDS:
        _validate_remote_vector_store_config(environment=environment, kind=kind)
    raise RuntimeError(
        "BID_AGENT_VECTOR_STORE_KIND must be none, memory, qdrant, milvus, pgvector, or fake"
    )


def _local_vector_store_allowed(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> bool:
    deployment_environment = environment.get("BID_AGENT_ENVIRONMENT", "development").strip().lower()
    return mode is DeploymentMode.PUBLIC_DEMO and deployment_environment in {"development", "test"}


def _validate_remote_vector_store_config(
    *,
    environment: Mapping[str, str],
    kind: str,
) -> None:
    when = f"BID_AGENT_VECTOR_STORE_KIND={kind}"
    _required_environment_value(environment, "BID_AGENT_VECTOR_STORE_ENDPOINT", when=when)
    _required_environment_value(environment, "BID_AGENT_VECTOR_STORE_COLLECTION", when=when)
    _required_environment_value(environment, "BID_AGENT_VECTOR_STORE_API_KEY", when=when)
    raise RuntimeError(f"BID_AGENT_VECTOR_STORE_KIND={kind} is not supported by this build")


def _build_retrieval_deployment_services(
    *,
    data_dir: Path,
    config: RetrievalDeploymentConfig,
    runtime_security_config: RuntimeSecurityConfig,
    provider_registry: ProviderRegistry,
) -> RetrievalDeploymentServices:
    if not config.enabled:
        return RetrievalDeploymentServices()
    if (
        config.embedding_provider is None
        or config.vector_store_kind not in _LOCAL_VECTOR_STORE_KINDS
        or config.vector_dimension is None
    ):
        raise RuntimeError("retrieval providers are not configured")
    repository = DocumentRepository(resolve_database_path(data_dir))
    vector_store: VectorStoreProvider = InMemoryVectorStoreProvider(
        repository=repository,
        embedding_provider=config.embedding_provider,
        dimensions=config.vector_dimension,
    )
    provider_registry = replace(
        provider_registry,
        public_embedding=config.embedding_provider,
        public_vector_store=vector_store,
        embedding=config.embedding_provider,
        vector_store=vector_store,
    )
    vector_service = VectorRetrievalService(
        repository=repository,
        provider_registry=provider_registry,
        runtime_security_config=runtime_security_config,
    )
    return RetrievalDeploymentServices(
        vector_retrieval_service=vector_service,
        hybrid_retrieval_service=(
            HybridRetrievalService(
                keyword_retrieval_service=DocumentRetrievalService(repository=repository),
                vector_retrieval_service=vector_service,
                config=HybridRetrievalConfig(),
            )
            if config.mode == "hybrid"
            else None
        ),
        provider_registry=provider_registry,
    )


def _build_deployment_provider_registry(
    *,
    mode: DeploymentMode,
    ocr_provider: OCRProvider,
    scoring_config: ScoringDeploymentConfig,
    retrieval_config: RetrievalDeploymentConfig,
    trace_config: TraceDeploymentConfig,
) -> ProviderRegistry:
    public_llm = scoring_config.provider or DeterministicScoringLLMProvider()
    return ProviderRegistry(
        public_llm=public_llm,
        private_llm=(
            public_llm if mode is DeploymentMode.PRIVATE and scoring_config.provider else None
        ),
        public_embedding=(
            retrieval_config.embedding_provider if mode is DeploymentMode.PUBLIC_DEMO else None
        ),
        private_embedding=(
            retrieval_config.embedding_provider if mode is DeploymentMode.PRIVATE else None
        ),
        public_trace=trace_config.trace_provider if mode is DeploymentMode.PUBLIC_DEMO else None,
        private_trace=trace_config.trace_provider if mode is DeploymentMode.PRIVATE else None,
        public_ocr=ocr_provider if mode is DeploymentMode.PUBLIC_DEMO else None,
        private_ocr=ocr_provider if mode is DeploymentMode.PRIVATE else None,
        embedding=retrieval_config.embedding_provider,
        trace=trace_config.trace_provider,
        ocr=ocr_provider,
    )


def _parse_mode(value: str | None) -> DeploymentMode:
    normalized = (value or "").strip()
    if not normalized:
        raise RuntimeError("BID_AGENT_DEPLOYMENT_MODE is required")
    try:
        return DeploymentMode(normalized)
    except ValueError as exc:
        raise RuntimeError("BID_AGENT_DEPLOYMENT_MODE must be PUBLIC_DEMO or PRIVATE") from exc


def _parse_bool(value: str | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on", "enabled"}:
        return True
    if normalized in {"0", "false", "no", "off", "disabled"}:
        return False
    raise RuntimeError(f"invalid boolean value: {value!r}")


def _parse_list(value: str | None) -> tuple[str, ...]:
    if value is None:
        return ()
    items = [item.strip() for item in value.split(",")]
    return tuple(item for item in items if item)


def _build_runtime_security_config(
    *,
    mode: DeploymentMode,
    ocr_provider: OCRProvider,
    scoring_config: ScoringDeploymentConfig | None = None,
    requirement_config: RequirementDeploymentConfig | None = None,
    technical_parameter_config: TechnicalParameterDeploymentConfig | None = None,
    authentication_service: AuthenticationService | None = None,
    artifact_storage: ArtifactStorageProvider | None = None,
    retrieval_config: RetrievalDeploymentConfig | None = None,
    trace_config: TraceDeploymentConfig | None = None,
    environment: Mapping[str, str] | None = None,
) -> RuntimeSecurityConfig:
    env = os.environ if environment is None else environment
    providers: list[ProviderEndpointConfig] = [
        ProviderEndpointConfig(
            kind=ProviderKind.DOCUMENT_PARSER,
            name=_LOCAL_DOCUMENT_PARSER_NAME,
            endpoint=_LOCAL_DOCUMENT_PARSER_ENDPOINT,
            deployment_scope=DeploymentScope.PRIVATE,
            data_retention=DataRetention.NONE,
            telemetry_enabled=False,
        ),
        ProviderEndpointConfig(
            kind=ProviderKind.OCR,
            name=ocr_provider.provider_name,
            endpoint=ocr_provider.endpoint,
            deployment_scope=(
                DeploymentScope.PRIVATE
                if mode is DeploymentMode.PRIVATE
                else DeploymentScope.PUBLIC
            ),
            data_retention=DataRetention.NONE,
            telemetry_enabled=False,
        ),
    ]
    if scoring_config is not None and scoring_config.enabled:
        # The deterministic provider runs in-process behind a `local://` endpoint, so it
        # is declared with the same PRIVATE scope as the local document parser.
        scoring_endpoint = scoring_config.endpoint
        if scoring_endpoint is None:
            raise RuntimeError("BID_AGENT_SCORING_ENDPOINT is required for scoring providers")
        providers.append(
            ProviderEndpointConfig(
                kind=ProviderKind.LLM,
                name=scoring_config.provider_name or scoring_config.kind,
                endpoint=scoring_endpoint,
                deployment_scope=(
                    DeploymentScope.PRIVATE
                    if mode is DeploymentMode.PRIVATE or scoring_config.remote_kind is None
                    else DeploymentScope.PUBLIC
                ),
                data_retention=DataRetention.NONE,
                telemetry_enabled=False,
            )
        )
    if requirement_config is not None and requirement_config.enabled:
        requirement_endpoint = requirement_config.endpoint
        if requirement_endpoint is None:
            raise RuntimeError(
                "BID_AGENT_REQUIREMENT_ENDPOINT is required for requirement providers"
            )
        providers.append(
            ProviderEndpointConfig(
                kind=ProviderKind.LLM,
                name=requirement_config.provider_name or requirement_config.kind,
                endpoint=requirement_endpoint,
                deployment_scope=(
                    DeploymentScope.PRIVATE
                    if mode is DeploymentMode.PRIVATE or requirement_config.remote_kind is None
                    else DeploymentScope.PUBLIC
                ),
                data_retention=DataRetention.NONE,
                telemetry_enabled=False,
            )
        )
    if technical_parameter_config is not None and technical_parameter_config.enabled:
        technical_parameter_endpoint = technical_parameter_config.endpoint
        if technical_parameter_endpoint is None:
            raise RuntimeError("BID_AGENT_TECHNICAL_ENDPOINT is required for technical providers")
        providers.append(
            ProviderEndpointConfig(
                kind=ProviderKind.LLM,
                name=technical_parameter_config.provider_name or technical_parameter_config.kind,
                endpoint=technical_parameter_endpoint,
                deployment_scope=(
                    DeploymentScope.PRIVATE
                    if mode is DeploymentMode.PRIVATE
                    or technical_parameter_config.remote_kind is None
                    else DeploymentScope.PUBLIC
                ),
                data_retention=DataRetention.NONE,
                telemetry_enabled=False,
            )
        )
    if authentication_service is not None and isinstance(
        authentication_service.provider, OidcJwtAuthProvider
    ):
        for endpoint in (
            authentication_service.provider.config.issuer_url,
            authentication_service.provider.config.jwks_url,
        ):
            providers.append(
                ProviderEndpointConfig(
                    kind=ProviderKind.IDENTITY,
                    name="oidc-jwt",
                    endpoint=endpoint,
                    deployment_scope=(
                        DeploymentScope.PRIVATE
                        if mode is DeploymentMode.PRIVATE
                        else DeploymentScope.PUBLIC
                    ),
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                )
            )
    if isinstance(artifact_storage, S3ArtifactStorageProvider):
        if artifact_storage.endpoint_url:
            providers.append(
                ProviderEndpointConfig(
                    kind=ProviderKind.OBJECT_STORAGE,
                    name="s3-compatible",
                    endpoint=artifact_storage.endpoint_url,
                    deployment_scope=(
                        DeploymentScope.PRIVATE
                        if mode is DeploymentMode.PRIVATE
                        else DeploymentScope.PUBLIC
                    ),
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                )
            )
    if (
        retrieval_config is not None
        and retrieval_config.embedding_provider is not None
        and retrieval_config.vector_store_endpoint is not None
    ):
        providers.extend(
            (
                ProviderEndpointConfig(
                    kind=ProviderKind.EMBEDDING,
                    name=retrieval_config.embedding_provider.model_name,
                    endpoint=retrieval_config.embedding_provider.endpoint,
                    deployment_scope=(
                        DeploymentScope.PRIVATE
                        if mode is DeploymentMode.PRIVATE
                        or retrieval_config.embedding_remote_kind is None
                        else DeploymentScope.PUBLIC
                    ),
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                ),
                ProviderEndpointConfig(
                    kind=ProviderKind.VECTOR_STORE,
                    name=retrieval_config.vector_store_kind or "vector-store",
                    endpoint=retrieval_config.vector_store_endpoint,
                    deployment_scope=(
                        DeploymentScope.PRIVATE
                        if mode is DeploymentMode.PRIVATE
                        or retrieval_config.vector_store_kind in _LOCAL_VECTOR_STORE_KINDS
                        else DeploymentScope.PUBLIC
                    ),
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                ),
            )
        )
    if trace_config is not None and trace_config.remote_kind is not None:
        trace_endpoint = trace_config.endpoint
        if trace_endpoint is None:
            raise RuntimeError("BID_AGENT_TRACE_ENDPOINT is required for remote trace providers")
        providers.append(
            ProviderEndpointConfig(
                kind=ProviderKind.TRACE,
                name=trace_config.provider_name or trace_config.kind,
                endpoint=trace_endpoint,
                deployment_scope=(
                    DeploymentScope.PRIVATE
                    if mode is DeploymentMode.PRIVATE
                    else DeploymentScope.PUBLIC
                ),
                data_retention=DataRetention.NONE,
                telemetry_enabled=True,
            )
        )
    return RuntimeSecurityConfig(
        mode=mode,
        providers=tuple(providers),
        private_allowlist=NetworkAllowlist(
            allowed_domains=_parse_list(env.get("BID_AGENT_PRIVATE_ALLOWED_DOMAINS")),
            allowed_cidrs=_parse_list(env.get("BID_AGENT_PRIVATE_ALLOWED_CIDRS")),
        ),
        environment=environment,
    )


def _build_ocr_provider(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> OCRProvider:
    provider = build_ocr_provider_from_environment(environment=environment)
    if mode is DeploymentMode.PRIVATE and isinstance(provider, FakeOCRProvider):
        raise RuntimeError("BID_AGENT_OCR_PROVIDER_KIND=fake is not allowed in PRIVATE mode")
    return provider


def _build_scoring_llm_provider(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> ScoringDeploymentConfig:
    raw_kind = environment.get("BID_AGENT_SCORING_PROVIDER_KIND")
    if raw_kind is None or not raw_kind.strip():
        return ScoringDeploymentConfig(kind="disabled")

    kind = _normalized_provider_kind(raw_kind)
    if kind in _DISABLED_PROVIDER_KINDS:
        if _local_scoring_provider_allowed(mode=mode, environment=environment):
            return ScoringDeploymentConfig(kind=kind)
        raise RuntimeError(
            f"BID_AGENT_SCORING_PROVIDER_KIND={kind} is not allowed in PRIVATE or "
            "production deployments"
        )
    if kind in _LOCAL_SCORING_PROVIDER_KINDS:
        if not _local_scoring_provider_allowed(mode=mode, environment=environment):
            if mode is DeploymentMode.PRIVATE:
                raise RuntimeError(
                    f"BID_AGENT_SCORING_PROVIDER_KIND={kind} is not allowed in PRIVATE mode"
                )
            raise RuntimeError(
                f"BID_AGENT_SCORING_PROVIDER_KIND={kind} is not allowed in production deployments"
            )
        provider = build_scoring_llm_provider_from_environment(environment=environment)
        if provider is None:
            raise RuntimeError("scoring provider is not configured")
        return ScoringDeploymentConfig(
            kind=kind,
            provider=provider,
            provider_name=provider.provider_name,
            endpoint=provider.endpoint,
        )
    if kind in _REMOTE_SCORING_PROVIDER_KINDS:
        return _validate_remote_scoring_provider_config(environment=environment, kind=kind)
    raise RuntimeError(
        "BID_AGENT_SCORING_PROVIDER_KIND must be none, disabled, fake, local, "
        "heuristic, http, or vendor"
    )


def _build_requirement_llm_provider(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> RequirementDeploymentConfig:
    raw_kind = environment.get("BID_AGENT_REQUIREMENT_PROVIDER_KIND")
    if raw_kind is None or not raw_kind.strip():
        return RequirementDeploymentConfig(kind="disabled")

    kind = _normalized_provider_kind(raw_kind)
    if kind in _DISABLED_PROVIDER_KINDS:
        if _local_requirement_provider_allowed(mode=mode, environment=environment):
            return RequirementDeploymentConfig(kind=kind)
        raise RuntimeError(
            f"BID_AGENT_REQUIREMENT_PROVIDER_KIND={kind} is not allowed in PRIVATE or "
            "production deployments"
        )
    if kind in _LOCAL_REQUIREMENT_PROVIDER_KINDS:
        if not _local_requirement_provider_allowed(mode=mode, environment=environment):
            if mode is DeploymentMode.PRIVATE:
                raise RuntimeError(
                    f"BID_AGENT_REQUIREMENT_PROVIDER_KIND={kind} is not allowed in PRIVATE mode"
                )
            raise RuntimeError(
                f"BID_AGENT_REQUIREMENT_PROVIDER_KIND={kind} is not allowed in "
                "production deployments"
            )
        provider = build_requirement_llm_provider_from_environment(environment=environment)
        if provider is None:
            raise RuntimeError("requirement provider is not configured")
        return RequirementDeploymentConfig(
            kind=kind,
            provider=provider,
            provider_name=provider.provider_name,
            endpoint=provider.endpoint,
        )
    if kind in _REMOTE_REQUIREMENT_PROVIDER_KINDS:
        return _validate_remote_requirement_provider_config(environment=environment, kind=kind)
    raise RuntimeError(
        "BID_AGENT_REQUIREMENT_PROVIDER_KIND must be none, disabled, fake, local, "
        "heuristic, http, or vendor"
    )


def _build_technical_parameter_llm_provider(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> TechnicalParameterDeploymentConfig:
    raw_kind = environment.get(_TECHNICAL_PARAMETER_PROVIDER_KIND_KEY) or environment.get(
        _LEGACY_TECHNICAL_PARAMETER_PROVIDER_KIND_KEY
    )
    if raw_kind is None or not raw_kind.strip():
        return TechnicalParameterDeploymentConfig(kind="disabled")

    kind = _normalized_provider_kind(raw_kind)
    if kind in _DISABLED_PROVIDER_KINDS:
        if _local_technical_parameter_provider_allowed(mode=mode, environment=environment):
            return TechnicalParameterDeploymentConfig(kind=kind)
        raise RuntimeError(
            f"{_TECHNICAL_PARAMETER_PROVIDER_KIND_KEY}={kind} is not allowed in PRIVATE "
            "or production deployments"
        )
    if kind in _LOCAL_TECHNICAL_PARAMETER_PROVIDER_KINDS:
        if not _local_technical_parameter_provider_allowed(mode=mode, environment=environment):
            if mode is DeploymentMode.PRIVATE:
                raise RuntimeError(
                    f"{_TECHNICAL_PARAMETER_PROVIDER_KIND_KEY}={kind} is not allowed "
                    "in PRIVATE mode"
                )
            raise RuntimeError(
                f"{_TECHNICAL_PARAMETER_PROVIDER_KIND_KEY}={kind} is not allowed "
                "in production deployments"
            )
        provider = build_technical_parameter_llm_provider_from_environment(environment=environment)
        if provider is None:
            raise RuntimeError("technical parameter provider is not configured")
        return TechnicalParameterDeploymentConfig(
            kind=kind,
            provider=provider,
            provider_name=provider.provider_name,
            endpoint=provider.endpoint,
        )
    if kind in _REMOTE_TECHNICAL_PARAMETER_PROVIDER_KINDS:
        return _validate_remote_technical_parameter_provider_config(
            environment=environment,
            kind=kind,
        )
    raise RuntimeError(
        f"{_TECHNICAL_PARAMETER_PROVIDER_KIND_KEY} must be none, disabled, fake, local, "
        "heuristic, http, or vendor"
    )


def create_deployment_app(
    *,
    data_dir: Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> FastAPI:
    env = os.environ if environment is None else environment
    resolved_data_dir = data_dir or Path(env.get("BID_AGENT_DATA_DIR", ".bid-agent-data"))
    mode = _parse_mode(env.get("BID_AGENT_DEPLOYMENT_MODE"))
    ocr_provider = _build_ocr_provider(mode=mode, environment=env)
    scoring_config = _build_scoring_llm_provider(mode=mode, environment=env)
    requirement_config = _build_requirement_llm_provider(mode=mode, environment=env)
    technical_parameter_config = _build_technical_parameter_llm_provider(
        mode=mode,
        environment=env,
    )
    authentication_service = build_authentication_service_from_environment(
        deployment_mode=mode, environment=env
    )
    artifact_storage = _build_artifact_storage(data_dir=resolved_data_dir, environment=env)
    retrieval_config = _build_retrieval_deployment_config(mode=mode, environment=env)
    trace_config = _build_trace_deployment_config(mode=mode, environment=env)
    if mode is DeploymentMode.PRIVATE and authentication_service.config.mode not in {
        AuthMode.REQUIRED,
        AuthMode.OIDC,
    }:
        raise RuntimeError("PRIVATE deployments require required or OIDC authentication")
    runtime_security_config = _build_runtime_security_config(
        mode=mode,
        ocr_provider=ocr_provider,
        scoring_config=scoring_config,
        requirement_config=requirement_config,
        technical_parameter_config=technical_parameter_config,
        authentication_service=authentication_service,
        artifact_storage=artifact_storage,
        retrieval_config=retrieval_config,
        trace_config=trace_config,
        environment=env,
    )
    validation = validate_startup_security(runtime_security_config)
    validation.raise_if_denied()
    resolve_data_root(resolved_data_dir).mkdir(parents=True, exist_ok=True)
    provider_registry = _build_deployment_provider_registry(
        mode=mode,
        ocr_provider=ocr_provider,
        scoring_config=scoring_config,
        retrieval_config=retrieval_config,
        trace_config=trace_config,
    )
    retrieval_services = _build_retrieval_deployment_services(
        data_dir=resolved_data_dir,
        config=retrieval_config,
        runtime_security_config=runtime_security_config,
        provider_registry=provider_registry,
    )
    provider_registry = retrieval_services.provider_registry or provider_registry
    artifact_scanner = _build_artifact_scanner(mode=mode, environment=env)
    retention_days_raw = env.get("BID_AGENT_ARTIFACT_RETENTION_DAYS", "7")
    try:
        artifact_retention_days = int(retention_days_raw)
    except ValueError as exc:
        raise RuntimeError("BID_AGENT_ARTIFACT_RETENTION_DAYS must be an integer") from exc
    if artifact_retention_days <= 0:
        raise RuntimeError("BID_AGENT_ARTIFACT_RETENTION_DAYS must be positive")
    # An invalid approval secret raises here, before the app exists, so a deployment can
    # never serve exports with a configuration that was silently rejected.
    export_approval = build_export_approval_config_from_environment(environment=env)
    scoring_service: ScoringExtractionService | None = None
    if scoring_config.provider is not None:
        # The repository is opened on the same database file the API uses, and its
        # migration step needs the data directory to exist first.
        resolve_data_root(resolved_data_dir).mkdir(parents=True, exist_ok=True)
        scoring_service = ScoringExtractionService(
            document_repository=DocumentRepository(resolve_database_path(resolved_data_dir)),
            provider_registry=provider_registry,
            runtime_security_config=runtime_security_config,
            model_name=scoring_config.provider.provider_name,
        )
    requirement_service = (
        None
        if requirement_config.provider is None
        else build_requirement_extraction_service(
            data_dir=resolved_data_dir,
            runtime_security_config=runtime_security_config,
            requirement_llm_provider=requirement_config.provider,
            private_requirement_llm_provider=(
                requirement_config.provider if mode is DeploymentMode.PRIVATE else None
            ),
            model_name=requirement_config.provider.provider_name,
        )
    )
    technical_parameter_service: TechnicalParameterExtractionService | None = (
        None
        if technical_parameter_config.provider is None
        else build_technical_parameter_extraction_service(
            data_dir=resolved_data_dir,
            runtime_security_config=runtime_security_config,
            technical_parameter_llm_provider=technical_parameter_config.provider,
            private_technical_parameter_llm_provider=(
                technical_parameter_config.provider if mode is DeploymentMode.PRIVATE else None
            ),
            model_name=technical_parameter_config.provider.provider_name,
        )
    )
    app = create_app(
        data_dir=resolved_data_dir,
        ocr_provider=ocr_provider,
        scoring_service=scoring_service,
        requirement_service=requirement_service,
        technical_parameter_service=technical_parameter_service,
        retrieval_mode=retrieval_config.mode,
        vector_retrieval_service=retrieval_services.vector_retrieval_service,
        hybrid_retrieval_service=retrieval_services.hybrid_retrieval_service,
        enable_ocr_worker=_parse_bool(env.get("BID_AGENT_ENABLE_OCR_WORKER")),
        ocr_worker_poll_interval_seconds=float(
            env.get("BID_AGENT_OCR_WORKER_POLL_INTERVAL_SECONDS", "1.0")
        ),
        export_approval=export_approval,
        authentication_service=authentication_service,
        artifact_storage=artifact_storage,
        artifact_scanner=artifact_scanner,
        artifact_retention_days=artifact_retention_days,
        enable_artifact_maintenance=_parse_bool(
            env.get("BID_AGENT_ENABLE_ARTIFACT_MAINTENANCE"),
            default=mode is DeploymentMode.PRIVATE,
        ),
        artifact_maintenance_poll_interval_seconds=float(
            env.get("BID_AGENT_ARTIFACT_MAINTENANCE_POLL_INTERVAL_SECONDS", "300")
        ),
    )
    app.state.runtime_security_config = runtime_security_config
    app.state.startup_security_validation = validation
    app.state.provider_registry = provider_registry
    app.state.trace_provider = trace_config.trace_provider
    app.state.trace_deployment_config = trace_config
    app.state.technical_parameter_deployment_config = technical_parameter_config
    return app


def main() -> None:
    host = os.environ.get("BID_AGENT_HOST", "127.0.0.1")
    port = int(os.environ.get("BID_AGENT_PORT", "8000"))
    reload_enabled = _parse_bool(os.environ.get("BID_AGENT_RELOAD"))
    run(
        "api.launch:create_deployment_app",
        host=host,
        port=port,
        reload=reload_enabled,
        factory=True,
    )


if __name__ == "__main__":
    main()
