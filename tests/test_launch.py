from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from api.launch import create_deployment_app
from application.security_validation import SecurityValidationError
from providers import FakeOCRProvider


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


def test_production_local_storage_requires_real_artifact_scanner(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "production",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
    }

    with pytest.raises(RuntimeError, match="ARTIFACT_SCANNER=clamav"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_s3_storage_requires_real_artifact_scanner(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_STORAGE": "s3",
        "BID_AGENT_S3_BUCKET": "artifacts",
        "BID_AGENT_S3_REGION": "cn-north-1",
    }

    with pytest.raises(RuntimeError, match="ARTIFACT_SCANNER=clamav"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)
