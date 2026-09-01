from __future__ import annotations

import logging
import sqlite3
from dataclasses import FrozenInstanceError
from io import BytesIO
from pathlib import Path
from typing import Any, cast
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from api.main import create_app
from application import (
    DataRetention,
    DeploymentScope,
    NetworkAllowlist,
    OcrWorkerConfig,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
    ScoringExtractionService,
    TechnicalParameterExtractionService,
)
from domain import DataLevel, DeploymentMode, NetworkEgressPolicy, PolicyEngine, ProviderKind
from domain.document import RequirementRunRecord, RequirementRunStatus
from infrastructure import DocumentRepository, ProjectRepository
from providers import (
    DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT,
    DeterministicTechnicalParameterLLMProvider,
    FakeOCRProvider,
    ProviderRegistry,
)
from providers.fake import FakeLLMProvider


def _response_json(response: Any) -> dict[str, Any]:
    return cast(dict[str, Any], response.json())


def _simple_docx(paragraph: str, rows: list[list[str]]) -> bytes:
    row_xml = "".join(
        "<w:tr>"
        + "".join(f"<w:tc><w:p><w:r><w:t>{escape(cell)}</w:t></w:r></w:p></w:tc>" for cell in row)
        + "</w:tr>"
        for row in rows
    )
    document_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>{escape(paragraph)}</w:t></w:r></w:p>
    <w:tbl>{row_xml}</w:tbl>
  </w:body>
</w:document>
""".encode()

    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types></Types>")
        archive.writestr("word/document.xml", document_xml)
    return buffer.getvalue()


def _scanned_pdf() -> bytes:
    return b"".join(
        [
            b"%PDF-1.4\n",
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
            b"3 0 obj << /Type /Page /Parent 2 0 R >> endobj\n",
            b"trailer << /Root 1 0 R >>\n%%EOF\n",
        ]
    )


def _scoring_service(data_dir: Path) -> ScoringExtractionService:
    provider = FakeLLMProvider(responses=[])
    return ScoringExtractionService(
        document_repository=DocumentRepository(data_dir / "app.sqlite3"),
        provider_registry=ProviderRegistry(public_llm=provider),
        runtime_security_config=RuntimeSecurityConfig(
            mode=DeploymentMode.PUBLIC_DEMO,
            providers=(
                ProviderEndpointConfig(
                    kind=ProviderKind.LLM,
                    name=provider.provider_name,
                    endpoint="https://llm.example.test",
                    deployment_scope=DeploymentScope.PUBLIC,
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                ),
            ),
            private_allowlist=NetworkAllowlist(),
            environment={},
        ),
    )


def _technical_parameter_service(data_dir: Path) -> TechnicalParameterExtractionService:
    provider = DeterministicTechnicalParameterLLMProvider()
    return TechnicalParameterExtractionService(
        document_repository=DocumentRepository(data_dir / "app.sqlite3"),
        provider_registry=ProviderRegistry(public_llm=provider),
        runtime_security_config=RuntimeSecurityConfig(
            mode=DeploymentMode.PUBLIC_DEMO,
            providers=(
                ProviderEndpointConfig(
                    kind=ProviderKind.LLM,
                    name=provider.provider_name,
                    endpoint=DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT,
                    deployment_scope=DeploymentScope.PUBLIC,
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                ),
            ),
            private_allowlist=NetworkAllowlist(),
            environment={},
        ),
    )


def _app(
    data_dir: Path,
    *,
    scoring_service: ScoringExtractionService | None = None,
    technical_parameter_service: TechnicalParameterExtractionService | None = None,
    enable_ocr_worker: bool = False,
    ocr_worker_poll_interval_seconds: float = 1.0,
) -> FastAPI:
    return create_app(
        data_dir=data_dir,
        scoring_service=scoring_service,
        technical_parameter_service=technical_parameter_service,
        ocr_provider=FakeOCRProvider(responses=[]),
        enable_ocr_worker=enable_ocr_worker,
        ocr_worker_poll_interval_seconds=ocr_worker_poll_interval_seconds,
    )


def test_ocr_worker_is_opt_in_and_validated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(tmp_path / "data")
    assert app.state.ocr_worker is None

    start_calls: list[str] = []
    stop_calls: list[str] = []

    def _start(self: Any) -> None:
        start_calls.append(self.worker_id)

    def _stop(self: Any) -> None:
        stop_calls.append(self.worker_id)

    monkeypatch.setattr("application.ocr_worker.OcrTaskWorker.start", _start)
    monkeypatch.setattr("application.ocr_worker.OcrTaskWorker.stop", _stop)

    worker_app = create_app(
        data_dir=tmp_path / "worker-data",
        ocr_provider=FakeOCRProvider(responses=[]),
        enable_ocr_worker=True,
        ocr_worker_poll_interval_seconds=0.25,
    )
    assert worker_app.state.ocr_worker is None

    with TestClient(worker_app):
        assert worker_app.state.ocr_worker is not None
        assert start_calls == [worker_app.state.ocr_worker.worker_id]

    assert worker_app.state.ocr_worker is not None
    assert stop_calls == [worker_app.state.ocr_worker.worker_id]

    with TestClient(worker_app):
        assert worker_app.state.ocr_worker is not None

    assert start_calls == [
        worker_app.state.ocr_worker.worker_id,
        worker_app.state.ocr_worker.worker_id,
    ]
    assert stop_calls == [
        worker_app.state.ocr_worker.worker_id,
        worker_app.state.ocr_worker.worker_id,
    ]

    with pytest.raises(
        ValueError,
        match="lease_seconds must be greater than poll_interval_seconds",
    ):
        OcrWorkerConfig(poll_interval_seconds=1.0, lease_seconds=1)


def test_ocr_worker_startup_failure_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _start(self: Any) -> None:
        raise RuntimeError("worker startup boom")

    monkeypatch.setattr("application.ocr_worker.OcrTaskWorker.start", _start)

    worker_app = create_app(
        data_dir=tmp_path / "startup-failure",
        ocr_provider=FakeOCRProvider(responses=[]),
        enable_ocr_worker=True,
    )

    with pytest.raises(RuntimeError, match="worker startup boom"):
        with TestClient(worker_app):
            pass


def test_ocr_worker_background_exception_is_logged(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _run_once(self: Any) -> int:
        raise RuntimeError("background worker boom")

    monkeypatch.setattr("application.ocr_worker.OcrTaskWorker.run_once", _run_once)
    caplog.set_level(logging.ERROR, logger="application.ocr_worker")

    worker_app = create_app(
        data_dir=tmp_path / "background-error",
        ocr_provider=FakeOCRProvider(responses=[]),
        enable_ocr_worker=True,
        ocr_worker_poll_interval_seconds=0.01,
    )

    with TestClient(worker_app):
        worker = cast(Any, worker_app.state.ocr_worker)
        assert worker is not None
        thread = worker._thread
        assert thread is not None
        thread.join(timeout=2)
        assert not thread.is_alive()

    records = [
        record for record in caplog.records if getattr(record, "event", None) == "worker_error"
    ]
    assert records
    assert any(getattr(record, "error_type", None) == "RuntimeError" for record in records)
    assert "background worker boom" not in caplog.text
    assert "Traceback" not in caplog.text


def _create_project(
    client: TestClient,
    *,
    name: str,
    data_level: str = "PUBLIC",
    deployment_mode: str = "PUBLIC_DEMO",
    extra: dict[str, object] | None = None,
) -> str:
    payload: dict[str, object] = {
        "name": name,
        "data_level": data_level,
        "deployment_mode": deployment_mode,
    }
    if extra is not None:
        payload.update(extra)
    response = client.post("/v1/projects", json=payload)
    assert response.status_code == 200, _response_json(response)
    return cast(str, _response_json(response)["project_id"])


def _upload_document(
    client: TestClient,
    *,
    project_id: str,
    filename: str,
    paragraph: str,
    rows: list[list[str]],
) -> dict[str, Any]:
    response = client.post(
        f"/v1/projects/{project_id}/documents",
        files={
            "file": (
                filename,
                _simple_docx(paragraph, rows),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert response.status_code == 200, _response_json(response)
    return _response_json(response)


def _parse_document(client: TestClient, *, document_id: str) -> dict[str, Any]:
    response = client.post(f"/v1/documents/{document_id}/parse")
    assert response.status_code == 200, _response_json(response)
    return _response_json(response)


def _seed_completed_requirement_run(
    *,
    db_path: Path,
    run_id: str,
    project_id: str,
    document_id: str,
    block_id: str,
    quote: str,
) -> None:
    DocumentRepository(db_path).insert_requirement_run_if_absent(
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
                        "requirement_text": quote,
                        "requirement_type": "technical",
                        "source_refs": [
                            {
                                "document_id": document_id,
                                "page_number": 1,
                                "block_id": block_id,
                                "quote": quote,
                            }
                        ],
                        "confidence": 0.9,
                        "needs_review": False,
                    }
                ]
            },
        )
    )


def _error_payload_has_contract(response: Any, *, code: str) -> None:
    payload = _response_json(response)
    assert payload["code"] == code
    assert payload["message"]
    assert payload["request_id"]


def test_health_and_project_lifecycle(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    db_path = data_dir / "app.sqlite3"
    client = TestClient(_app(data_dir))

    list_response = client.get("/v1/projects")
    assert list_response.status_code == 200
    assert _response_json(list_response) == {"projects": [], "total": 0}

    health_response = client.get("/health")
    assert health_response.status_code == 200
    assert _response_json(health_response) == {"status": "ok"}

    ready_response = client.get("/ready")
    assert ready_response.status_code == 200
    assert _response_json(ready_response) == {
        "status": "ready",
        "database": "ok",
        "ocr_worker": {
            "enabled": False,
            "running": False,
            "thread_alive": False,
            "stop_requested": False,
            "last_error_type": None,
        },
    }

    create_response = client.post(
        "/v1/projects",
        json={
            "name": "Synthetic tender project",
            "data_level": "PUBLIC",
            "deployment_mode": "PUBLIC_DEMO",
        },
    )
    assert create_response.status_code == 200, _response_json(create_response)
    project = _response_json(create_response)
    project_id = cast(str, project["project_id"])
    assert project["name"] == "Synthetic tender project"
    assert project["data_level"] == "PUBLIC"
    assert project["deployment_mode"] == "PUBLIC_DEMO"
    assert project["created_at"]

    projects_response = client.get("/v1/projects")
    assert projects_response.status_code == 200
    projects_payload = _response_json(projects_response)
    assert projects_payload["total"] == 1
    assert [item["project_id"] for item in projects_payload["projects"]] == [project_id]

    get_response = client.get(f"/v1/projects/{project_id}")
    assert get_response.status_code == 200
    assert _response_json(get_response)["project_id"] == project_id

    persisted_project = ProjectRepository(db_path).get_project(project_id=project_id)
    assert persisted_project is not None
    assert persisted_project.project_id == project_id
    assert persisted_project.name == "Synthetic tender project"


def test_http_routes_are_registered(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    app = cast(FastAPI, client.app)

    registered_routes: set[tuple[str, str]] = set()
    for route in app.routes:
        if not isinstance(route, APIRoute) or route.methods is None:
            continue
        methods = route.methods - {"HEAD", "OPTIONS"}
        registered_routes.update((method, route.path) for method in methods)

    assert {
        ("GET", "/health"),
        ("GET", "/ready"),
        ("POST", "/v1/projects"),
        ("GET", "/v1/projects"),
        ("GET", "/v1/projects/{project_id}"),
        ("POST", "/v1/projects/{project_id}/documents"),
        ("GET", "/v1/projects/{project_id}/documents"),
        ("POST", "/v1/documents/{document_id}/parse"),
        ("POST", "/v1/documents/{document_id}/ocr-tasks"),
        ("GET", "/v1/documents/{document_id}/blocks"),
        ("GET", "/v1/documents/{document_id}/tables"),
        ("DELETE", "/v1/documents/{document_id}"),
        ("POST", "/v1/projects/{project_id}/search"),
        ("POST", "/v1/projects/{project_id}/scoring-runs"),
        ("GET", "/v1/scoring-runs/{run_id}"),
        ("POST", "/v1/projects/{project_id}/technical-parameter-runs"),
        ("GET", "/v1/technical-parameter-runs/{run_id}"),
        ("GET", "/v1/projects/{project_id}/technical-parameters"),
        ("GET", "/v1/ocr-tasks/{task_id}"),
        ("POST", "/v1/ocr-tasks/{task_id}:start"),
        ("POST", "/v1/ocr-tasks/{task_id}:complete"),
        ("POST", "/v1/ocr-tasks/{task_id}:retry"),
        ("POST", "/v1/ocr-tasks/{task_id}:fail"),
    } <= registered_routes


def test_document_http_lifecycle_and_project_isolation(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))

    project_response = client.post(
        "/v1/projects",
        json={
            "name": "Document flow project",
            "data_level": "PUBLIC",
            "deployment_mode": "PUBLIC_DEMO",
        },
    )
    assert project_response.status_code == 200
    project_id = cast(str, _response_json(project_response)["project_id"])

    other_project_response = client.post(
        "/v1/projects",
        json={
            "name": "Other project",
            "data_level": "PUBLIC",
            "deployment_mode": "PUBLIC_DEMO",
        },
    )
    assert other_project_response.status_code == 200
    other_project_id = cast(str, _response_json(other_project_response)["project_id"])

    upload_response = client.post(
        f"/v1/projects/{project_id}/documents",
        files={
            "file": (
                "synthetic.docx",
                _simple_docx(
                    "Synthetic tender scoring clause",
                    [["Item", "Score"], ["Security", "5"]],
                ),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert upload_response.status_code == 200
    document = _response_json(upload_response)["document"]
    document_id = cast(str, document["document_id"])
    assert document["project_id"] == project_id
    assert document["status"] == "uploaded"

    documents_response = client.get(f"/v1/projects/{project_id}/documents")
    assert documents_response.status_code == 200
    documents_payload = _response_json(documents_response)
    assert documents_payload["total"] == 1
    assert documents_payload["project"]["project_id"] == project_id
    assert [item["document_id"] for item in documents_payload["documents"]] == [document_id]
    assert "storage_path" not in documents_payload["documents"][0]

    parse_response = client.post(f"/v1/documents/{document_id}/parse")
    assert parse_response.status_code == 200
    parse_payload = _response_json(parse_response)
    assert parse_payload["document"]["status"] == "parsed"
    assert parse_payload["document"]["page_count"] == 1
    assert parse_payload["parse_task"]["status"] == "succeeded"
    assert parse_payload["parsed_document"] is not None
    assert len(parse_payload["parsed_document"]["blocks"]) == 2
    assert len(parse_payload["parsed_document"]["tables"]) == 1

    blocks_response = client.get(
        f"/v1/documents/{document_id}/blocks",
        params={"project_id": project_id},
    )
    assert blocks_response.status_code == 200
    blocks_payload = _response_json(blocks_response)
    assert blocks_payload["document"]["status"] == "parsed"
    assert [block["block_type"] for block in blocks_payload["blocks"]] == ["text", "table"]

    tables_response = client.get(
        f"/v1/documents/{document_id}/tables",
        params={"project_id": project_id},
    )
    assert tables_response.status_code == 200
    tables_payload = _response_json(tables_response)
    assert tables_payload["document"]["document_id"] == document_id
    assert tables_payload["tables"][0]["rows"] == [["Item", "Score"], ["Security", "5"]]

    mismatch_response = client.get(
        f"/v1/documents/{document_id}/blocks",
        params={"project_id": other_project_id},
    )
    assert mismatch_response.status_code == 404
    assert _response_json(mismatch_response)["code"] == "DOCUMENT_NOT_FOUND"

    other_documents_response = client.get(f"/v1/projects/{other_project_id}/documents")
    assert other_documents_response.status_code == 200
    assert _response_json(other_documents_response) == {
        "project": _response_json(other_project_response),
        "documents": [],
        "total": 0,
    }

    delete_response = client.delete(
        f"/v1/documents/{document_id}",
        params={"project_id": project_id},
    )
    assert delete_response.status_code == 200
    delete_payload = _response_json(delete_response)
    assert delete_payload == {
        "deleted": True,
        "document_id": document_id,
        "project_id": project_id,
    }

    missing_blocks_response = client.get(
        f"/v1/documents/{document_id}/blocks",
        params={"project_id": project_id},
    )
    assert missing_blocks_response.status_code == 404
    assert _response_json(missing_blocks_response)["code"] == "DOCUMENT_NOT_FOUND"

    post_delete_documents_response = client.get(f"/v1/projects/{project_id}/documents")
    assert post_delete_documents_response.status_code == 200
    assert _response_json(post_delete_documents_response)["documents"] == []


def test_ocr_http_lifecycle_and_project_isolation(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))

    project_response = client.post(
        "/v1/projects",
        json={
            "name": "OCR project",
            "data_level": "PUBLIC",
            "deployment_mode": "PUBLIC_DEMO",
        },
    )
    assert project_response.status_code == 200
    project_id = cast(str, _response_json(project_response)["project_id"])

    other_project_response = client.post(
        "/v1/projects",
        json={
            "name": "OCR project other",
            "data_level": "PUBLIC",
            "deployment_mode": "PUBLIC_DEMO",
        },
    )
    assert other_project_response.status_code == 200
    other_project_id = cast(str, _response_json(other_project_response)["project_id"])

    upload_response = client.post(
        f"/v1/projects/{project_id}/documents",
        files={"file": ("scan.pdf", _scanned_pdf(), "application/pdf")},
    )
    assert upload_response.status_code == 200, _response_json(upload_response)
    document_id = cast(str, _response_json(upload_response)["document"]["document_id"])

    parse_response = client.post(f"/v1/documents/{document_id}/parse")
    assert parse_response.status_code == 200, _response_json(parse_response)
    parse_payload = _response_json(parse_response)
    assert parse_payload["parse_task"]["status"] == "failed"
    assert parse_payload["parse_task"]["error_type"] == "OCR_REQUIRED"
    assert parse_payload["parsed_document"] is None

    create_response = client.post(
        f"/v1/documents/{document_id}/ocr-tasks",
        headers={"Idempotency-Key": "ocr-http-key"},
    )
    assert create_response.status_code == 200, _response_json(create_response)
    created = _response_json(create_response)
    ocr_task_id = cast(str, created["ocr_task"]["task_id"])
    assert created["ocr_task"]["status"] == "pending"
    assert "lease_owner" not in created["ocr_task"]
    assert "lease_expires_at" not in created["ocr_task"]
    assert "execution_context_json" not in created["ocr_task"]
    assert created["parse_task"]["status"] == "failed"
    assert created["document"]["status"] == "ocr_pending"

    wrong_scope_response = client.get(
        f"/v1/ocr-tasks/{ocr_task_id}",
        params={"project_id": other_project_id},
    )
    assert wrong_scope_response.status_code == 404
    assert _response_json(wrong_scope_response)["code"] == "OCR_TASK_NOT_FOUND"

    start_response = client.post(f"/v1/ocr-tasks/{ocr_task_id}:start")
    assert start_response.status_code == 200, _response_json(start_response)
    started = _response_json(start_response)
    assert started["ocr_task"]["status"] == "running"

    complete_response = client.post(
        f"/v1/ocr-tasks/{ocr_task_id}:complete",
        json={
            "pages": [
                {"page_number": 1, "text": "Scanned tender clause"},
                {"page_number": 2, "text": "Second OCR line"},
            ]
        },
    )
    assert complete_response.status_code == 200, _response_json(complete_response)
    completed = _response_json(complete_response)
    assert completed["ocr_task"]["status"] == "succeeded"
    assert completed["document"]["status"] == "parsed"
    assert [block["block_type"] for block in completed["parsed_document"]["blocks"]] == [
        "ocr_text",
        "ocr_text",
    ]
    assert [block["text"] for block in completed["parsed_document"]["blocks"]] == [
        "Scanned tender clause",
        "Second OCR line",
    ]

    get_response = client.get(f"/v1/ocr-tasks/{ocr_task_id}")
    assert get_response.status_code == 200
    get_payload = _response_json(get_response)
    assert get_payload["ocr_task"]["status"] == "succeeded"
    assert "lease_owner" not in get_payload["ocr_task"]
    assert "lease_expires_at" not in get_payload["ocr_task"]
    assert "execution_context_json" not in get_payload["ocr_task"]
    assert "lease_owner" not in created["ocr_task"]
    assert "lease_expires_at" not in created["ocr_task"]
    assert "execution_context_json" not in created["ocr_task"]
    repeated_complete_response = client.post(
        f"/v1/ocr-tasks/{ocr_task_id}:complete",
        json={"pages": [{"page_number": 1, "text": "ignored"}]},
    )
    assert repeated_complete_response.status_code == 200, _response_json(repeated_complete_response)
    assert len(_response_json(repeated_complete_response)["parsed_document"]["blocks"]) == 2

    provider_override_response = client.post(
        f"/v1/ocr-tasks/{ocr_task_id}:complete",
        json={
            "pages": [{"page_number": 1, "text": "ignored"}],
            "provider_name": "attacker-provider",
        },
    )
    assert provider_override_response.status_code == 422
    assert _response_json(provider_override_response)["code"] == "VALIDATION_ERROR"

    failed_upload_response = client.post(
        f"/v1/projects/{project_id}/documents",
        files={"file": ("scan-fail.pdf", _scanned_pdf(), "application/pdf")},
    )
    assert failed_upload_response.status_code == 200, _response_json(failed_upload_response)
    failed_document_id = cast(
        str, _response_json(failed_upload_response)["document"]["document_id"]
    )

    failed_parse_response = client.post(f"/v1/documents/{failed_document_id}/parse")
    assert failed_parse_response.status_code == 200, _response_json(failed_parse_response)
    assert _response_json(failed_parse_response)["parse_task"]["error_type"] == "OCR_REQUIRED"

    failed_create_response = client.post(
        f"/v1/documents/{failed_document_id}/ocr-tasks",
        headers={"Idempotency-Key": "ocr-http-fail-key"},
    )
    assert failed_create_response.status_code == 200, _response_json(failed_create_response)
    failed_ocr_task_id = cast(str, _response_json(failed_create_response)["ocr_task"]["task_id"])

    direct_fail_response = client.post(
        f"/v1/ocr-tasks/{failed_ocr_task_id}:fail",
        json={
            "error_code": "OCR_PROVIDER_UNAVAILABLE",
            "error_message": "provider is down",
            "retryable": True,
        },
    )
    assert direct_fail_response.status_code == 200, _response_json(direct_fail_response)
    direct_failed_payload = _response_json(direct_fail_response)
    assert direct_failed_payload["ocr_task"]["status"] == "failed"
    assert direct_failed_payload["ocr_task"]["error_code"] == "OCR_PROVIDER_UNAVAILABLE"

    repeated_fail_response = client.post(
        f"/v1/ocr-tasks/{failed_ocr_task_id}:fail",
        json={
            "error_code": "OCR_PROVIDER_UNAVAILABLE",
            "error_message": "provider is down",
            "retryable": True,
        },
    )
    assert repeated_fail_response.status_code == 200, _response_json(repeated_fail_response)
    assert _response_json(repeated_fail_response)["ocr_task"]["status"] == "failed"

    retry_wrong_scope_response = client.post(
        f"/v1/ocr-tasks/{failed_ocr_task_id}:retry",
        params={"project_id": other_project_id},
    )
    assert retry_wrong_scope_response.status_code == 404
    assert _response_json(retry_wrong_scope_response)["code"] == "OCR_TASK_NOT_FOUND"

    retry_response = client.post(f"/v1/ocr-tasks/{failed_ocr_task_id}:retry")
    assert retry_response.status_code == 200, _response_json(retry_response)
    retry_payload = _response_json(retry_response)
    assert retry_payload["ocr_task"]["status"] == "pending"
    assert retry_payload["document"]["status"] == "ocr_pending"

    pending_search_response = client.post(
        f"/v1/projects/{project_id}/search",
        json={"query": "Scanned tender clause", "top_k": 5},
    )
    assert pending_search_response.status_code == 200, _response_json(pending_search_response)
    assert _response_json(pending_search_response)["candidates"] == []


def test_full_chain_http_acceptance_and_deleted_content_is_hidden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    db_path = data_dir / "app.sqlite3"
    client = TestClient(_app(data_dir, scoring_service=_scoring_service(data_dir)))

    def _scoring_node(state: dict[str, object], **kwargs: object) -> dict[str, object]:
        return {
            "scoring_items": [
                {
                    "item_name": "Shared keyword security score",
                    "category": "Technical",
                    "max_score": 7,
                    "scoring_rule": quote_a,
                    "required_evidence": ["shared-keyword"],
                    "source_refs": [
                        {
                            "document_id": document_a,
                            "page_number": 1,
                            "block_id": block_a,
                            "quote": quote_a,
                        }
                    ],
                    "confidence": 0.95,
                    "needs_review": False,
                }
            ],
            "scoring_status": "OK",
            "scoring_run_metadata": {
                "model_name": state["model_name"],
                "prompt_version": state["prompt_version"],
                "status": "OK",
            },
        }

    monkeypatch.setattr("workflow.extract_scoring_node", _scoring_node)

    project_a = _create_project(client, name="Full chain A")
    project_b = _create_project(client, name="Full chain B")

    upload_a = _upload_document(
        client,
        project_id=project_a,
        filename="full-chain-a.docx",
        paragraph="Shared-keyword security controls belong to project A only.",
        rows=[["Item", "Score"], ["Shared-keyword", "7"]],
    )
    upload_b = _upload_document(
        client,
        project_id=project_b,
        filename="full-chain-b.docx",
        paragraph="Shared-keyword supplier controls belong to project B only.",
        rows=[["Item", "Score"], ["Shared-keyword", "3"]],
    )
    assert str(tmp_path) not in str(upload_a)
    assert "storage_path" not in upload_a["document"]

    document_a = cast(str, upload_a["document"]["document_id"])
    document_b = cast(str, upload_b["document"]["document_id"])
    parsed_a = _parse_document(client, document_id=document_a)
    parsed_b = _parse_document(client, document_id=document_b)
    assert str(tmp_path) not in str(parsed_a)
    assert "storage_path" not in parsed_a["document"]

    block_a = cast(str, parsed_a["parsed_document"]["blocks"][0]["block_id"])
    quote_a = "Shared-keyword security controls belong to project A only."
    assert parsed_b["document"]["project_id"] == project_b

    blocks_response = client.get(
        f"/v1/documents/{document_a}/blocks",
        params={"project_id": project_a},
    )
    assert blocks_response.status_code == 200
    blocks_payload = _response_json(blocks_response)
    assert [block["document_id"] for block in blocks_payload["blocks"]] == [document_a, document_a]

    tables_response = client.get(
        f"/v1/documents/{document_a}/tables",
        params={"project_id": project_a},
    )
    assert tables_response.status_code == 200
    assert _response_json(tables_response)["tables"][0]["rows"] == [
        ["Item", "Score"],
        ["Shared-keyword", "7"],
    ]

    search_a_response = client.post(
        f"/v1/projects/{project_a}/search",
        json={"query": "Shared-keyword", "top_k": 10},
    )
    assert search_a_response.status_code == 200
    search_a = _response_json(search_a_response)
    assert {candidate["document_id"] for candidate in search_a["candidates"]} == {document_a}
    assert all(candidate["project_id"] == project_a for candidate in search_a["candidates"])

    search_b_response = client.post(
        f"/v1/projects/{project_b}/search",
        json={"query": "Shared-keyword", "top_k": 10},
    )
    assert search_b_response.status_code == 200
    search_b = _response_json(search_b_response)
    assert {candidate["document_id"] for candidate in search_b["candidates"]} == {document_b}
    assert all(candidate["project_id"] == project_b for candidate in search_b["candidates"])

    requirement_run_id = "req-run-full-chain-a"
    _seed_completed_requirement_run(
        db_path=db_path,
        run_id=requirement_run_id,
        project_id=project_a,
        document_id=document_a,
        block_id=block_a,
        quote=quote_a,
    )

    scoring_response = client.post(
        f"/v1/projects/{project_a}/scoring-runs",
        headers={"Idempotency-Key": "score-full-chain-a"},
        json={
            "requirement_run_id": requirement_run_id,
            "model_name": "score-model",
            "prompt_version": "score-v1",
            "max_retries": 0,
        },
    )
    assert scoring_response.status_code == 200, _response_json(scoring_response)
    scoring = _response_json(scoring_response)
    scoring_run_id = cast(str, scoring["scoring_run_id"])
    result_item = scoring["result_json"]["items"][0]
    assert scoring["document_id"] == document_a
    assert scoring["requirement_run_id"] == requirement_run_id
    assert result_item["source_refs"] == [
        {
            "document_id": document_a,
            "page_number": 1,
            "block_id": block_a,
            "quote": quote_a,
        }
    ]

    for response in (
        client.post(f"/v1/documents/{document_a}/parse", params={"project_id": project_b}),
        client.get(f"/v1/documents/{document_a}/blocks", params={"project_id": project_b}),
        client.get(f"/v1/documents/{document_a}/tables", params={"project_id": project_b}),
        client.delete(f"/v1/documents/{document_a}", params={"project_id": project_b}),
        client.get(f"/v1/scoring-runs/{scoring_run_id}", params={"project_id": project_b}),
    ):
        assert response.status_code == 404

    delete_response = client.delete(
        f"/v1/documents/{document_a}",
        params={"project_id": project_a},
    )
    assert delete_response.status_code == 200
    assert (
        DocumentRepository(db_path).get_document(
            project_id=project_a,
            document_id=document_a,
        )
        is None
    )

    for response in (
        client.get(f"/v1/documents/{document_a}/blocks", params={"project_id": project_a}),
        client.get(f"/v1/documents/{document_a}/tables", params={"project_id": project_a}),
        client.get(f"/v1/scoring-runs/{scoring_run_id}"),
    ):
        assert response.status_code == 404

    search_deleted_response = client.post(
        f"/v1/projects/{project_a}/search",
        json={"query": "Shared-keyword", "top_k": 10},
    )
    assert search_deleted_response.status_code == 200
    assert _response_json(search_deleted_response)["candidates"] == []


def test_project_keyword_search_returns_project_scoped_results(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))

    def _create_project(name: str) -> str:
        response = client.post(
            "/v1/projects",
            json={
                "name": name,
                "data_level": "PUBLIC",
                "deployment_mode": "PUBLIC_DEMO",
            },
        )
        assert response.status_code == 200
        return cast(str, _response_json(response)["project_id"])

    def _upload_and_parse(project_id: str, paragraph: str) -> str:
        upload_response = client.post(
            f"/v1/projects/{project_id}/documents",
            files={
                "file": (
                    f"{project_id}.docx",
                    _simple_docx(
                        paragraph,
                        [["Item", "Score"], ["Security", "5"]],
                    ),
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
        )
        assert upload_response.status_code == 200
        document_id = cast(str, _response_json(upload_response)["document"]["document_id"])

        parse_response = client.post(f"/v1/documents/{document_id}/parse")
        assert parse_response.status_code == 200
        return document_id

    project_a = _create_project("Search project A")
    project_b = _create_project("Search project B")
    document_a = _upload_and_parse(project_a, "Synthetic tender scoring clause A")
    document_b = _upload_and_parse(project_b, "Synthetic tender scoring clause B")

    search_response = client.post(
        f"/v1/projects/{project_a}/search",
        json={"query": "Synthetic tender scoring clause", "top_k": 5},
    )
    assert search_response.status_code == 200
    payload = _response_json(search_response)
    assert payload["query"]["project_id"] == project_a
    assert payload["query"]["query_text"] == "Synthetic tender scoring clause"
    assert payload["query"]["top_k"] == 5
    assert payload["total_candidates"] == 1
    assert [candidate["document_id"] for candidate in payload["candidates"]] == [document_a]
    assert [candidate["retrieval_method"] for candidate in payload["candidates"]] == ["keyword"]
    assert payload["candidates"][0]["text"] == "Synthetic tender scoring clause A"

    other_search_response = client.post(
        f"/v1/projects/{project_b}/search",
        json={"query": "Synthetic tender scoring clause", "top_k": 5},
    )
    assert other_search_response.status_code == 200
    other_payload = _response_json(other_search_response)
    assert [candidate["document_id"] for candidate in other_payload["candidates"]] == [document_b]
    assert other_payload["candidates"][0]["text"] == "Synthetic tender scoring clause B"


def test_scoring_run_http_create_get_and_project_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    db_path = data_dir / "app.sqlite3"
    client = TestClient(_app(data_dir, scoring_service=_scoring_service(data_dir)))

    def _scoring_node(state: dict[str, object], **kwargs: object) -> dict[str, object]:
        return {
            "scoring_items": [
                {
                    "item_name": "Security scoring",
                    "category": "Technical",
                    "max_score": 5,
                    "scoring_rule": "Security controls count for 5 points.",
                    "required_evidence": ["security controls"],
                    "source_refs": [
                        {
                            "document_id": document_id,
                            "page_number": 1,
                            "block_id": source_block_id,
                            "quote": "Security controls count for 5 points.",
                        }
                    ],
                    "confidence": 0.9,
                    "needs_review": False,
                }
            ],
            "scoring_status": "OK",
            "scoring_run_metadata": {
                "model_name": state["model_name"],
                "prompt_version": state["prompt_version"],
                "status": "OK",
            },
        }

    monkeypatch.setattr("workflow.extract_scoring_node", _scoring_node)

    project_response = client.post(
        "/v1/projects",
        json={
            "name": "Scoring project",
            "data_level": "PUBLIC",
            "deployment_mode": "PUBLIC_DEMO",
        },
    )
    assert project_response.status_code == 200
    project_id = cast(str, _response_json(project_response)["project_id"])

    other_project_response = client.post(
        "/v1/projects",
        json={
            "name": "Other scoring project",
            "data_level": "PUBLIC",
            "deployment_mode": "PUBLIC_DEMO",
        },
    )
    assert other_project_response.status_code == 200
    other_project_id = cast(str, _response_json(other_project_response)["project_id"])

    upload_response = client.post(
        f"/v1/projects/{project_id}/documents",
        files={
            "file": (
                "scoring.docx",
                _simple_docx(
                    "Security controls count for 5 points.",
                    [["Item", "Score"], ["Security", "5"]],
                ),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert upload_response.status_code == 200
    document_id = cast(str, _response_json(upload_response)["document"]["document_id"])

    parse_response = client.post(f"/v1/documents/{document_id}/parse")
    assert parse_response.status_code == 200
    source_block = _response_json(parse_response)["parsed_document"]["blocks"][0]
    source_block_id = cast(str, source_block["block_id"])

    requirement_run_id = "req-run-http-001"
    DocumentRepository(db_path).insert_requirement_run_if_absent(
        RequirementRunRecord(
            run_id=requirement_run_id,
            project_id=project_id,
            document_id=document_id,
            operation_name="extract_requirements",
            idempotency_key="req-http-key",
            request_fingerprint="req-http-fingerprint",
            status=RequirementRunStatus.COMPLETED,
            result_json={
                "requirements": [
                    {
                        "requirement_id": "req-001",
                        "requirement_text": "Security controls count for 5 points.",
                        "requirement_type": "technical",
                        "source_refs": [
                            {
                                "document_id": document_id,
                                "page_number": 1,
                                "block_id": source_block_id,
                                "quote": "Security controls count for 5 points.",
                            }
                        ],
                        "confidence": 0.9,
                        "needs_review": False,
                    }
                ]
            },
        )
    )

    create_response = client.post(
        f"/v1/projects/{project_id}/scoring-runs",
        headers={"Idempotency-Key": "score-http-key"},
        json={
            "requirement_run_id": requirement_run_id,
            "model_name": "score-model",
            "prompt_version": "score-v1",
            "max_retries": 0,
        },
    )
    assert create_response.status_code == 200, _response_json(create_response)
    created = _response_json(create_response)
    scoring_run_id = cast(str, created["scoring_run_id"])
    assert created["status"] == "completed"
    assert created["requirement_run_id"] == requirement_run_id
    assert created["document_id"] == document_id
    assert created["result_json"]["status"] == "ok"
    assert created["result_json"]["summary"] == {"item_count": 1, "total_score": 5}

    replay_response = client.post(
        f"/v1/projects/{project_id}/scoring-runs",
        headers={"Idempotency-Key": "score-http-key"},
        json={
            "requirement_run_id": requirement_run_id,
            "model_name": "score-model",
            "prompt_version": "score-v1",
            "max_retries": 0,
        },
    )
    assert replay_response.status_code == 200
    assert _response_json(replay_response) == created

    get_response = client.get(f"/v1/scoring-runs/{scoring_run_id}")
    assert get_response.status_code == 200
    assert _response_json(get_response) == created

    mismatch_response = client.get(
        f"/v1/scoring-runs/{scoring_run_id}",
        params={"project_id": other_project_id},
    )
    assert mismatch_response.status_code == 404
    assert _response_json(mismatch_response)["code"] == "SCORING_RUN_NOT_FOUND"


def test_technical_parameter_http_create_get_list_idempotency_and_project_isolation(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(
        _app(
            data_dir,
            technical_parameter_service=_technical_parameter_service(data_dir),
        )
    )
    project_id = _create_project(client, name="Technical parameter project")
    other_project_id = _create_project(client, name="Other technical parameter project")
    document = _upload_document(
        client,
        project_id=project_id,
        filename="technical-parameters.docx",
        paragraph="服务器CPU核心数不低于8核；内存容量不小于32GB。",
        rows=[["参数", "要求"], ["并发用户数", "不低于2000人"]],
    )
    document_id = cast(str, document["document"]["document_id"])
    parsed = _parse_document(client, document_id=document_id)
    text_block_id = cast(str, parsed["parsed_document"]["blocks"][0]["block_id"])

    body = {"document_id": document_id, "timeout_seconds": 30.0, "max_retries": 0}
    create_response = client.post(
        f"/v1/projects/{project_id}/technical-parameter-runs",
        headers={"Idempotency-Key": "tech-param-http-key"},
        json=body,
    )
    assert create_response.status_code == 200, _response_json(create_response)
    created = _response_json(create_response)
    run = created["technical_parameter_run"]
    result = created["result"]
    run_id = cast(str, run["run_id"])
    assert run["project_id"] == project_id
    assert run["document_id"] == document_id
    assert run["status"] == "completed"
    assert result["technical_parameter_run_id"] == run_id
    assert result["status"] == "completed"
    assert result["parameters"]

    cpu_parameter = next(item for item in result["parameters"] if item["name"] == "服务器CPU核心数")
    assert cpu_parameter["operator"] == ">="
    assert cpu_parameter["expected_value"] == 8
    assert cpu_parameter["unit"] == "核"
    assert cpu_parameter["category"] == "capacity"
    assert cpu_parameter["source_refs"] == [
        {
            "document_id": document_id,
            "page_number": 1,
            "block_id": text_block_id,
            "quote": "服务器CPU核心数不低于8核；内存容量不小于32GB。",
        }
    ]

    replay_response = client.post(
        f"/v1/projects/{project_id}/technical-parameter-runs",
        headers={"Idempotency-Key": "tech-param-http-key"},
        json=body,
    )
    assert replay_response.status_code == 200
    assert _response_json(replay_response) == created

    get_response = client.get(f"/v1/technical-parameter-runs/{run_id}")
    assert get_response.status_code == 200
    assert _response_json(get_response)["technical_parameter_run"] == run

    mismatch_response = client.get(
        f"/v1/technical-parameter-runs/{run_id}",
        params={"project_id": other_project_id},
    )
    assert mismatch_response.status_code == 404
    assert _response_json(mismatch_response)["code"] == "TECHNICAL_PARAMETER_RUN_NOT_FOUND"

    list_response = client.get(f"/v1/projects/{project_id}/technical-parameters")
    assert list_response.status_code == 200
    listed = _response_json(list_response)
    assert listed["project_id"] == project_id
    assert listed["total"] == len(result["parameters"])
    assert all(item["project_id"] == project_id for item in listed["technical_parameters"])
    assert {item["technical_parameter_run_id"] for item in listed["technical_parameters"]} == {
        run_id
    }
    assert any(
        item["name"] == "服务器CPU核心数" and item["evidence"] == cpu_parameter["source_refs"]
        for item in listed["technical_parameters"]
    )

    other_list_response = client.get(f"/v1/projects/{other_project_id}/technical-parameters")
    assert other_list_response.status_code == 200
    assert _response_json(other_list_response)["technical_parameters"] == []


def test_technical_parameter_http_rejects_unconfigured_unparsed_and_body_overrides(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    unconfigured_client = TestClient(_app(data_dir))
    project_id = _create_project(unconfigured_client, name="Unconfigured technical parameters")
    upload = _upload_document(
        unconfigured_client,
        project_id=project_id,
        filename="unconfigured-tech-parameters.docx",
        paragraph="CPU核心数不低于8核。",
        rows=[],
    )
    document_id = cast(str, upload["document"]["document_id"])

    unconfigured_response = unconfigured_client.post(
        f"/v1/projects/{project_id}/technical-parameter-runs",
        headers={"Idempotency-Key": "tech-param-unconfigured"},
        json={"document_id": document_id, "max_retries": 0},
    )
    assert unconfigured_response.status_code == 503
    _error_payload_has_contract(
        unconfigured_response,
        code="TECHNICAL_PARAMETER_SERVICE_UNAVAILABLE",
    )

    client = TestClient(
        _app(
            tmp_path / "configured-data",
            technical_parameter_service=_technical_parameter_service(tmp_path / "configured-data"),
        )
    )
    configured_project_id = _create_project(client, name="Configured technical parameters")
    configured_upload = _upload_document(
        client,
        project_id=configured_project_id,
        filename="configured-tech-parameters.docx",
        paragraph="CPU核心数不低于8核。",
        rows=[],
    )
    configured_document_id = cast(str, configured_upload["document"]["document_id"])

    body_override_response = client.post(
        f"/v1/projects/{configured_project_id}/technical-parameter-runs",
        headers={"Idempotency-Key": "tech-param-body-override"},
        json={
            "document_id": configured_document_id,
            "provider": "https://evil.example.test",
            "model_name": "request-body-model",
            "max_retries": 0,
        },
    )
    assert body_override_response.status_code == 422
    _error_payload_has_contract(body_override_response, code="VALIDATION_ERROR")

    unparsed_response = client.post(
        f"/v1/projects/{configured_project_id}/technical-parameter-runs",
        headers={"Idempotency-Key": "tech-param-unparsed"},
        json={"document_id": configured_document_id, "max_retries": 0},
    )
    assert unparsed_response.status_code == 400
    _error_payload_has_contract(unparsed_response, code="DOCUMENT_PARSE_REQUIRED")

    missing_run_response = client.get("/v1/technical-parameter-runs/run-missing")
    assert missing_run_response.status_code == 404
    _error_payload_has_contract(
        missing_run_response,
        code="TECHNICAL_PARAMETER_RUN_NOT_FOUND",
    )


def test_http_security_boundaries_and_stable_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    db_path = data_dir / "app.sqlite3"
    client = TestClient(_app(data_dir, scoring_service=_scoring_service(data_dir)))

    override_response = client.post(
        "/v1/projects",
        json={
            "name": "Public request body cannot override providers",
            "data_level": "PUBLIC",
            "deployment_mode": "PUBLIC_DEMO",
            "provider": "https://evil.example.test",
        },
    )
    assert override_response.status_code == 422
    _error_payload_has_contract(override_response, code="VALIDATION_ERROR")
    assert "evil.example.test" not in override_response.text

    denied_public_response = client.post(
        "/v1/projects",
        json={
            "name": "Internal data cannot stay public",
            "data_level": "INTERNAL",
            "deployment_mode": "PUBLIC_DEMO",
        },
    )
    assert denied_public_response.status_code == 403
    _error_payload_has_contract(denied_public_response, code="INTERNAL_DATA_REQUIRES_PRIVATE")

    private_project = _create_project(
        client,
        name="Private policy project",
        data_level="INTERNAL",
        deployment_mode="PRIVATE",
    )
    private_upload = _upload_document(
        client,
        project_id=private_project,
        filename="private.docx",
        paragraph="Private mode still receives an immutable policy context.",
        rows=[["Item", "Score"], ["Policy", "1"]],
    )
    assert private_upload["document"]["project_id"] == private_project

    context = (
        PolicyEngine()
        .build_execution_context(
            project_id=private_project,
            request_id="request-private",
            data_level=DataLevel.INTERNAL,
            requested_mode=DeploymentMode.PRIVATE,
        )
        .value
    )
    assert context is not None
    assert context.mode is DeploymentMode.PRIVATE
    assert context.network_egress_policy is NetworkEgressPolicy.INTERNAL_ONLY
    with pytest.raises(FrozenInstanceError):
        context.mode = DeploymentMode.PUBLIC_DEMO  # type: ignore[misc]

    public_project = _create_project(client, name="Error and deletion project")
    upload = _upload_document(
        client,
        project_id=public_project,
        filename="security.docx",
        paragraph="Security boundary source text must not appear in error responses.",
        rows=[["Item", "Score"], ["Security", "5"]],
    )
    document_id = cast(str, upload["document"]["document_id"])
    assert "storage_path" not in upload["document"]
    assert str(tmp_path) not in str(upload)

    unsupported_response = client.post(
        f"/v1/projects/{public_project}/documents",
        files={"file": ("body.txt", b"DO-NOT-LEAK-DOC-BODY", "text/plain")},
    )
    assert unsupported_response.status_code == 400
    _error_payload_has_contract(unsupported_response, code="UNSUPPORTED_FILE_TYPE")
    assert "DO-NOT-LEAK-DOC-BODY" not in unsupported_response.text
    assert str(tmp_path) not in unsupported_response.text

    scanned_upload_response = client.post(
        f"/v1/projects/{public_project}/documents",
        files={"file": ("scan.pdf", _scanned_pdf(), "application/pdf")},
    )
    assert scanned_upload_response.status_code == 200, _response_json(scanned_upload_response)
    scanned_document_id = cast(
        str, _response_json(scanned_upload_response)["document"]["document_id"]
    )
    scanned_parse_response = client.post(f"/v1/documents/{scanned_document_id}/parse")
    assert scanned_parse_response.status_code == 200, _response_json(scanned_parse_response)
    scanned_parse = _response_json(scanned_parse_response)
    assert scanned_parse["parse_task"]["status"] == "failed"
    assert scanned_parse["parse_task"]["error_type"] == "OCR_REQUIRED"
    assert scanned_parse["parsed_document"] is None
    assert str(tmp_path) not in scanned_parse_response.text

    oversized_response = client.post(
        f"/v1/projects/{public_project}/documents",
        files={
            "file": (
                "oversized.pdf",
                b"%PDF-" + (b"x" * (20 * 1024 * 1024)),
                "application/pdf",
            )
        },
    )
    assert oversized_response.status_code == 400
    _error_payload_has_contract(oversized_response, code="FILE_TOO_LARGE")

    blank_query_response = client.post(
        f"/v1/projects/{public_project}/search",
        json={"query": "   "},
    )
    assert blank_query_response.status_code == 422
    _error_payload_has_contract(blank_query_response, code="VALIDATION_ERROR")

    invalid_top_k_response = client.post(
        f"/v1/projects/{public_project}/search",
        json={"query": "Security", "top_k": 0},
    )
    assert invalid_top_k_response.status_code == 422
    _error_payload_has_contract(invalid_top_k_response, code="VALIDATION_ERROR")

    unparsed_search_response = client.post(
        f"/v1/projects/{public_project}/search",
        json={"query": "Security", "top_k": 5},
    )
    assert unparsed_search_response.status_code == 200
    assert _response_json(unparsed_search_response)["candidates"] == []

    _seed_completed_requirement_run(
        db_path=db_path,
        run_id="req-run-unparsed",
        project_id=public_project,
        document_id=document_id,
        block_id="missing-block",
        quote="Security boundary source text must not appear in error responses.",
    )
    unparsed_scoring_response = client.post(
        f"/v1/projects/{public_project}/scoring-runs",
        headers={"Idempotency-Key": "score-unparsed"},
        json={
            "requirement_run_id": "req-run-unparsed",
            "model_name": "score-model",
            "prompt_version": "score-v1",
            "max_retries": 0,
        },
    )
    assert unparsed_scoring_response.status_code == 400
    _error_payload_has_contract(unparsed_scoring_response, code="SCORING_REQUEST_INVALID")
    assert "success" not in unparsed_scoring_response.text.lower()

    missing_project_response = client.get("/v1/projects/project-missing")
    assert missing_project_response.status_code == 404
    _error_payload_has_contract(missing_project_response, code="PROJECT_NOT_FOUND")

    missing_document_response = client.get(
        "/v1/documents/document-missing/blocks",
        params={"project_id": public_project},
    )
    assert missing_document_response.status_code == 404
    _error_payload_has_contract(missing_document_response, code="DOCUMENT_NOT_FOUND")

    missing_scoring_response = client.get("/v1/scoring-runs/run-missing")
    assert missing_scoring_response.status_code == 404
    _error_payload_has_contract(missing_scoring_response, code="SCORING_RUN_NOT_FOUND")

    parse_response = _parse_document(client, document_id=document_id)
    block_id = cast(str, parse_response["parsed_document"]["blocks"][0]["block_id"])
    quote = "Security boundary source text must not appear in error responses."
    _seed_completed_requirement_run(
        db_path=db_path,
        run_id="req-run-failure",
        project_id=public_project,
        document_id=document_id,
        block_id=block_id,
        quote=quote,
    )

    def _failing_scoring_node(state: dict[str, object], **kwargs: object) -> dict[str, object]:
        raise RuntimeError("raw provider failure with prompt text and secret token")

    monkeypatch.setattr("workflow.extract_scoring_node", _failing_scoring_node)
    failed_scoring_response = client.post(
        f"/v1/projects/{public_project}/scoring-runs",
        headers={"Idempotency-Key": "score-failure"},
        json={
            "requirement_run_id": "req-run-failure",
            "model_name": "score-model",
            "prompt_version": "score-v1",
            "max_retries": 0,
        },
    )
    assert failed_scoring_response.status_code == 503
    _error_payload_has_contract(failed_scoring_response, code="SCORING_EXTRACTION_FAILED")
    assert "secret token" not in failed_scoring_response.text
    assert quote not in failed_scoring_response.text

    delete_response = client.delete(
        f"/v1/documents/{document_id}",
        params={"project_id": public_project},
    )
    assert delete_response.status_code == 200
    second_delete_response = client.delete(
        f"/v1/documents/{document_id}",
        params={"project_id": public_project},
    )
    assert second_delete_response.status_code == 404
    _error_payload_has_contract(second_delete_response, code="DOCUMENT_NOT_FOUND")

    assert (
        DocumentRepository(db_path).get_document(
            project_id=public_project,
            document_id=document_id,
        )
        is None
    )

    broken_client = TestClient(_app(tmp_path / "broken-data"))
    broken_project = _create_project(broken_client, name="Broken storage project")
    broken_app = cast(FastAPI, broken_client.app)
    broken_bundle = broken_app.state.bundle

    def _broken_list_blocks(**kwargs: object) -> object:
        raise sqlite3.OperationalError("sqlite traceback should not leak")

    monkeypatch.setattr(broken_bundle.document_repository, "list_blocks", _broken_list_blocks)
    db_error_response = broken_client.post(
        f"/v1/projects/{broken_project}/search",
        json={"query": "anything", "top_k": 1},
    )
    assert db_error_response.status_code == 503
    _error_payload_has_contract(db_error_response, code="RETRIEVAL_STORAGE_ERROR")
    assert "sqlite traceback" not in db_error_response.text
    assert "OperationalError" not in db_error_response.text


def test_get_missing_project_returns_404(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))

    response = client.get("/v1/projects/proj-missing")
    assert response.status_code == 404
    payload = _response_json(response)
    assert payload["code"] == "PROJECT_NOT_FOUND"
    assert payload["message"] == "project was not found"
