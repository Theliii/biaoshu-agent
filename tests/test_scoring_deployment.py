"""Scoring assembly tests: startup injection and HTTP behaviour with a real provider."""

from __future__ import annotations

import json
import urllib.request
from io import BytesIO
from pathlib import Path
from typing import Any, cast
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.launch import create_deployment_app
from api.main import create_app
from application import (
    DataRetention,
    DeploymentScope,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
    ScoringExtractionService,
)
from domain import DeploymentMode, ProviderKind
from domain.document import RequirementRunRecord, RequirementRunStatus
from infrastructure import DocumentRepository
from providers import (
    DETERMINISTIC_SCORING_PROVIDER_NAME,
    DeterministicScoringLLMProvider,
    FakeOCRProvider,
    HttpScoringLLMProvider,
    LLMProvider,
    ProviderRegistry,
    ProviderTimeoutError,
)
from providers.fake import FakeLLMProvider
from providers.interfaces import ProviderError

SCORED_PARAGRAPH = "评分项：开放接口能力 20 分，需提供接口清单。"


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
                endpoint="local://deterministic-scoring-llm",
                deployment_scope=DeploymentScope.PRIVATE,
                data_retention=DataRetention.NONE,
                telemetry_enabled=False,
            ),
        ),
        private_allowlist=NetworkAllowlist(),
        environment={},
    )


def _scoring_service(data_dir: Path, provider: LLMProvider) -> ScoringExtractionService:
    return ScoringExtractionService(
        document_repository=DocumentRepository(data_dir / "app.sqlite3"),
        provider_registry=ProviderRegistry(public_llm=provider),
        runtime_security_config=_runtime_security_config(provider.provider_name),
    )


def _app(data_dir: Path, provider: LLMProvider | None) -> FastAPI:
    return create_app(
        data_dir=data_dir,
        ocr_provider=FakeOCRProvider(responses=[]),
        scoring_service=None if provider is None else _scoring_service(data_dir, provider),
    )


def _create_project(client: TestClient, *, name: str) -> str:
    response = client.post(
        "/v1/projects",
        json={"name": name, "data_level": "PUBLIC", "deployment_mode": "PUBLIC_DEMO"},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["project_id"])


def _seed_scored_document(client: TestClient, data_dir: Path, *, run_id: str) -> tuple[str, str]:
    project_id = _create_project(client, name=f"Scoring {run_id}")

    upload = client.post(
        f"/v1/projects/{project_id}/documents",
        files={
            "file": (
                f"{run_id}.docx",
                _simple_docx(SCORED_PARAGRAPH),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert upload.status_code == 200, upload.json()
    document_id = cast(str, upload.json()["document"]["document_id"])

    parsed = client.post(f"/v1/documents/{document_id}/parse")
    assert parsed.status_code == 200, parsed.json()
    block_id = cast(str, parsed.json()["parsed_document"]["blocks"][0]["block_id"])

    DocumentRepository(data_dir / "app.sqlite3").insert_requirement_run_if_absent(
        RequirementRunRecord(
            run_id=run_id,
            project_id=project_id,
            document_id=document_id,
            operation_name="extract_requirements",
            idempotency_key=f"{run_id}:key",
            request_fingerprint=f"{run_id}:fingerprint",
            status=RequirementRunStatus.COMPLETED,
            result_json={
                "requirements": [
                    {
                        "requirement_id": f"{run_id}:req",
                        "requirement_text": SCORED_PARAGRAPH,
                        "requirement_type": "technical",
                        "source_refs": [
                            {
                                "document_id": document_id,
                                "page_number": 1,
                                "block_id": block_id,
                                "quote": SCORED_PARAGRAPH,
                            }
                        ],
                        "confidence": 0.9,
                        "needs_review": False,
                    }
                ]
            },
        )
    )
    return project_id, document_id


def _create_scoring_run(
    client: TestClient,
    *,
    project_id: str,
    requirement_run_id: str,
    idempotency_key: str,
) -> Any:
    return client.post(
        f"/v1/projects/{project_id}/scoring-runs",
        headers={"Idempotency-Key": idempotency_key},
        json={
            "requirement_run_id": requirement_run_id,
            "max_retries": 0,
        },
    )


@pytest.mark.parametrize("provider_kind", ["fake", "local", "heuristic", "local-heuristic"])
def test_deployment_app_injects_deterministic_scoring_service(
    tmp_path: Path,
    provider_kind: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_SCORING_PROVIDER_KIND": provider_kind,
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert isinstance(bundle.scoring_service, ScoringExtractionService)
    assert isinstance(
        bundle.scoring_service.provider_registry.public_llm,
        DeterministicScoringLLMProvider,
    )
    config = cast(Any, app.state.runtime_security_config)
    llm_providers = [provider for provider in config.providers if provider.kind is ProviderKind.LLM]
    assert [provider.name for provider in llm_providers] == [DETERMINISTIC_SCORING_PROVIDER_NAME]
    assert llm_providers[0].deployment_scope is DeploymentScope.PRIVATE
    assert cast(Any, app.state.startup_security_validation).allowed


def test_deployment_app_without_scoring_configuration_keeps_service_unset(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "development",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert bundle.scoring_service is None
    config = cast(Any, app.state.runtime_security_config)
    assert all(provider.kind is not ProviderKind.LLM for provider in config.providers)


def test_private_deployment_refuses_to_start_with_fake_scoring_provider(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_SCORING_PROVIDER_KIND": "fake",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(RuntimeError, match="not allowed in PRIVATE mode"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize("provider_kind", [None, "none", "disabled", "local", "heuristic"])
def test_private_deployment_refuses_unconfigured_or_local_scoring_provider(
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
        env["BID_AGENT_SCORING_PROVIDER_KIND"] = provider_kind

    if provider_kind is None:
        app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)
        assert cast(Any, app.state.bundle).scoring_service is None
    else:
        with pytest.raises(RuntimeError, match="BID_AGENT_SCORING_PROVIDER_KIND"):
            create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize("provider_kind", ["none", "disabled", "fake", "local", "heuristic"])
def test_private_or_production_deployment_refuses_stand_in_scoring_provider(
    tmp_path: Path,
    provider_kind: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_ENVIRONMENT": "production",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }
    env["BID_AGENT_SCORING_PROVIDER_KIND"] = provider_kind

    with pytest.raises(RuntimeError, match="BID_AGENT_SCORING_PROVIDER_KIND"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


@pytest.mark.parametrize("provider_kind", ["http", "vendor"])
def test_remote_scoring_provider_requires_endpoint_before_adapter_startup(
    tmp_path: Path,
    provider_kind: str,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_SCORING_PROVIDER_KIND": provider_kind,
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_SCORING_ENDPOINT is required"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_remote_scoring_provider_requires_secret_config(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_SCORING_PROVIDER_KIND": "http",
        "BID_AGENT_SCORING_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_SCORING_MODEL_NAME": "scoring-model",
        "BID_AGENT_SCORING_TENANT_ID": "tenant-a",
        "BID_AGENT_SCORING_TIMEOUT_SECONDS": "5",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_SCORING_AUTH_TOKEN is required"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_fully_configured_remote_scoring_provider_starts_with_http_adapter(
    tmp_path: Path,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_SCORING_PROVIDER_KIND": "http",
        "BID_AGENT_SCORING_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_SCORING_MODEL_NAME": "scoring-model",
        "BID_AGENT_SCORING_TENANT_ID": "tenant-a",
        "BID_AGENT_SCORING_AUTH_TOKEN": "scoring-auth-token",
        "BID_AGENT_SCORING_VENDOR_KEY": "scoring-vendor-key",
        "BID_AGENT_SCORING_TIMEOUT_SECONDS": "5",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    assert isinstance(bundle.scoring_service, ScoringExtractionService)
    provider = bundle.scoring_service.provider_registry.public_llm
    assert isinstance(provider, HttpScoringLLMProvider)
    assert provider.provider_name == "scoring-model"
    assert provider.config.endpoint == "https://127.0.0.1:8443"
    config = cast(Any, app.state.runtime_security_config)
    llm_providers = [item for item in config.providers if item.kind is ProviderKind.LLM]
    assert llm_providers[0].name == "scoring-model"
    assert llm_providers[0].endpoint == "https://127.0.0.1:8443"
    assert llm_providers[0].deployment_scope is DeploymentScope.PUBLIC
    assert cast(Any, app.state.startup_security_validation).allowed


def test_private_remote_scoring_provider_starts_when_internal_endpoint_is_allowed(
    tmp_path: Path,
) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PRIVATE",
        "BID_AGENT_AUTH_MODE": "required",
        "BID_AGENT_OCR_PROVIDER_KIND": "http",
        "BID_AGENT_OCR_ENDPOINT": "https://127.0.0.1:8443",
        "BID_AGENT_OCR_PROVIDER_NAME": "internal-ocr",
        "BID_AGENT_OCR_PROVIDER_VERSION": "2026.08",
        "BID_AGENT_OCR_MODEL_NAME": "ocr-model",
        "BID_AGENT_OCR_TIMEOUT_SECONDS": "5",
        "BID_AGENT_SCORING_PROVIDER_KIND": "vendor",
        "BID_AGENT_SCORING_ENDPOINT": "https://127.0.0.1:9443",
        "BID_AGENT_SCORING_MODEL_NAME": "internal-scoring-model",
        "BID_AGENT_SCORING_TENANT_ID": "tenant-a",
        "BID_AGENT_SCORING_AUTH_TOKEN": "private-scoring-auth-token",
        "BID_AGENT_SCORING_VENDOR_KEY": "private-scoring-vendor-key",
        "BID_AGENT_SCORING_TIMEOUT_SECONDS": "5",
        "BID_AGENT_PRIVATE_ALLOWED_CIDRS": "127.0.0.1/32",
        "BID_AGENT_ARTIFACT_SCANNER": "clamav",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    app = create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)

    bundle = cast(Any, app.state.bundle)
    provider = bundle.scoring_service.provider_registry.private_llm
    assert isinstance(provider, HttpScoringLLMProvider)
    config = cast(Any, app.state.runtime_security_config)
    llm_providers = [item for item in config.providers if item.kind is ProviderKind.LLM]
    assert llm_providers[0].endpoint == "https://127.0.0.1:9443"
    assert llm_providers[0].deployment_scope is DeploymentScope.PRIVATE
    assert cast(Any, app.state.startup_security_validation).allowed


def test_deployment_remote_scoring_provider_completes_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _urlopen(request: urllib.request.Request, timeout: float) -> _RemoteScoringResponse:
        body = json.loads(cast(bytes, request.data).decode("utf-8"))
        captured["body"] = body
        document_id, page_number, block_id = _first_prompt_source(body["user_prompt"])
        return _RemoteScoringResponse(
            {
                "content": {
                    "items": [
                        {
                            "item_name": "开放接口能力",
                            "category": "技术",
                            "max_score": 20,
                            "scoring_rule": "开放接口能力 20 分，需提供接口清单。",
                            "required_evidence": ["接口清单"],
                            "source_refs": [
                                {
                                    "document_id": document_id,
                                    "page_number": page_number,
                                    "block_id": block_id,
                                    "quote": SCORED_PARAGRAPH,
                                }
                            ],
                            "confidence": 0.91,
                            "needs_review": False,
                            "validation_errors": [],
                        }
                    ]
                },
                "model_name": "remote-scoring-model",
            }
        )

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    data_dir = tmp_path / "deployment-data"
    app = create_deployment_app(
        data_dir=data_dir,
        environment={
            "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
            "BID_AGENT_OCR_PROVIDER_KIND": "fake",
            "BID_AGENT_SCORING_PROVIDER_KIND": "http",
            "BID_AGENT_SCORING_ENDPOINT": "https://127.0.0.1:8443",
            "BID_AGENT_SCORING_MODEL_NAME": "scoring-model",
            "BID_AGENT_SCORING_TENANT_ID": "tenant-a",
            "BID_AGENT_SCORING_AUTH_TOKEN": "scoring-auth-token",
            "BID_AGENT_SCORING_VENDOR_KEY": "scoring-vendor-key",
            "BID_AGENT_SCORING_TIMEOUT_SECONDS": "5",
            "BID_AGENT_DATA_DIR": str(data_dir),
        },
    )
    client = TestClient(app)
    project_id, _ = _seed_scored_document(client, data_dir, run_id="reqrun-remote")

    response = _create_scoring_run(
        client,
        project_id=project_id,
        requirement_run_id="reqrun-remote",
        idempotency_key="score-remote",
    )

    assert response.status_code == 200, response.json()
    payload = response.json()
    assert payload["status"] == "completed"
    assert payload["result_json"]["summary"] == {"item_count": 1, "total_score": 20}
    assert payload["result_json"]["items"][0]["item_name"] == "开放接口能力"
    assert captured["body"]["operation"] == "extract_scoring"
    assert captured["body"]["model_name"] == "scoring-model"
    assert captured["body"]["tenant_id"] == "tenant-a"
    assert captured["body"]["prompt_version"] == "scoring-v1"


def test_deployment_app_fails_loudly_on_invalid_scoring_kind(tmp_path: Path) -> None:
    env = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_SCORING_PROVIDER_KIND": "openai",
        "BID_AGENT_DATA_DIR": str(tmp_path / "deployment-data"),
    }

    with pytest.raises(RuntimeError, match="BID_AGENT_SCORING_PROVIDER_KIND must be"):
        create_deployment_app(data_dir=tmp_path / "deployment-data", environment=env)


def test_scoring_request_body_cannot_override_provider_configuration(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir, DeterministicScoringLLMProvider()))
    project_id, _ = _seed_scored_document(client, data_dir, run_id="reqrun-body-boundary")

    response = client.post(
        f"/v1/projects/{project_id}/scoring-runs",
        headers={"Idempotency-Key": "score-body-boundary"},
        json={
            "requirement_run_id": "reqrun-body-boundary",
            "model_name": "attacker-selected-model",
            "prompt_version": "attacker-prompt",
            "provider_kind": "http",
            "backend": "remote",
            "endpoint": "https://evil.example.com",
            "prompt": "attacker prompt",
            "token": "do-not-accept",
            "tenant": "tenant-b",
            "vendor_key": "do-not-accept",
            "max_retries": 0,
        },
    )

    assert response.status_code == 422
    errors = response.json()["details"]["errors"]
    forbidden_fields = {
        tuple(error["loc"]) for error in errors if error["type"] == "extra_forbidden"
    }
    assert ("body", "provider_kind") in forbidden_fields
    assert ("body", "endpoint") in forbidden_fields
    assert ("body", "token") in forbidden_fields
    assert ("body", "tenant") in forbidden_fields
    assert ("body", "model_name") in forbidden_fields
    assert ("body", "prompt_version") in forbidden_fields
    assert ("body", "prompt") in forbidden_fields
    assert ("body", "backend") in forbidden_fields
    assert ("body", "vendor_key") in forbidden_fields


def test_scoring_run_completes_and_persists_with_deterministic_provider(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir, DeterministicScoringLLMProvider()))
    project_id, document_id = _seed_scored_document(client, data_dir, run_id="reqrun-ok")

    response = _create_scoring_run(
        client,
        project_id=project_id,
        requirement_run_id="reqrun-ok",
        idempotency_key="score-ok",
    )
    assert response.status_code == 200, response.json()
    payload = response.json()
    assert payload["status"] == "completed"
    assert payload["document_id"] == document_id
    assert payload["requirement_run_id"] == "reqrun-ok"
    result = payload["result_json"]
    assert result["status"] == "ok"
    assert result["summary"] == {"item_count": 1, "total_score": 20}
    item = result["items"][0]
    assert item["item_name"] == "开放接口能力"
    assert item["score_value"] == 20
    assert item["status"] == "needs_review"
    assert item["source_refs"][0]["document_id"] == document_id
    assert item["source_refs"][0]["quote"] == SCORED_PARAGRAPH

    reload_response = client.get(
        f"/v1/scoring-runs/{payload['scoring_run_id']}",
        params={"project_id": project_id},
    )
    assert reload_response.status_code == 200, reload_response.json()
    assert reload_response.json()["result_json"] == result


def test_duplicate_scoring_submit_replays_the_stored_run(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir, DeterministicScoringLLMProvider()))
    project_id, _ = _seed_scored_document(client, data_dir, run_id="reqrun-dup")

    first = _create_scoring_run(
        client,
        project_id=project_id,
        requirement_run_id="reqrun-dup",
        idempotency_key="score-dup",
    )
    second = _create_scoring_run(
        client,
        project_id=project_id,
        requirement_run_id="reqrun-dup",
        idempotency_key="score-dup",
    )
    assert first.status_code == 200, first.json()
    assert second.status_code == 200, second.json()
    assert second.json()["scoring_run_id"] == first.json()["scoring_run_id"]
    assert second.json()["result_json"] == first.json()["result_json"]


def test_scoring_run_is_invisible_from_another_project(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir, DeterministicScoringLLMProvider()))
    project_id, _ = _seed_scored_document(client, data_dir, run_id="reqrun-iso")
    other_project = _create_project(client, name="Scoring isolation other")

    created = _create_scoring_run(
        client,
        project_id=project_id,
        requirement_run_id="reqrun-iso",
        idempotency_key="score-iso",
    )
    assert created.status_code == 200, created.json()
    run_id = created.json()["scoring_run_id"]

    cross_project = client.get(f"/v1/scoring-runs/{run_id}", params={"project_id": other_project})
    assert cross_project.status_code == 404
    assert cross_project.json()["code"] == "SCORING_RUN_NOT_FOUND"

    cross_requirement = _create_scoring_run(
        client,
        project_id=other_project,
        requirement_run_id="reqrun-iso",
        idempotency_key="score-iso-other",
    )
    assert cross_requirement.status_code == 404
    assert cross_requirement.json()["code"] == "REQUIREMENT_RUN_NOT_FOUND"


def test_scoring_run_requires_a_configured_service(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir, None))
    project_id = _create_project(client, name="Scoring unconfigured")

    response = _create_scoring_run(
        client,
        project_id=project_id,
        requirement_run_id="reqrun-missing-service",
        idempotency_key="score-unconfigured",
    )

    assert response.status_code == 503
    payload = response.json()
    assert payload["code"] == "SCORING_SERVICE_ERROR"
    assert payload["message"] == "scoring service is not configured"
    assert payload["request_id"]


def test_missing_requirement_run_is_reported_as_not_found(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir, DeterministicScoringLLMProvider()))
    project_id = _create_project(client, name="Scoring missing run")

    response = _create_scoring_run(
        client,
        project_id=project_id,
        requirement_run_id="reqrun-absent",
        idempotency_key="score-absent",
    )

    assert response.status_code == 404
    assert response.json()["code"] == "REQUIREMENT_RUN_NOT_FOUND"


@pytest.mark.parametrize(
    ("failure", "expected_error_code"),
    [
        (ProviderError("provider is down"), "PROVIDER_UNAVAILABLE"),
        (ProviderTimeoutError("provider timed out"), "TIMEOUT"),
    ],
)
def test_provider_failures_are_persisted_as_failed_runs(
    tmp_path: Path,
    failure: Exception,
    expected_error_code: str,
) -> None:
    data_dir = tmp_path / "data"
    provider = FakeLLMProvider(responses=[failure], repeat_last=True)
    client = TestClient(_app(data_dir, provider))
    project_id, _ = _seed_scored_document(client, data_dir, run_id="reqrun-failure")

    response = _create_scoring_run(
        client,
        project_id=project_id,
        requirement_run_id="reqrun-failure",
        idempotency_key="score-failure",
    )

    assert response.status_code == 200, response.json()
    payload = response.json()
    assert payload["status"] == "failed"
    assert payload["error_code"] == expected_error_code
    assert payload["result_json"]["status"] == "failed"
    assert payload["result_json"]["items"] == []
    reloaded = client.get(
        f"/v1/scoring-runs/{payload['scoring_run_id']}",
        params={"project_id": project_id},
    )
    assert reloaded.status_code == 200
    assert reloaded.json()["error_code"] == expected_error_code


def _first_prompt_source(prompt: str) -> tuple[str, int, str]:
    for line in prompt.splitlines():
        if line.startswith("[") and "|page=" in line and "|block=" in line:
            document_id, rest = line[1:].split("|page=", 1)
            page_raw, rest = rest.split("|block=", 1)
            block_id = rest.split("|", 1)[0].rstrip("]")
            return document_id, int(page_raw), block_id
    raise AssertionError("prompt did not include a source block header")


class _RemoteScoringResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.status = 200

    def __enter__(self) -> _RemoteScoringResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body
