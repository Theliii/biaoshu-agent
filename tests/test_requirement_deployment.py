"""Requirement provider assembly tests for deployment startup and HTTP boundaries."""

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
from api.main import build_requirement_extraction_service, create_app
from application import (
    DataRetention,
    DeploymentScope,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RequirementExtractionService,
    RuntimeSecurityConfig,
)
from domain import DeploymentMode, ProviderKind
from providers import (
    DETERMINISTIC_REQUIREMENT_PROVIDER_NAME,
    DeterministicRequirementLLMProvider,
    FakeOCRProvider,
    HttpRequirementLLMProvider,
)

REQUIREMENT_PARAGRAPH = "投标人必须提供不少于三年的类似项目业绩证明。"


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
                endpoint="local://deterministic-requirement-llm",
                deployment_scope=DeploymentScope.PRIVATE,
                data_retention=DataRetention.NONE,
                telemetry_enabled=False,
            ),
        ),
        private_allowlist=NetworkAllowlist(),
        environment={},
    )


def _requirement_service(
    data_dir: Path,
    provider: DeterministicRequirementLLMProvider,
) -> RequirementExtractionService:
    service = build_requirement_extraction_service(
        data_dir=data_dir,
        runtime_security_config=_runtime_security_config(provider.provider_name),
        requirement_llm_provider=provider,
        model_name=provider.provider_name,
    )
    assert service is not None
    return service


def _app(data_dir: Path, provider: DeterministicRequirementLLMProvider | None) -> FastAPI:
    return create_app(
        data_dir=data_dir,
        ocr_provider=FakeOCRProvider(responses=[]),
        requirement_service=None if provider is None else _requirement_service(data_dir, provider),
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
                _simple_docx(REQUIREMENT_PARAGRAPH),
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
def test_deployment_app_injects_deterministic_requirement_service(
    tmp_path: Path,
    provider_kind: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_REQUIREMENT_PROVIDER_KIND": provider_kind,
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert isinstance(bundle.requirement_service, RequirementExtractionService)
    assert isinstance(
        bundle.requirement_service.provider_registry.public_llm,
        DeterministicRequirementLLMProvider,
    )
    config = cast(Any, app.state.runtime_security_config)
    llm_providers = [provider for provider in config.providers if provider.kind is ProviderKind.LLM]
    assert [provider.name for provider in llm_providers] == [
        DETERMINISTIC_REQUIREMENT_PROVIDER_NAME
    ]
    assert llm_providers[0].deployment_scope is DeploymentScope.PRIVATE
    assert cast(Any, app.state.startup_security_validation).allowed


def test_deployment_app_without_requirement_configuration_keeps_service_unset(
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
    assert bundle.requirement_service is None
    config = cast(Any, app.state.runtime_security_config)
    assert all(provider.kind is not ProviderKind.LLM for provider in config.providers)


@pytest.mark.parametrize("provider_kind", [None, "none", "disabled", "fake", "local", "heuristic"])
def test_private_deployment_refuses_unconfigured_or_local_requirement_provider(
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
        env["BID_AGENT_REQUIREMENT_PROVIDER_KIND"] = provider_kind

    if provider_kind is None:
        app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)
        assert cast(Any, app.state.bundle).requirement_service is None
    else:
        with pytest.raises(RuntimeError, match="BID_AGENT_REQUIREMENT_PROVIDER_KIND"):
            create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize("provider_kind", ["none", "disabled", "fake", "local", "heuristic"])
def test_production_deployment_refuses_stand_in_requirement_provider(
    tmp_path: Path,
    provider_kind: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "production",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        "BID_AGENT_REQUIREMENT_PROVIDER_KIND": provider_kind,
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_REQUIREMENT_PROVIDER_KIND"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize("provider_kind", ["http", "vendor"])
def test_remote_requirement_provider_requires_endpoint_before_unsupported_adapter(
    tmp_path: Path,
    provider_kind: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_REQUIREMENT_PROVIDER_KIND": provider_kind,
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_REQUIREMENT_ENDPOINT is required"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_remote_requirement_provider_requires_secret_config(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_REQUIREMENT_PROVIDER_KIND": "http",
        "BID_AGENT_REQUIREMENT_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_REQUIREMENT_MODEL_NAME": "requirement-model",
        "BID_AGENT_REQUIREMENT_TENANT_ID": "tenant-a",
        "BID_AGENT_REQUIREMENT_TIMEOUT_SECONDS": "5",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_REQUIREMENT_AUTH_TOKEN is required"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_fully_configured_remote_requirement_provider_starts_service(
    tmp_path: Path,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_REQUIREMENT_PROVIDER_KIND": "http",
        "BID_AGENT_REQUIREMENT_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_REQUIREMENT_MODEL_NAME": "requirement-model",
        "BID_AGENT_REQUIREMENT_TENANT_ID": "tenant-a",
        "BID_AGENT_REQUIREMENT_AUTH_TOKEN": "requirement-auth-token",
        "BID_AGENT_REQUIREMENT_VENDOR_KEY": "requirement-vendor-key",
        "BID_AGENT_REQUIREMENT_TIMEOUT_SECONDS": "5",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert isinstance(bundle.requirement_service, RequirementExtractionService)
    provider = bundle.requirement_service.provider_registry.public_llm
    assert isinstance(provider, HttpRequirementLLMProvider)
    assert provider.endpoint == "https://127.0.0.1:8443"
    assert bundle.requirement_service.model_name == "requirement-model"
    config = cast(Any, app.state.runtime_security_config)
    llm_providers = [provider for provider in config.providers if provider.kind is ProviderKind.LLM]
    assert [provider.name for provider in llm_providers] == ["requirement-model"]
    assert llm_providers[0].deployment_scope is DeploymentScope.PUBLIC


def test_private_remote_requirement_provider_registers_private_llm(tmp_path: Path) -> None:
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
        "BID_AGENT_REQUIREMENT_PROVIDER_KIND": "http",
        "BID_AGENT_REQUIREMENT_ENDPOINT": "https://127.0.0.1:9443",
        "BID_AGENT_REQUIREMENT_MODEL_NAME": "requirement-model",
        "BID_AGENT_REQUIREMENT_TENANT_ID": "tenant-a",
        "BID_AGENT_REQUIREMENT_AUTH_TOKEN": "requirement-auth-token",
        "BID_AGENT_REQUIREMENT_VENDOR_KEY": "requirement-vendor-key",
        "BID_AGENT_REQUIREMENT_TIMEOUT_SECONDS": "5",
        "BID_AGENT_AUTH_MODE": "required",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    service = bundle.requirement_service
    assert isinstance(service, RequirementExtractionService)
    assert isinstance(service.provider_registry.private_llm, HttpRequirementLLMProvider)
    assert service.provider_registry.private_llm is service.provider_registry.public_llm
    config = cast(Any, app.state.runtime_security_config)
    llm_providers = [provider for provider in config.providers if provider.kind is ProviderKind.LLM]
    assert any(
        provider.name == "requirement-model"
        and provider.deployment_scope is DeploymentScope.PRIVATE
        for provider in llm_providers
    )


def test_deployment_app_fails_loudly_on_invalid_requirement_kind(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_REQUIREMENT_PROVIDER_KIND": "openai",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_REQUIREMENT_PROVIDER_KIND must be"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_requirement_request_body_cannot_override_provider_configuration(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir, DeterministicRequirementLLMProvider()))
    project_id = _create_project(client, name="Requirement body boundary")
    document_id = _seed_parsed_document(client, project_id=project_id, name="requirement-body")

    response = client.post(
        f"/v1/projects/{project_id}/requirement-runs",
        headers={"Idempotency-Key": "requirement-body-boundary"},
        json={
            "document_id": document_id,
            "model_name": "attacker-selected-model",
            "prompt_version": "attacker-prompt",
            "provider_kind": "http",
            "backend": "remote",
            "endpoint": "https://evil.example.com",
            "token": "do-not-accept",
            "tenant": "tenant-b",
            "vendor_key": "vendor-b",
            "prompt": "attacker prompt",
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


def test_requirement_run_uses_service_side_model_and_prompt_defaults(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir, DeterministicRequirementLLMProvider()))
    project_id = _create_project(client, name="Requirement service defaults")
    document_id = _seed_parsed_document(client, project_id=project_id, name="requirement-defaults")

    response = client.post(
        f"/v1/projects/{project_id}/requirement-runs",
        headers={"Idempotency-Key": "requirement-defaults"},
        json={
            "document_id": document_id,
            "max_retries": 0,
        },
    )

    assert response.status_code == 200, response.json()
    payload = response.json()
    assert payload["requirement_run"]["status"] == "completed"
    result = payload["result"]
    assert result["requirements"][0]["requirement_text"] == REQUIREMENT_PARAGRAPH.rstrip("。")
    assert result["run_metadata"]["model_name"] == DETERMINISTIC_REQUIREMENT_PROVIDER_NAME
