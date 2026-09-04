"""Technical parameter provider assembly tests for deployment and HTTP boundaries."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any, cast
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.launch import create_deployment_app
from api.main import build_technical_parameter_extraction_service, create_app
from application import (
    DataRetention,
    DeploymentScope,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
    TechnicalParameterExtractionService,
)
from domain import DeploymentMode, ProviderKind
from providers import (
    DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT,
    DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_NAME,
    DeterministicTechnicalParameterLLMProvider,
    FakeOCRProvider,
    HttpTechnicalParameterLLMProvider,
)

TECHNICAL_PARAGRAPH = "服务器CPU核心数不低于8核；内存容量不小于32GB。"


def _simple_docx(paragraph: str) -> bytes:
    document_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>{escape(paragraph)}</w:t></w:r></w:p>
  </w:body>
</w:document>
""".encode()
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types></Types>")
        archive.writestr("word/document.xml", document_xml)
    return buffer.getvalue()


def _runtime_security_config(provider_name: str) -> RuntimeSecurityConfig:
    return RuntimeSecurityConfig(
        mode=DeploymentMode.PUBLIC_DEMO,
        providers=(
            ProviderEndpointConfig(
                kind=ProviderKind.LLM,
                name=provider_name,
                endpoint=DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT,
                deployment_scope=DeploymentScope.PRIVATE,
                data_retention=DataRetention.NONE,
                telemetry_enabled=False,
            ),
        ),
        private_allowlist=NetworkAllowlist(),
        environment={},
    )


def _technical_parameter_service(
    data_dir: Path,
    provider: DeterministicTechnicalParameterLLMProvider,
) -> TechnicalParameterExtractionService:
    service = build_technical_parameter_extraction_service(
        data_dir=data_dir,
        runtime_security_config=_runtime_security_config(provider.provider_name),
        technical_parameter_llm_provider=provider,
        model_name=provider.provider_name,
    )
    assert service is not None
    return service


def _app(data_dir: Path, provider: DeterministicTechnicalParameterLLMProvider | None) -> FastAPI:
    return create_app(
        data_dir=data_dir,
        ocr_provider=FakeOCRProvider(responses=[]),
        technical_parameter_service=(
            None if provider is None else _technical_parameter_service(data_dir, provider)
        ),
    )


def _create_project(client: TestClient, *, name: str) -> str:
    response = client.post(
        "/v1/projects",
        json={"name": name, "data_level": "PUBLIC", "deployment_mode": "PUBLIC_DEMO"},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["project_id"])


def _seed_parsed_document(client: TestClient, *, project_id: str, name: str) -> str:
    upload = client.post(
        f"/v1/projects/{project_id}/documents",
        files={
            "file": (
                f"{name}.docx",
                _simple_docx(TECHNICAL_PARAGRAPH),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert upload.status_code == 200, upload.json()
    document_id = cast(str, upload.json()["document"]["document_id"])
    parsed = client.post(f"/v1/documents/{document_id}/parse")
    assert parsed.status_code == 200, parsed.json()
    return document_id


@pytest.mark.parametrize("provider_kind", ["fake", "local", "heuristic", "local-heuristic"])
def test_deployment_app_injects_deterministic_technical_parameter_service(
    tmp_path: Path,
    provider_kind: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_TECHNICAL_PROVIDER_KIND": provider_kind,
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert isinstance(bundle.technical_parameter_service, TechnicalParameterExtractionService)
    assert isinstance(
        bundle.technical_parameter_service.provider_registry.public_llm,
        DeterministicTechnicalParameterLLMProvider,
    )
    config = cast(Any, app.state.runtime_security_config)
    llm_providers = [provider for provider in config.providers if provider.kind is ProviderKind.LLM]
    assert [provider.name for provider in llm_providers] == [
        DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_NAME
    ]
    assert llm_providers[0].deployment_scope is DeploymentScope.PRIVATE
    assert cast(Any, app.state.startup_security_validation).allowed


def test_deployment_app_without_technical_parameter_configuration_keeps_service_unset(
    tmp_path: Path,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert bundle.technical_parameter_service is None
    config = cast(Any, app.state.runtime_security_config)
    assert all(provider.kind is not ProviderKind.LLM for provider in config.providers)


@pytest.mark.parametrize("provider_kind", [None, "none", "disabled", "fake", "local", "heuristic"])
def test_private_deployment_refuses_unconfigured_or_local_technical_parameter_provider(
    tmp_path: Path,
    provider_kind: str | None,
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
        "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }
    if provider_kind is not None:
        env["BID_AGENT_TECHNICAL_PROVIDER_KIND"] = provider_kind

    if provider_kind is None:
        app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)
        assert cast(Any, app.state.bundle).technical_parameter_service is None
    else:
        with pytest.raises(RuntimeError, match="BID_AGENT_TECHNICAL_PROVIDER_KIND"):
            create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize("provider_kind", ["none", "disabled", "fake", "local", "heuristic"])
def test_production_deployment_refuses_stand_in_technical_parameter_provider(
    tmp_path: Path,
    provider_kind: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "production",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        "BID_AGENT_TECHNICAL_PROVIDER_KIND": provider_kind,
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_TECHNICAL_PROVIDER_KIND"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize("provider_kind", ["http", "vendor"])
def test_remote_technical_parameter_provider_requires_endpoint(
    tmp_path: Path,
    provider_kind: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_TECHNICAL_PROVIDER_KIND": provider_kind,
        "BID_AGENT_TECHNICAL_MODEL_NAME": "technical-model",
        "BID_AGENT_TECHNICAL_TENANT_ID": "tenant-a",
        "BID_AGENT_TECHNICAL_AUTH_TOKEN": "technical-auth-token",
        "BID_AGENT_TECHNICAL_VENDOR_KEY": "technical-vendor-key",
        "BID_AGENT_TECHNICAL_TIMEOUT_SECONDS": "5",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_TECHNICAL_ENDPOINT is required"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_remote_technical_parameter_provider_requires_secret_config(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_TECHNICAL_PROVIDER_KIND": "http",
        "BID_AGENT_TECHNICAL_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_TECHNICAL_MODEL_NAME": "technical-model",
        "BID_AGENT_TECHNICAL_TENANT_ID": "tenant-a",
        "BID_AGENT_TECHNICAL_TIMEOUT_SECONDS": "5",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_TECHNICAL_AUTH_TOKEN is required"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_fully_configured_remote_technical_parameter_provider_starts(
    tmp_path: Path,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
        "BID_AGENT_ENVIRONMENT": "production",
        "BID_AGENT_OCR_PROVIDER_KIND": "http",
        "BID_AGENT_OCR_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_OCR_PROVIDER_NAME": "internal-ocr",
        "BID_AGENT_OCR_PROVIDER_VERSION": "2026.08",
        "BID_AGENT_OCR_MODEL_NAME": "ocr-model",
        "BID_AGENT_OCR_TIMEOUT_SECONDS": "5",
        "BID_AGENT_PRIVATE_ALLOWED_CIDRS": "127.0.0.1/32",
        "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        "BID_AGENT_TECHNICAL_PROVIDER_KIND": "http",
        "BID_AGENT_TECHNICAL_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_TECHNICAL_MODEL_NAME": "technical-model",
        "BID_AGENT_TECHNICAL_TENANT_ID": "tenant-a",
        "BID_AGENT_TECHNICAL_AUTH_TOKEN": "technical-auth-token",
        "BID_AGENT_TECHNICAL_VENDOR_KEY": "technical-vendor-key",
        "BID_AGENT_TECHNICAL_TIMEOUT_SECONDS": "5",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert isinstance(
        bundle.technical_parameter_service.provider_registry.public_llm,
        HttpTechnicalParameterLLMProvider,
    )
    assert cast(Any, app.state.startup_security_validation).allowed


def test_remote_technical_parameter_provider_accepts_legacy_environment_aliases(
    tmp_path: Path,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
        "BID_AGENT_ENVIRONMENT": "production",
        "BID_AGENT_OCR_PROVIDER_KIND": "http",
        "BID_AGENT_OCR_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_OCR_PROVIDER_NAME": "internal-ocr",
        "BID_AGENT_OCR_PROVIDER_VERSION": "2026.08",
        "BID_AGENT_OCR_MODEL_NAME": "ocr-model",
        "BID_AGENT_OCR_TIMEOUT_SECONDS": "5",
        "BID_AGENT_PRIVATE_ALLOWED_CIDRS": "127.0.0.1/32",
        "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        "BID_AGENT_TECHNICAL_PARAMETER_PROVIDER_KIND": "http",
        "BID_AGENT_TECHNICAL_PARAMETER_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_TECHNICAL_PARAMETER_MODEL_NAME": "technical-model",
        "BID_AGENT_TECHNICAL_PARAMETER_TENANT_ID": "tenant-a",
        "BID_AGENT_TECHNICAL_PARAMETER_AUTH_TOKEN": "technical-auth-token",
        "BID_AGENT_TECHNICAL_PARAMETER_VENDOR_KEY": "technical-vendor-key",
        "BID_AGENT_TECHNICAL_PARAMETER_TIMEOUT_SECONDS": "5",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    provider = bundle.technical_parameter_service.provider_registry.private_llm
    assert isinstance(provider, HttpTechnicalParameterLLMProvider)
    assert provider.provider_name == "technical-model"
    assert cast(Any, app.state.startup_security_validation).allowed


def test_deployment_app_fails_loudly_on_invalid_technical_parameter_kind(
    tmp_path: Path,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_TECHNICAL_PROVIDER_KIND": "openai",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(
        RuntimeError,
        match="BID_AGENT_TECHNICAL_PROVIDER_KIND must be",
    ):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_technical_parameter_request_body_cannot_override_provider_configuration(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir, DeterministicTechnicalParameterLLMProvider()))
    project_id = _create_project(client, name="Technical parameter body boundary")
    document_id = _seed_parsed_document(client, project_id=project_id, name="technical-body")

    response = client.post(
        f"/v1/projects/{project_id}/technical-parameter-runs",
        headers={"Idempotency-Key": "technical-body-boundary"},
        json={
            "document_id": document_id,
            "model_name": "attacker-selected-model",
            "prompt_version": "attacker-prompt",
            "prompt": "attacker-prompt-body",
            "provider_kind": "http",
            "backend": "remote",
            "endpoint": "https://evil.example.com",
            "token": "do-not-accept",
            "tenant": "tenant-b",
            "vendor_key": "vendor-b",
            "max_retries": 0,
        },
    )

    assert response.status_code == 422
    errors = response.json()["details"]["errors"]
    forbidden_fields = {
        tuple(error["loc"]) for error in errors if error["type"] == "extra_forbidden"
    }
    assert ("body", "provider_kind") in forbidden_fields
    assert ("body", "backend") in forbidden_fields
    assert ("body", "endpoint") in forbidden_fields
    assert ("body", "token") in forbidden_fields
    assert ("body", "tenant") in forbidden_fields
    assert ("body", "vendor_key") in forbidden_fields
    assert ("body", "model_name") in forbidden_fields
    assert ("body", "prompt_version") in forbidden_fields
    assert ("body", "prompt") in forbidden_fields


def test_technical_parameter_run_uses_service_side_model_and_prompt_defaults(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir, DeterministicTechnicalParameterLLMProvider()))
    project_id = _create_project(client, name="Technical parameter service defaults")
    document_id = _seed_parsed_document(client, project_id=project_id, name="technical-defaults")

    response = client.post(
        f"/v1/projects/{project_id}/technical-parameter-runs",
        headers={"Idempotency-Key": "technical-defaults"},
        json={
            "document_id": document_id,
            "max_retries": 0,
        },
    )

    assert response.status_code == 200, response.json()
    payload = response.json()
    assert payload["technical_parameter_run"]["status"] == "completed"
    result = payload["result"]
    assert result["parameters"][0]["source_refs"][0]["quote"] == TECHNICAL_PARAGRAPH
    assert result["run_metadata"]["model_name"] == DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_NAME


def test_api_main_local_dev_app_keeps_local_technical_parameter_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BID_AGENT_DEPLOYMENT_MODE", "PRIVATE")
    monkeypatch.setenv("BID_AGENT_OCR_PROVIDER_KIND", "fake")
    monkeypatch.setenv("BID_AGENT_TECHNICAL_PROVIDER_KIND", "local")
    monkeypatch.setenv("BID_AGENT_REQUIREMENT_PROVIDER_KIND", "none")

    import importlib

    import api.main as api_main

    reloaded = importlib.reload(api_main)
    bundle = cast(Any, reloaded.app.state.bundle)
    assert isinstance(bundle.ocr_provider, FakeOCRProvider)
    assert isinstance(bundle.technical_parameter_service, TechnicalParameterExtractionService)
    assert isinstance(
        bundle.technical_parameter_service.provider_registry.public_llm,
        DeterministicTechnicalParameterLLMProvider,
    )
