from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from application import OcrTaskWorker, OcrWorkerConfig
from domain import ExecutionContext, execution_context_from_json
from domain.document import (
    OcrPageText,
    OcrRecognitionResult,
    OcrTaskStatus,
    ParsedDocumentBlock,
)
from providers import OCRProvider


def _response_json(response: Any) -> dict[str, Any]:
    return cast(dict[str, Any], response.json())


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


@dataclass(slots=True)
class _SuccessfulOCRProvider:
    result: OcrRecognitionResult
    provider_name: str = "fake-ocr"
    provider_version: str = "test-only"
    endpoint: str = "local://fake-ocr"
    requests: list[tuple[Any, ExecutionContext]] = field(default_factory=list)

    def recognize(
        self,
        *,
        request: Any,
        execution_context: ExecutionContext,
    ) -> OcrRecognitionResult:
        self.requests.append((request, execution_context))
        return self.result


@dataclass(slots=True)
class _FailingOCRProvider:
    error: Exception
    provider_name: str = "fake-ocr"
    provider_version: str = "test-only"
    endpoint: str = "local://fake-ocr"
    requests: list[tuple[Any, ExecutionContext]] = field(default_factory=list)

    def recognize(
        self,
        *,
        request: Any,
        execution_context: ExecutionContext,
    ) -> OcrRecognitionResult:
        self.requests.append((request, execution_context))
        raise self.error


def _ocr_result(
    *,
    document_id: str,
    task_id: str,
    block_text: str,
    block_id: str,
) -> OcrRecognitionResult:
    return OcrRecognitionResult(
        document_id=document_id,
        pages=[OcrPageText(page_number=1, text=block_text)],
        blocks=[
            ParsedDocumentBlock(
                document_id=document_id,
                page_number=1,
                block_id=block_id,
                block_type="ocr_text",
                text=block_text,
                bounding_box=None,
                parser_name="fake-ocr",
                parser_version="test-only",
                metadata={"source": "worker", "ocr_task_id": task_id},
            )
        ],
        provider_name="fake-ocr",
        provider_version="test-only",
        request_id="ocr-request",
    )


def _create_project(client: TestClient, *, name: str) -> str:
    response = client.post(
        "/v1/projects",
        json={
            "name": name,
            "data_level": "PUBLIC",
            "deployment_mode": "PUBLIC_DEMO",
        },
    )
    assert response.status_code == 200, _response_json(response)
    return cast(str, _response_json(response)["project_id"])


def _upload_and_prepare_ocr_task(client: TestClient, *, project_id: str) -> tuple[str, str]:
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

    create_response = client.post(
        f"/v1/documents/{document_id}/ocr-tasks",
        headers={"Idempotency-Key": "ocr-worker-key"},
    )
    assert create_response.status_code == 200, _response_json(create_response)
    task_id = cast(str, _response_json(create_response)["ocr_task"]["task_id"])
    return document_id, task_id


def _build_worker(
    *,
    app: Any,
    provider: OCRProvider,
    poll_interval_seconds: float = 0.01,
) -> OcrTaskWorker:
    bundle = cast(Any, app.state.bundle)
    return OcrTaskWorker(
        document_repository=bundle.document_repository,
        project_repository=bundle.project_repository,
        policy_engine=bundle.policy_engine,
        document_service_config=bundle.document_service_config,
        document_parser=bundle.document_parser,
        ocr_provider=provider,
        config=OcrWorkerConfig(
            poll_interval_seconds=poll_interval_seconds,
            lease_seconds=1,
            max_attempts=3,
        ),
    )


def test_worker_config_rejects_too_short_lease() -> None:
    with pytest.raises(
        ValueError,
        match="lease_seconds must be greater than poll_interval_seconds",
    ):
        OcrWorkerConfig(poll_interval_seconds=2.0, lease_seconds=2)


def test_worker_lifecycle_logs_start_and_stop(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = create_app(
        data_dir=tmp_path / "data",
        ocr_provider=_SuccessfulOCRProvider(
            result=_ocr_result(
                document_id="placeholder",
                task_id="placeholder",
                block_text="Lifecycle OCR text",
                block_id="lifecycle-block",
            )
        ),
        enable_ocr_worker=True,
        ocr_worker_poll_interval_seconds=0.01,
    )
    caplog.set_level(logging.INFO, logger="application.ocr_worker")

    with TestClient(app):
        worker = cast(Any, app.state.ocr_worker)
        assert worker is not None

    events = [getattr(record, "event", None) for record in caplog.records]
    assert "worker_started" in events
    assert "worker_stopped" in events
    assert "Lifecycle OCR text" not in caplog.text


def test_worker_runtime_status_reflects_lifecycle(
    tmp_path: Path,
) -> None:
    app = create_app(
        data_dir=tmp_path / "status",
        ocr_provider=_SuccessfulOCRProvider(
            result=_ocr_result(
                document_id="placeholder",
                task_id="placeholder",
                block_text="Status OCR text",
                block_id="status-block",
            )
        ),
        enable_ocr_worker=True,
        ocr_worker_poll_interval_seconds=0.01,
    )

    with TestClient(app):
        worker = cast(Any, app.state.ocr_worker)
        assert worker is not None
        status = worker.runtime_status()
        assert status.worker_id == worker.worker_id
        assert status.running
        assert status.thread_alive
        assert not status.stop_requested
        assert status.last_error_type is None


def test_worker_recovers_expired_running_task_from_persisted_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _SuccessfulOCRProvider(
        result=_ocr_result(
            document_id="placeholder",
            task_id="placeholder",
            block_text="Recovered OCR text",
            block_id="worker-block",
        )
    )
    app = create_app(data_dir=tmp_path / "data", ocr_provider=provider)

    with TestClient(app) as client:
        project_id = _create_project(client, name="Worker recovery project")
        document_id, task_id = _upload_and_prepare_ocr_task(client, project_id=project_id)

    bundle = cast(Any, app.state.bundle)
    assert bundle.document_repository.claim_ocr_task_running(
        project_id=project_id,
        task_id=task_id,
        lease_owner="owner-stale",
        lease_seconds=0,
    )

    task_before = bundle.document_repository.get_ocr_task(project_id=project_id, task_id=task_id)
    assert task_before is not None
    assert task_before.execution_context_json is not None
    persisted_context = execution_context_from_json(task_before.execution_context_json)
    provider.result = _ocr_result(
        document_id=document_id,
        task_id=task_id,
        block_text="Recovered OCR text",
        block_id="worker-block",
    )

    worker = _build_worker(app=app, provider=provider)

    def _unexpected_fallback(*args: object, **kwargs: object) -> object:
        raise AssertionError("worker should reuse the persisted execution context")

    monkeypatch.setattr(worker.policy_engine, "build_execution_context", _unexpected_fallback)

    processed = worker.run_once()

    assert processed == 1
    assert len(provider.requests) == 1
    assert provider.requests[0][1] == persisted_context

    task_after = bundle.document_repository.get_ocr_task(project_id=project_id, task_id=task_id)
    assert task_after is not None
    assert task_after.status is OcrTaskStatus.SUCCEEDED
    assert task_after.attempt_count == 2
    assert task_after.lease_owner is None

    blocks = bundle.document_repository.list_blocks(
        project_id=project_id,
        document_id=document_id,
    )
    assert len(blocks) == 1
    assert blocks[0].text == "Recovered OCR text"


def test_worker_failure_logs_do_not_leak_sensitive_text(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = _FailingOCRProvider(
        error=RuntimeError(
            "raw provider failure with secret token and /Users/lixinyang/Documents/private.pdf"
        )
    )
    app = create_app(data_dir=tmp_path / "data", ocr_provider=provider)

    with TestClient(app) as client:
        project_id = _create_project(client, name="Worker logging project")
        document_id, task_id = _upload_and_prepare_ocr_task(client, project_id=project_id)

    bundle = cast(Any, app.state.bundle)
    assert bundle.document_repository.claim_ocr_task_running(
        project_id=project_id,
        task_id=task_id,
        lease_owner="owner-stale",
        lease_seconds=0,
    )

    worker = _build_worker(app=app, provider=provider)
    caplog.set_level(logging.ERROR, logger="application.ocr_worker")

    processed = worker.run_once()

    assert processed == 0
    assert provider.requests

    task_after = bundle.document_repository.get_ocr_task(project_id=project_id, task_id=task_id)
    assert task_after is not None
    assert task_after.status is OcrTaskStatus.RUNNING
    assert task_after.lease_owner == worker.worker_id

    records = [
        record
        for record in caplog.records
        if getattr(record, "task_id", None) == task_id and getattr(record, "worker_id", None)
    ]
    assert records
    assert all(record.exc_text is None for record in records)
    assert any(getattr(record, "event", None) == "worker_error" for record in records)
    assert all("raw provider failure" not in record.getMessage() for record in records)
    assert "raw provider failure" not in caplog.text
    assert "secret token" not in caplog.text
    assert "/Users/lixinyang/Documents/private.pdf" not in caplog.text
    assert "Traceback" not in caplog.text
