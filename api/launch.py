"""Deployment entrypoint for the HTTP backend."""

from __future__ import annotations

import os
from collections.abc import Mapping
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
    NetworkAllowlist,
    OidcJwtAuthProvider,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
    ScoringExtractionService,
    TechnicalParameterExtractionService,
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
    DeterministicRequirementLLMProvider,
    DeterministicScoringLLMProvider,
    DeterministicTechnicalParameterLLMProvider,
    FakeOCRProvider,
    OCRProvider,
    ProviderRegistry,
    build_ocr_provider_from_environment,
    build_requirement_llm_provider_from_environment,
    build_scoring_llm_provider_from_environment,
    build_technical_parameter_llm_provider_from_environment,
)

_LOCAL_DOCUMENT_PARSER_ENDPOINT = "local://local-document-parser"
_LOCAL_DOCUMENT_PARSER_NAME = "local-document-parser"
_LOCAL_DOCUMENT_PARSER_VERSION = "builtin"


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


def _build_artifact_storage(
    *, data_dir: Path, environment: Mapping[str, str]
) -> ArtifactStorageProvider:
    kind = environment.get("BID_AGENT_ARTIFACT_STORAGE", "local").strip().lower()
    if kind == "local":
        return LocalArtifactStorageProvider((data_dir / "exports").resolve().parent)
    if kind != "s3":
        raise RuntimeError("BID_AGENT_ARTIFACT_STORAGE must be local or s3")
    return S3ArtifactStorageProvider(
        bucket=_required_environment_value(
            environment,
            "BID_AGENT_S3_BUCKET",
            when="BID_AGENT_ARTIFACT_STORAGE=s3",
        ),
        region=_required_environment_value(
            environment,
            "BID_AGENT_S3_REGION",
            when="BID_AGENT_ARTIFACT_STORAGE=s3",
        ),
        endpoint_url=environment.get("BID_AGENT_S3_ENDPOINT_URL", "").strip() or None,
        access_key_id=environment.get("BID_AGENT_S3_ACCESS_KEY_ID", "").strip() or None,
        secret_access_key=environment.get("BID_AGENT_S3_SECRET_ACCESS_KEY", "").strip() or None,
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
    scoring_llm_provider: DeterministicScoringLLMProvider | None = None,
    requirement_llm_provider: DeterministicRequirementLLMProvider | None = None,
    technical_parameter_llm_provider: DeterministicTechnicalParameterLLMProvider | None = None,
    authentication_service: AuthenticationService | None = None,
    artifact_storage: ArtifactStorageProvider | None = None,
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
    if scoring_llm_provider is not None:
        # The deterministic provider runs in-process behind a `local://` endpoint, so it
        # is declared with the same PRIVATE scope as the local document parser.
        providers.append(
            ProviderEndpointConfig(
                kind=ProviderKind.LLM,
                name=scoring_llm_provider.provider_name,
                endpoint=scoring_llm_provider.endpoint,
                deployment_scope=DeploymentScope.PRIVATE,
                data_retention=DataRetention.NONE,
                telemetry_enabled=False,
            )
        )
    if requirement_llm_provider is not None:
        providers.append(
            ProviderEndpointConfig(
                kind=ProviderKind.LLM,
                name=requirement_llm_provider.provider_name,
                endpoint=requirement_llm_provider.endpoint,
                deployment_scope=DeploymentScope.PRIVATE,
                data_retention=DataRetention.NONE,
                telemetry_enabled=False,
            )
        )
    if technical_parameter_llm_provider is not None:
        providers.append(
            ProviderEndpointConfig(
                kind=ProviderKind.LLM,
                name=technical_parameter_llm_provider.provider_name,
                endpoint=technical_parameter_llm_provider.endpoint,
                deployment_scope=DeploymentScope.PRIVATE,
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
) -> DeterministicScoringLLMProvider | None:
    provider = build_scoring_llm_provider_from_environment(environment=environment)
    if provider is None:
        return None
    if mode is DeploymentMode.PRIVATE:
        # A stand-in provider must never silently answer PRIVATE traffic: fail at startup
        # instead of serving reproducible-but-synthetic scoring results.
        raise RuntimeError("BID_AGENT_SCORING_PROVIDER_KIND=fake is not allowed in PRIVATE mode")
    return provider


def _build_requirement_llm_provider(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> DeterministicRequirementLLMProvider | None:
    provider = build_requirement_llm_provider_from_environment(environment=environment)
    if provider is None:
        return None
    if mode is DeploymentMode.PRIVATE:
        # Same rule as scoring: synthetic requirement extraction must not stand in for a
        # real provider on authorized internal documents.
        raise RuntimeError(
            "BID_AGENT_REQUIREMENT_PROVIDER_KIND=fake is not allowed in PRIVATE mode"
        )
    return provider


def _build_technical_parameter_llm_provider(
    *,
    mode: DeploymentMode,
    environment: Mapping[str, str],
) -> DeterministicTechnicalParameterLLMProvider | None:
    provider = build_technical_parameter_llm_provider_from_environment(environment=environment)
    if provider is None:
        return None
    if mode is DeploymentMode.PRIVATE:
        raise RuntimeError(
            "BID_AGENT_TECHNICAL_PARAMETER_PROVIDER_KIND=fake is not allowed in PRIVATE mode"
        )
    return provider


def create_deployment_app(
    *,
    data_dir: Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> FastAPI:
    env = os.environ if environment is None else environment
    resolved_data_dir = data_dir or Path(env.get("BID_AGENT_DATA_DIR", ".bid-agent-data"))
    mode = _parse_mode(env.get("BID_AGENT_DEPLOYMENT_MODE"))
    ocr_provider = _build_ocr_provider(mode=mode, environment=env)
    scoring_llm_provider = _build_scoring_llm_provider(mode=mode, environment=env)
    requirement_llm_provider = _build_requirement_llm_provider(mode=mode, environment=env)
    technical_parameter_llm_provider = _build_technical_parameter_llm_provider(
        mode=mode,
        environment=env,
    )
    authentication_service = build_authentication_service_from_environment(
        deployment_mode=mode, environment=env
    )
    artifact_storage = _build_artifact_storage(data_dir=resolved_data_dir, environment=env)
    if mode is DeploymentMode.PRIVATE and authentication_service.config.mode not in {
        AuthMode.REQUIRED,
        AuthMode.OIDC,
    }:
        raise RuntimeError("PRIVATE deployments require required or OIDC authentication")
    runtime_security_config = _build_runtime_security_config(
        mode=mode,
        ocr_provider=ocr_provider,
        scoring_llm_provider=scoring_llm_provider,
        requirement_llm_provider=requirement_llm_provider,
        technical_parameter_llm_provider=technical_parameter_llm_provider,
        authentication_service=authentication_service,
        artifact_storage=artifact_storage,
        environment=env,
    )
    validation = validate_startup_security(runtime_security_config)
    validation.raise_if_denied()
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
    if scoring_llm_provider is not None:
        # The repository is opened on the same database file the API uses, and its
        # migration step needs the data directory to exist first.
        resolve_data_root(resolved_data_dir).mkdir(parents=True, exist_ok=True)
        scoring_service = ScoringExtractionService(
            document_repository=DocumentRepository(resolve_database_path(resolved_data_dir)),
            provider_registry=ProviderRegistry(public_llm=scoring_llm_provider),
            runtime_security_config=runtime_security_config,
        )
    requirement_service = (
        None
        if requirement_llm_provider is None
        else build_requirement_extraction_service(
            data_dir=resolved_data_dir,
            runtime_security_config=runtime_security_config,
            requirement_llm_provider=requirement_llm_provider,
            model_name=requirement_llm_provider.provider_name,
        )
    )
    technical_parameter_service: TechnicalParameterExtractionService | None = (
        None
        if technical_parameter_llm_provider is None
        else build_technical_parameter_extraction_service(
            data_dir=resolved_data_dir,
            runtime_security_config=runtime_security_config,
            technical_parameter_llm_provider=technical_parameter_llm_provider,
            model_name=technical_parameter_llm_provider.provider_name,
        )
    )
    app = create_app(
        data_dir=resolved_data_dir,
        ocr_provider=ocr_provider,
        scoring_service=scoring_service,
        requirement_service=requirement_service,
        technical_parameter_service=technical_parameter_service,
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
