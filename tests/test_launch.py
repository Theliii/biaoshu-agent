from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from api.launch import create_deployment_app
from application import ClamAVArtifactSecurityScanner, NoopArtifactSecurityScanner
from application.security_validation import SecurityValidationError
from infrastructure import LocalArtifactStorageProvider, S3ArtifactStorageProvider
from providers import (
    DeterministicRequirementLLMProvider,
    DeterministicScoringLLMProvider,
    DeterministicTechnicalParameterLLMProvider,
    FakeOCRProvider,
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
        "BID_AGENT_TECHNICAL_PARAMETER_PROVIDER_KIND": "fake",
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
        ("BID_AGENT_TECHNICAL_PARAMETER_PROVIDER_KIND", "technical parameter"),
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
            "BID_AGENT_TECHNICAL_PARAMETER_PROVIDER_KIND": "none",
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
            "BID_AGENT_S3_BUCKET": "artifacts",
            "BID_AGENT_S3_REGION": "cn-north-1",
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
        "BID_AGENT_S3_BUCKET": "artifacts",
        "BID_AGENT_S3_REGION": "cn-north-1",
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
        "BID_AGENT_S3_BUCKET": "artifacts",
        "BID_AGENT_S3_REGION": "cn-north-1",
        key: value,
    }

    with pytest.raises(RuntimeError, match=expected_message):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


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
        "BID_AGENT_S3_BUCKET": "artifacts",
        "BID_AGENT_S3_REGION": "cn-north-1",
        "BID_AGENT_ARTIFACT_SCANNER": "noop",
    }

    with pytest.raises(RuntimeError, match="ARTIFACT_SCANNER=clamav"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_api_main_local_dev_app_ignores_deployment_factory_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BID_AGENT_DEPLOYMENT_MODE", "PRIVATE")
    monkeypatch.setenv("BID_AGENT_OCR_PROVIDER_KIND", "fake")
    monkeypatch.setenv("BID_AGENT_REQUIREMENT_PROVIDER_KIND", "none")
    monkeypatch.setenv("BID_AGENT_TECHNICAL_PARAMETER_PROVIDER_KIND", "none")

    import importlib

    import api.main as api_main

    reloaded = importlib.reload(api_main)
    bundle = cast(Any, reloaded.app.state.bundle)
    assert isinstance(bundle.ocr_provider, FakeOCRProvider)
