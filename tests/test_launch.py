from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from api.launch import create_deployment_app
from application import (
    ClamAVArtifactSecurityScanner,
    HybridRetrievalService,
    NoopArtifactSecurityScanner,
    VectorRetrievalService,
)
from application.security_validation import SecurityValidationError
from infrastructure import LocalArtifactStorageProvider, S3ArtifactStorageProvider
from providers import (
    DeterministicRequirementLLMProvider,
    DeterministicScoringLLMProvider,
    DeterministicTechnicalParameterLLMProvider,
    FakeOCRProvider,
    HttpEmbeddingProvider,
    HttpTraceProvider,
    InMemoryTraceProvider,
    InMemoryVectorStoreProvider,
    LocalHashEmbeddingProvider,
    LoggingTraceProvider,
    NoopTraceProvider,
)


def test_deployment_app_uses_environment_driven_fake_provider(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert isinstance(bundle.ocr_provider, FakeOCRProvider)
    assert bundle.ocr_provider.provider_name == "fake-ocr"
    assert bundle.document_service_config.storage_root == tmp_path / "deployment-data" / "documents"

    validation = cast(Any, app.state.startup_security_validation)
    assert validation.allowed
    assert app.state.ocr_worker is None


def test_public_demo_deployment_accepts_fake_analysis_providers(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_SCORING_PROVIDER_KIND": "fake",
        "BID_AGENT_REQUIREMENT_PROVIDER_KIND": "fake",
        "BID_AGENT_TECHNICAL_PROVIDER_KIND": "fake",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert isinstance(bundle.ocr_provider, FakeOCRProvider)
    assert isinstance(
        bundle.scoring_service.provider_registry.public_llm,
        DeterministicScoringLLMProvider,
    )
    assert isinstance(
        bundle.requirement_service.provider_registry.public_llm,
        DeterministicRequirementLLMProvider,
    )
    assert isinstance(
        bundle.technical_parameter_service.provider_registry.public_llm,
        DeterministicTechnicalParameterLLMProvider,
    )
    assert cast(Any, app.state.startup_security_validation).allowed


@pytest.mark.parametrize(
    ("provider_env_key", "provider_label"),
    [
        ("BID_AGENT_SCORING_PROVIDER_KIND", "scoring"),
        ("BID_AGENT_REQUIREMENT_PROVIDER_KIND", "requirement"),
        ("BID_AGENT_TECHNICAL_PROVIDER_KIND", "technical parameter"),
    ],
)
def test_private_deployment_refuses_fake_analysis_providers(
    tmp_path: Path,
    provider_env_key: str,
    provider_label: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
        "BID_AGENT_OCR_PROVIDER_KIND": "http",
        "BID_AGENT_OCR_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_OCR_PROVIDER_NAME": "internal-ocr",
        "BID_AGENT_OCR_PROVIDER_VERSION": "2026.08",
        "BID_AGENT_OCR_MODEL_NAME": "ocr-model",
        "BID_AGENT_OCR_TIMEOUT_SECONDS": "5",
        "BID_AGENT_PRIVATE_ALLOWED_CIDRS": "127.0.0.1/32",
        provider_env_key: "fake",
        "BID_AGENT_DATA_DIR": str(tmp_path / f"{provider_label}-deployment-data"),
    }

    with pytest.raises(
        RuntimeError,
        match=f"{provider_env_key}=fake is not allowed in PRIVATE mode",
    ):
        create_deployment_app(
            data_dir=tmp_path / f"{provider_label}-deployment-data",
            environment=env,
        )


@pytest.mark.parametrize(
    "provider_env",
    [
        {},
        {
            "BID_AGENT_SCORING_PROVIDER_KIND": "none",
            "BID_AGENT_REQUIREMENT_PROVIDER_KIND": "disabled",
            "BID_AGENT_TECHNICAL_PROVIDER_KIND": "none",
        },
    ],
)
def test_public_demo_deployment_keeps_unset_analysis_providers_disabled(
    tmp_path: Path,
    provider_env: dict[str, str],
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
        **provider_env,
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert bundle.scoring_service is None
    assert bundle.requirement_service is None
    assert bundle.technical_parameter_service is None
    assert cast(Any, app.state.startup_security_validation).allowed


@pytest.mark.parametrize(
    ("trace_kind", "expected_type"),
    [
        ("noop", NoopTraceProvider),
        ("logging", LoggingTraceProvider),
        ("memory", InMemoryTraceProvider),
    ],
)
@pytest.mark.parametrize("deployment_environment", ["development", "test"])
def test_public_demo_local_development_allows_lightweight_trace_providers(
    tmp_path: Path,
    trace_kind: str,
    expected_type: type[object],
    deployment_environment: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": deployment_environment,
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_TRACE_PROVIDER_KIND": trace_kind,
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    assert isinstance(app.state.trace_provider, expected_type)
    assert cast(Any, app.state.startup_security_validation).allowed


def test_public_demo_local_development_defaults_to_noop_trace_provider(
    tmp_path: Path,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    assert isinstance(app.state.trace_provider, NoopTraceProvider)


def test_private_deployment_keeps_trace_disabled_by_default(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
        "BID_AGENT_OCR_PROVIDER_KIND": "http",
        "BID_AGENT_OCR_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_OCR_PROVIDER_NAME": "internal-ocr",
        "BID_AGENT_OCR_PROVIDER_VERSION": "2026.08",
        "BID_AGENT_OCR_MODEL_NAME": "ocr-model",
        "BID_AGENT_OCR_TIMEOUT_SECONDS": "5",
        "BID_AGENT_PRIVATE_ALLOWED_CIDRS": "127.0.0.1/32",
        "BID_AGENT_ARTIFACT_SCANNER": "clamav",
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    assert app.state.trace_provider is None
    provider_kinds = {
        provider.kind for provider in cast(Any, app.state.runtime_security_config).providers
    }
    assert "TRACE" not in {kind.value for kind in provider_kinds}


@pytest.mark.parametrize(
    "env",
    [
        {
            "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
            "BID_AGENT_OCR_PROVIDER_KIND": "http",
            "BID_AGENT_OCR_ENDPOINT": "https://127.0.0.1:8443",
            "BID_AGENT_OCR_PROVIDER_NAME": "internal-ocr",
            "BID_AGENT_OCR_PROVIDER_VERSION": "2026.08",
            "BID_AGENT_OCR_MODEL_NAME": "ocr-model",
            "BID_AGENT_OCR_TIMEOUT_SECONDS": "5",
            "BID_AGENT_PRIVATE_ALLOWED_CIDRS": "127.0.0.1/32",
            "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        },
        {
            "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
            "BID_AGENT_ENVIRONMENT": "production",
            "BID_AGENT_OCR_PROVIDER_KIND": "fake",
            "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        },
    ],
)
@pytest.mark.parametrize("trace_kind", ["noop", "logging", "memory"])
def test_deployment_refuses_lightweight_trace_providers_for_private_or_production(
    tmp_path: Path,
    env: dict[str, str],
    trace_kind: str,
) -> None:
    env = {**env, "BID_AGENT_TRACE_PROVIDER_KIND": trace_kind}

    with pytest.raises(RuntimeError) as exc_info:
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    message = str(exc_info.value)
    assert "BID_AGENT_TRACE_PROVIDER_KIND" in message
    assert "not allowed" in message


def test_deployment_refuses_invalid_trace_provider_kind(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_TRACE_PROVIDER_KIND": "jaeger",
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_TRACE_PROVIDER_KIND must be"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize(
    ("missing_key", "expected_message"),
    [
        ("BID_AGENT_TRACE_ENDPOINT", "BID_AGENT_TRACE_ENDPOINT is required"),
        ("BID_AGENT_TRACE_TIMEOUT_SECONDS", "BID_AGENT_TRACE_TIMEOUT_SECONDS is required"),
        ("BID_AGENT_TRACE_HEADERS", "BID_AGENT_TRACE_HEADERS is required"),
        ("BID_AGENT_TRACE_AUTH_TOKEN", "BID_AGENT_TRACE_AUTH_TOKEN is required"),
    ],
)
def test_remote_trace_provider_requires_startup_configuration(
    tmp_path: Path,
    missing_key: str,
    expected_message: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_TRACE_PROVIDER_KIND": "http",
        "BID_AGENT_TRACE_ENDPOINT": "https://127.0.0.1:4318",
        "BID_AGENT_TRACE_TIMEOUT_SECONDS": "5",
        "BID_AGENT_TRACE_HEADERS": "x-bid-agent-env:test",
        "BID_AGENT_TRACE_AUTH_TOKEN": "trace-token-for-tests",
    }
    env.pop(missing_key)

    with pytest.raises(RuntimeError, match=expected_message):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize(
    ("key", "value", "expected_message"),
    [
        (
            "BID_AGENT_TRACE_TIMEOUT_SECONDS",
            "not-a-number",
            "BID_AGENT_TRACE_TIMEOUT_SECONDS must be a number",
        ),
        (
            "BID_AGENT_TRACE_TIMEOUT_SECONDS",
            "0",
            "BID_AGENT_TRACE_TIMEOUT_SECONDS must be at least",
        ),
        (
            "BID_AGENT_TRACE_HEADERS",
            "authorization:Bearer secret",
            "BID_AGENT_TRACE_HEADERS must not include authorization headers",
        ),
        (
            "BID_AGENT_TRACE_AUTH_TOKEN",
            "short",
            "BID_AGENT_TRACE_AUTH_TOKEN must be at least",
        ),
    ],
)
def test_remote_trace_provider_rejects_invalid_startup_parameters(
    tmp_path: Path,
    key: str,
    value: str,
    expected_message: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_TRACE_PROVIDER_KIND": "otlp",
        "BID_AGENT_TRACE_ENDPOINT": "https://127.0.0.1:4318",
        "BID_AGENT_TRACE_TIMEOUT_SECONDS": "5",
        "BID_AGENT_TRACE_HEADERS": "x-bid-agent-env:test",
        "BID_AGENT_TRACE_AUTH_TOKEN": "trace-token-for-tests",
        key: value,
    }

    with pytest.raises(RuntimeError, match=expected_message):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_remote_trace_provider_kind_builds_http_trace_provider(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_TRACE_PROVIDER_KIND": "otlp",
        "BID_AGENT_TRACE_ENDPOINT": "https://127.0.0.1:4318",
        "BID_AGENT_TRACE_TIMEOUT_SECONDS": "5",
        "BID_AGENT_TRACE_HEADERS": "x-bid-agent-env:test",
        "BID_AGENT_TRACE_AUTH_TOKEN": "trace-token-for-tests",
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    assert isinstance(app.state.trace_provider, HttpTraceProvider)
    assert app.state.trace_provider.provider_name == "otlp-trace"
    trace_provider_config = next(
        provider
        for provider in cast(Any, app.state.runtime_security_config).providers
        if provider.kind.value == "TRACE"
    )
    assert trace_provider_config.endpoint == "https://127.0.0.1:4318"
    assert trace_provider_config.telemetry_enabled


def test_private_deployment_rejects_remote_trace_provider(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
        "BID_AGENT_OCR_PROVIDER_KIND": "http",
        "BID_AGENT_OCR_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_OCR_PROVIDER_NAME": "internal-ocr",
        "BID_AGENT_OCR_PROVIDER_VERSION": "2026.08",
        "BID_AGENT_OCR_MODEL_NAME": "ocr-model",
        "BID_AGENT_OCR_TIMEOUT_SECONDS": "5",
        "BID_AGENT_PRIVATE_ALLOWED_CIDRS": "127.0.0.1/32",
        "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        "BID_AGENT_TRACE_PROVIDER_KIND": "http",
        "BID_AGENT_TRACE_ENDPOINT": "https://127.0.0.1:4318",
        "BID_AGENT_TRACE_TIMEOUT_SECONDS": "5",
        "BID_AGENT_TRACE_HEADERS": "x-bid-agent-env:test",
        "BID_AGENT_TRACE_AUTH_TOKEN": "trace-token-for-tests",
    }

    with pytest.raises(SecurityValidationError) as exc_info:
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    codes = {violation.code.value for violation in exc_info.value.violations}
    assert "PRIVATE_TELEMETRY_ENABLED" in codes


def test_private_deployment_rejects_non_allowlisted_http_provider(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
        "BID_AGENT_OCR_PROVIDER_KIND": "http",
        "BID_AGENT_OCR_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_OCR_PROVIDER_NAME": "internal-ocr",
        "BID_AGENT_OCR_PROVIDER_VERSION": "2026.08",
        "BID_AGENT_OCR_MODEL_NAME": "ocr-model",
        "BID_AGENT_OCR_TIMEOUT_SECONDS": "5",
    }

    with pytest.raises(SecurityValidationError) as exc_info:
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    codes = {violation.code.value for violation in exc_info.value.violations}
    assert "PRIVATE_ENDPOINT_NOT_ALLOWED" in codes


def test_private_deployment_refuses_fake_ocr_provider(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(RuntimeError, match="OCR_PROVIDER_KIND=fake is not allowed in PRIVATE mode"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize("retrieval_mode", ["vector", "hybrid"])
@pytest.mark.parametrize("deployment_environment", ["development", "test"])
def test_public_demo_deployment_allows_local_vector_retrieval(
    tmp_path: Path,
    retrieval_mode: str,
    deployment_environment: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": deployment_environment,
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_RETRIEVAL_MODE": retrieval_mode,
        "BID_AGENT_EMBEDDING_PROVIDER_KIND": "local_hash",
        "BID_AGENT_EMBEDDING_DIMENSION": "32",
        "BID_AGENT_VECTOR_STORE_KIND": "memory",
        "BID_AGENT_VECTOR_DIMENSION": "32",
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert bundle.retrieval_mode == retrieval_mode
    assert isinstance(bundle.vector_retrieval_service, VectorRetrievalService)
    assert isinstance(
        bundle.vector_retrieval_service.provider_registry.public_embedding,
        LocalHashEmbeddingProvider,
    )
    assert isinstance(
        bundle.vector_retrieval_service.provider_registry.public_vector_store,
        InMemoryVectorStoreProvider,
    )
    if retrieval_mode == "hybrid":
        assert isinstance(bundle.hybrid_retrieval_service, HybridRetrievalService)
    else:
        assert bundle.hybrid_retrieval_service is None
    assert cast(Any, app.state.startup_security_validation).allowed


@pytest.mark.parametrize("deployment_environment", ["development", "test"])
def test_public_demo_local_vector_retrieval_allows_http_embedding_provider(
    tmp_path: Path,
    deployment_environment: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": deployment_environment,
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_RETRIEVAL_MODE": "vector",
        "BID_AGENT_EMBEDDING_PROVIDER_KIND": "http",
        "BID_AGENT_EMBEDDING_ENDPOINT": "https://127.0.0.1:9443",
        "BID_AGENT_EMBEDDING_MODEL_NAME": "embedding-model",
        "BID_AGENT_EMBEDDING_TENANT_ID": "tenant-a",
        "BID_AGENT_EMBEDDING_AUTH_TOKEN": "embedding-token-for-tests",
        "BID_AGENT_EMBEDDING_VENDOR_KEY": "embedding-vendor-for-tests",
        "BID_AGENT_EMBEDDING_TIMEOUT_SECONDS": "5",
        "BID_AGENT_EMBEDDING_DIMENSION": "32",
        "BID_AGENT_VECTOR_STORE_KIND": "memory",
        "BID_AGENT_VECTOR_DIMENSION": "32",
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    provider_registry = bundle.vector_retrieval_service.provider_registry
    assert isinstance(provider_registry.public_embedding, HttpEmbeddingProvider)
    assert provider_registry is app.state.provider_registry
    embedding_provider_config = next(
        provider
        for provider in cast(Any, app.state.runtime_security_config).providers
        if provider.kind.value == "EMBEDDING"
    )
    assert embedding_provider_config.endpoint == "https://127.0.0.1:9443"


@pytest.mark.parametrize(
    "env",
    [
        {
            "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
            "BID_AGENT_OCR_PROVIDER_KIND": "http",
            "BID_AGENT_OCR_ENDPOINT": "https://127.0.0.1:8443",
            "BID_AGENT_OCR_PROVIDER_NAME": "internal-ocr",
            "BID_AGENT_OCR_PROVIDER_VERSION": "2026.08",
            "BID_AGENT_OCR_MODEL_NAME": "ocr-model",
            "BID_AGENT_OCR_TIMEOUT_SECONDS": "5",
            "BID_AGENT_PRIVATE_ALLOWED_CIDRS": "127.0.0.1/32",
            "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        },
        {
            "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
            "BID_AGENT_ENVIRONMENT": "production",
            "BID_AGENT_OCR_PROVIDER_KIND": "fake",
            "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        },
    ],
)
@pytest.mark.parametrize("vector_store_kind", ["memory", "fake", "none"])
def test_deployment_refuses_stand_in_vector_stores_for_private_or_production(
    tmp_path: Path,
    env: dict[str, str],
    vector_store_kind: str,
) -> None:
    env = {
        **env,
        "BID_AGENT_RETRIEVAL_MODE": "vector",
        "BID_AGENT_EMBEDDING_PROVIDER_KIND": "local_hash",
        "BID_AGENT_EMBEDDING_DIMENSION": "32",
        "BID_AGENT_VECTOR_STORE_KIND": vector_store_kind,
        "BID_AGENT_VECTOR_DIMENSION": "32",
    }

    with pytest.raises(RuntimeError) as exc_info:
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    message = str(exc_info.value)
    assert "BID_AGENT_VECTOR_STORE_KIND" in message
    assert "not allowed" in message


def test_deployment_refuses_invalid_vector_store_kind(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_RETRIEVAL_MODE": "vector",
        "BID_AGENT_EMBEDDING_PROVIDER_KIND": "local_hash",
        "BID_AGENT_EMBEDDING_DIMENSION": "32",
        "BID_AGENT_VECTOR_STORE_KIND": "weaviate",
        "BID_AGENT_VECTOR_DIMENSION": "32",
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_VECTOR_STORE_KIND must be"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize(
    ("missing_key", "expected_message"),
    [
        ("BID_AGENT_VECTOR_STORE_ENDPOINT", "BID_AGENT_VECTOR_STORE_ENDPOINT is required"),
        ("BID_AGENT_VECTOR_STORE_COLLECTION", "BID_AGENT_VECTOR_STORE_COLLECTION is required"),
        ("BID_AGENT_VECTOR_STORE_API_KEY", "BID_AGENT_VECTOR_STORE_API_KEY is required"),
    ],
)
def test_remote_vector_store_requires_startup_configuration(
    tmp_path: Path,
    missing_key: str,
    expected_message: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_RETRIEVAL_MODE": "vector",
        "BID_AGENT_EMBEDDING_PROVIDER_KIND": "local_hash",
        "BID_AGENT_EMBEDDING_DIMENSION": "32",
        "BID_AGENT_VECTOR_STORE_KIND": "qdrant",
        "BID_AGENT_VECTOR_DIMENSION": "32",
        "BID_AGENT_VECTOR_STORE_ENDPOINT": "https://vector.example.test",
        "BID_AGENT_VECTOR_STORE_COLLECTION": "bid-documents",
        "BID_AGENT_VECTOR_STORE_API_KEY": "test-key",
    }
    env.pop(missing_key)

    with pytest.raises(RuntimeError, match=expected_message):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_remote_vector_store_kind_fails_until_adapter_exists(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_RETRIEVAL_MODE": "vector",
        "BID_AGENT_EMBEDDING_PROVIDER_KIND": "local_hash",
        "BID_AGENT_EMBEDDING_DIMENSION": "32",
        "BID_AGENT_VECTOR_STORE_KIND": "qdrant",
        "BID_AGENT_VECTOR_DIMENSION": "32",
        "BID_AGENT_VECTOR_STORE_ENDPOINT": "https://vector.example.test",
        "BID_AGENT_VECTOR_STORE_COLLECTION": "bid-documents",
        "BID_AGENT_VECTOR_STORE_API_KEY": "test-key",
    }

    with pytest.raises(
        RuntimeError,
        match="BID_AGENT_VECTOR_STORE_KIND=qdrant is not supported by this build",
    ):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize(
    ("missing_key", "expected_message"),
    [
        ("BID_AGENT_EMBEDDING_DIMENSION", "BID_AGENT_EMBEDDING_DIMENSION is required"),
        ("BID_AGENT_VECTOR_DIMENSION", "BID_AGENT_VECTOR_DIMENSION is required"),
    ],
)
def test_vector_retrieval_requires_embedding_and_store_dimensions(
    tmp_path: Path,
    missing_key: str,
    expected_message: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_RETRIEVAL_MODE": "vector",
        "BID_AGENT_EMBEDDING_PROVIDER_KIND": "local_hash",
        "BID_AGENT_EMBEDDING_DIMENSION": "32",
        "BID_AGENT_VECTOR_STORE_KIND": "memory",
        "BID_AGENT_VECTOR_DIMENSION": "32",
    }
    env.pop(missing_key)

    with pytest.raises(RuntimeError, match=expected_message):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_vector_retrieval_rejects_dimension_mismatch(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_RETRIEVAL_MODE": "vector",
        "BID_AGENT_EMBEDDING_PROVIDER_KIND": "local_hash",
        "BID_AGENT_EMBEDDING_DIMENSION": "32",
        "BID_AGENT_VECTOR_STORE_KIND": "memory",
        "BID_AGENT_VECTOR_DIMENSION": "64",
    }

    with pytest.raises(RuntimeError, match="EMBEDDING_DIMENSION must match"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize("deployment_environment", ["development", "test"])
def test_public_demo_local_development_allows_noop_artifact_scanner(
    tmp_path: Path, deployment_environment: str
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": deployment_environment,
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_STORAGE": "local",
        "BID_AGENT_ARTIFACT_SCANNER": "noop",
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert isinstance(bundle.artifact_storage, LocalArtifactStorageProvider)
    assert isinstance(bundle.artifact_scanner, NoopArtifactSecurityScanner)


@pytest.mark.parametrize(
    "env",
    [
        {
            "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
            "BID_AGENT_ENVIRONMENT": "development",
            "BID_AGENT_OCR_PROVIDER_KIND": "fake",
            "BID_AGENT_ARTIFACT_STORAGE": "local",
            "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        },
        {
            "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
            "BID_AGENT_OCR_PROVIDER_KIND": "http",
            "BID_AGENT_OCR_ENDPOINT": "https://127.0.0.1:8443",
            "BID_AGENT_OCR_PROVIDER_NAME": "internal-ocr",
            "BID_AGENT_OCR_PROVIDER_VERSION": "2026.08",
            "BID_AGENT_OCR_MODEL_NAME": "ocr-model",
            "BID_AGENT_OCR_TIMEOUT_SECONDS": "5",
            "BID_AGENT_PRIVATE_ALLOWED_CIDRS": "127.0.0.1/32",
            "BID_AGENT_ARTIFACT_STORAGE": "local",
            "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        },
        {
            "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
            "BID_AGENT_ENVIRONMENT": "development",
            "BID_AGENT_OCR_PROVIDER_KIND": "fake",
            "BID_AGENT_ARTIFACT_STORAGE": "s3",
            "BID_AGENT_S3_ENDPOINT_URL": "https://127.0.0.1:9000",
            "BID_AGENT_S3_BUCKET": "artifacts",
            "BID_AGENT_S3_REGION": "cn-north-1",
            "BID_AGENT_S3_ACCESS_KEY_ID": "test-access-key",
            "BID_AGENT_S3_SECRET_ACCESS_KEY": "test-secret-key",
            "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        },
        {
            "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
            "BID_AGENT_ENVIRONMENT": "production",
            "BID_AGENT_OCR_PROVIDER_KIND": "fake",
            "BID_AGENT_ARTIFACT_STORAGE": "local",
            "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        },
    ],
)
def test_clamav_artifact_scanner_is_accepted_for_deployment_modes(
    tmp_path: Path,
    env: dict[str, str],
) -> None:
    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert isinstance(bundle.artifact_scanner, ClamAVArtifactSecurityScanner)
    if env["BID_AGENT_ARTIFACT_STORAGE"] == "s3":
        assert isinstance(bundle.artifact_storage, S3ArtifactStorageProvider)
    else:
        assert isinstance(bundle.artifact_storage, LocalArtifactStorageProvider)


@pytest.mark.parametrize(
    ("key", "value", "expected_message"),
    [
        ("BID_AGENT_CLAMAV_HOST", "   ", "BID_AGENT_CLAMAV_HOST is required"),
        ("BID_AGENT_CLAMAV_PORT", "not-a-port", "BID_AGENT_CLAMAV_PORT must be an integer"),
        ("BID_AGENT_CLAMAV_PORT", "0", "BID_AGENT_CLAMAV_PORT must be between 1 and 65535"),
        (
            "BID_AGENT_CLAMAV_TIMEOUT_SECONDS",
            "not-a-number",
            "BID_AGENT_CLAMAV_TIMEOUT_SECONDS must be a number",
        ),
        (
            "BID_AGENT_CLAMAV_TIMEOUT_SECONDS",
            "0",
            "BID_AGENT_CLAMAV_TIMEOUT_SECONDS must be at least",
        ),
        (
            "BID_AGENT_CLAMAV_MAX_SCAN_BYTES",
            "not-a-size",
            "BID_AGENT_CLAMAV_MAX_SCAN_BYTES must be an integer",
        ),
        (
            "BID_AGENT_CLAMAV_MAX_SCAN_BYTES",
            "0",
            "BID_AGENT_CLAMAV_MAX_SCAN_BYTES must be between",
        ),
    ],
)
def test_clamav_artifact_scanner_rejects_invalid_startup_parameters(
    tmp_path: Path,
    key: str,
    value: str,
    expected_message: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        key: value,
    }

    with pytest.raises(RuntimeError, match=expected_message):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_invalid_artifact_scanner_kind_fails_at_startup(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_SCANNER": "filesystem",
    }

    with pytest.raises(
        RuntimeError,
        match="BID_AGENT_ARTIFACT_SCANNER must be none, noop, clamav, or clamd",
    ):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize(
    ("missing_key", "expected_message"),
    [
        ("BID_AGENT_S3_BUCKET", "BID_AGENT_S3_BUCKET is required"),
        ("BID_AGENT_S3_REGION", "BID_AGENT_S3_REGION is required"),
    ],
)
def test_s3_artifact_storage_requires_startup_configuration(
    tmp_path: Path,
    missing_key: str,
    expected_message: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_STORAGE": "s3",
        "BID_AGENT_S3_ENDPOINT_URL": "https://127.0.0.1:9000",
        "BID_AGENT_S3_BUCKET": "artifacts",
        "BID_AGENT_S3_REGION": "cn-north-1",
        "BID_AGENT_S3_ACCESS_KEY_ID": "test-access-key",
        "BID_AGENT_S3_SECRET_ACCESS_KEY": "test-secret-key",
    }
    env.pop(missing_key)

    with pytest.raises(RuntimeError, match=expected_message):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize(
    ("key", "value", "expected_message"),
    [
        ("BID_AGENT_S3_PRESIGN_SECONDS", "0", "BID_AGENT_S3_PRESIGN_SECONDS must be between"),
        (
            "BID_AGENT_S3_CONNECT_TIMEOUT_SECONDS",
            "not-a-number",
            "BID_AGENT_S3_CONNECT_TIMEOUT_SECONDS must be a number",
        ),
        (
            "BID_AGENT_S3_READ_TIMEOUT_SECONDS",
            "0",
            "BID_AGENT_S3_READ_TIMEOUT_SECONDS must be at least",
        ),
        ("BID_AGENT_S3_MAX_ATTEMPTS", "11", "BID_AGENT_S3_MAX_ATTEMPTS must be between"),
    ],
)
def test_s3_artifact_storage_rejects_invalid_startup_parameters(
    tmp_path: Path,
    key: str,
    value: str,
    expected_message: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_STORAGE": "s3",
        "BID_AGENT_S3_ENDPOINT_URL": "https://127.0.0.1:9000",
        "BID_AGENT_S3_BUCKET": "artifacts",
        "BID_AGENT_S3_REGION": "cn-north-1",
        "BID_AGENT_S3_ACCESS_KEY_ID": "test-access-key",
        "BID_AGENT_S3_SECRET_ACCESS_KEY": "test-secret-key",
        key: value,
    }

    with pytest.raises(RuntimeError, match=expected_message):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize(
    ("missing_key", "expected_message"),
    [
        (
            "BID_AGENT_S3_ENDPOINT_URL",
            "BID_AGENT_S3_ENDPOINT_URL is required",
        ),
        (
            "BID_AGENT_S3_ACCESS_KEY_ID",
            "BID_AGENT_S3_ACCESS_KEY_ID is required when BID_AGENT_ARTIFACT_STORAGE=s3",
        ),
        (
            "BID_AGENT_S3_SECRET_ACCESS_KEY",
            "BID_AGENT_S3_SECRET_ACCESS_KEY is required when BID_AGENT_ARTIFACT_STORAGE=s3",
        ),
    ],
)
def test_s3_artifact_storage_requires_endpoint_and_authentication_source(
    tmp_path: Path,
    missing_key: str,
    expected_message: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_STORAGE": "s3",
        "BID_AGENT_S3_ENDPOINT_URL": "https://127.0.0.1:9000",
        "BID_AGENT_S3_BUCKET": "artifacts",
        "BID_AGENT_S3_REGION": "cn-north-1",
        "BID_AGENT_S3_ACCESS_KEY_ID": "test-access-key",
        "BID_AGENT_S3_SECRET_ACCESS_KEY": "test-secret-key",
    }
    env.pop(missing_key)

    with pytest.raises(RuntimeError, match=expected_message):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_s3_artifact_storage_accepts_cloud_identity_without_static_credentials(
    tmp_path: Path,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_STORAGE": "s3",
        "BID_AGENT_S3_ENDPOINT_URL": "https://127.0.0.1:9000",
        "BID_AGENT_S3_BUCKET": "artifacts",
        "BID_AGENT_S3_REGION": "cn-north-1",
        "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/bid-agent",
        "AWS_WEB_IDENTITY_TOKEN_FILE": "/var/run/secrets/eks.amazonaws.com/serviceaccount/token",
        "BID_AGENT_ARTIFACT_SCANNER": "clamav",
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert isinstance(bundle.artifact_storage, S3ArtifactStorageProvider)
    assert bundle.artifact_storage.access_key_id is None
    assert bundle.artifact_storage.secret_access_key is None


def test_invalid_artifact_storage_kind_fails_at_startup(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_STORAGE": "filesystem",
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_ARTIFACT_STORAGE must be local or s3"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_private_deployment_requires_real_artifact_scanner(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
        "BID_AGENT_OCR_PROVIDER_KIND": "http",
        "BID_AGENT_OCR_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_OCR_PROVIDER_NAME": "internal-ocr",
        "BID_AGENT_OCR_PROVIDER_VERSION": "2026.08",
        "BID_AGENT_OCR_MODEL_NAME": "ocr-model",
        "BID_AGENT_OCR_TIMEOUT_SECONDS": "5",
        "BID_AGENT_PRIVATE_ALLOWED_CIDRS": "127.0.0.1/32",
        "BID_AGENT_ARTIFACT_SCANNER": "noop",
    }

    with pytest.raises(RuntimeError, match="ARTIFACT_SCANNER=clamav"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_production_local_storage_requires_real_artifact_scanner(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "production",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_SCANNER": "noop",
    }

    with pytest.raises(RuntimeError, match="ARTIFACT_SCANNER=clamav"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_public_demo_s3_storage_requires_real_artifact_scanner(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_STORAGE": "s3",
        "BID_AGENT_S3_ENDPOINT_URL": "https://127.0.0.1:9000",
        "BID_AGENT_S3_BUCKET": "artifacts",
        "BID_AGENT_S3_REGION": "cn-north-1",
        "BID_AGENT_S3_ACCESS_KEY_ID": "test-access-key",
        "BID_AGENT_S3_SECRET_ACCESS_KEY": "test-secret-key",
        "BID_AGENT_ARTIFACT_SCANNER": "noop",
    }

    with pytest.raises(RuntimeError, match="ARTIFACT_SCANNER=clamav"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_api_main_local_dev_app_ignores_deployment_factory_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BID_AGENT_DEPLOYMENT_MODE", "PRIVATE")
    monkeypatch.setenv("BID_AGENT_OCR_PROVIDER_KIND", "fake")
    monkeypatch.setenv("BID_AGENT_SCORING_PROVIDER_KIND", "fake")
    monkeypatch.setenv("BID_AGENT_REQUIREMENT_PROVIDER_KIND", "none")
    monkeypatch.setenv("BID_AGENT_TECHNICAL_PROVIDER_KIND", "none")

    import importlib

    import api.main as api_main

    reloaded = importlib.reload(api_main)
    bundle = cast(Any, reloaded.app.state.bundle)
    assert isinstance(bundle.ocr_provider, FakeOCRProvider)
    assert isinstance(
        bundle.scoring_service.provider_registry.public_llm,
        DeterministicScoringLLMProvider,
    )
    assert bundle.retrieval_mode == "keyword"
    assert bundle.vector_retrieval_service is None
    assert bundle.hybrid_retrieval_service is None
