"""Deployment entrypoint for the HTTP backend."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from fastapi import FastAPI
from uvicorn import run

from api.main import create_app, resolve_data_root, resolve_database_path
from application import (
    DataRetention,
    DeploymentScope,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
    ScoringExtractionService,
    build_export_approval_config_from_environment,
    validate_startup_security,
)
from domain import DeploymentMode, ProviderKind
from infrastructure import DocumentRepository
from providers import (
    DeterministicScoringLLMProvider,
    OCRProvider,
    ProviderRegistry,
    build_ocr_provider_from_environment,
    build_scoring_llm_provider_from_environment,
)

_LOCAL_DOCUMENT_PARSER_ENDPOINT = "local://local-document-parser"
_LOCAL_DOCUMENT_PARSER_NAME = "local-document-parser"
_LOCAL_DOCUMENT_PARSER_VERSION = "builtin"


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
    return RuntimeSecurityConfig(
        mode=mode,
        providers=tuple(providers),
        private_allowlist=NetworkAllowlist(
            allowed_domains=_parse_list(env.get("BID_AGENT_PRIVATE_ALLOWED_DOMAINS")),
            allowed_cidrs=_parse_list(env.get("BID_AGENT_PRIVATE_ALLOWED_CIDRS")),
        ),
        environment=environment,
    )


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


def create_deployment_app(
    *,
    data_dir: Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> FastAPI:
    env = os.environ if environment is None else environment
    mode = _parse_mode(env.get("BID_AGENT_DEPLOYMENT_MODE"))
    ocr_provider = build_ocr_provider_from_environment(environment=env)
    scoring_llm_provider = _build_scoring_llm_provider(mode=mode, environment=env)
    runtime_security_config = _build_runtime_security_config(
        mode=mode,
        ocr_provider=ocr_provider,
        scoring_llm_provider=scoring_llm_provider,
        environment=env,
    )
    validation = validate_startup_security(runtime_security_config)
    validation.raise_if_denied()
    # An invalid approval secret raises here, before the app exists, so a deployment can
    # never serve exports with a configuration that was silently rejected.
    export_approval = build_export_approval_config_from_environment(environment=env)
    resolved_data_dir = data_dir or Path(env.get("BID_AGENT_DATA_DIR", ".bid-agent-data"))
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
    app = create_app(
        data_dir=resolved_data_dir,
        ocr_provider=ocr_provider,
        scoring_service=scoring_service,
        enable_ocr_worker=_parse_bool(env.get("BID_AGENT_ENABLE_OCR_WORKER")),
        ocr_worker_poll_interval_seconds=float(
            env.get("BID_AGENT_OCR_WORKER_POLL_INTERVAL_SECONDS", "1.0")
        ),
        export_approval=export_approval,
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
