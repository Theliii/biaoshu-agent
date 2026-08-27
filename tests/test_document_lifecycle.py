"""HTTP lifecycle tests: document deletion fan-out and OCR failure / retry recovery."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any, cast
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient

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
from providers import DeterministicScoringLLMProvider, FakeOCRProvider, ProviderRegistry

SCORED_PARAGRAPH = "评分项：开放接口能力 20 分，需提供接口清单与联调记录。"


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
    provider = DeterministicScoringLLMProvider()
    return ScoringExtractionService(
        document_repository=DocumentRepository(data_dir / "app.sqlite3"),
        provider_registry=ProviderRegistry(public_llm=provider),
        runtime_security_config=RuntimeSecurityConfig(
            mode=DeploymentMode.PUBLIC_DEMO,
            providers=(
                ProviderEndpointConfig(
                    kind=ProviderKind.LLM,
                    name=provider.provider_name,
                    endpoint=provider.endpoint,
                    deployment_scope=DeploymentScope.PRIVATE,
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                ),
            ),
            private_allowlist=NetworkAllowlist(),
            environment={},
        ),
    )


def _app(data_dir: Path) -> FastAPI:
    return create_app(
        data_dir=data_dir,
        ocr_provider=FakeOCRProvider(responses=[]),
        scoring_service=_scoring_service(data_dir),
    )


def _create_project(client: TestClient, *, name: str) -> str:
    response = client.post(
        "/v1/projects",
        json={"name": name, "data_level": "PUBLIC", "deployment_mode": "PUBLIC_DEMO"},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["project_id"])


def _upload(
    client: TestClient,
    *,
    project_id: str,
    filename: str,
    content: bytes,
    mime: str,
) -> str:
    response = client.post(
        f"/v1/projects/{project_id}/documents",
        files={"file": (filename, content, mime)},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["document"]["document_id"])


def _document_ids(client: TestClient, *, project_id: str) -> list[str]:
    response = client.get(f"/v1/projects/{project_id}/documents")
    assert response.status_code == 200, response.json()
    return [document["document_id"] for document in response.json()["documents"]]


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


def _error_contract(response: Any, *, code: str) -> None:
    payload = response.json()
    assert payload["code"] == code
    assert payload["message"]
    assert payload["request_id"]
    body = response.text
    for needle in ("storage_path", "Traceback", "/Users/", "/private/"):
        assert needle not in body


def test_document_delete_purges_associated_data_and_keeps_other_documents(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    db_path = data_dir / "app.sqlite3"
    client = TestClient(_app(data_dir))
    project_id = _create_project(client, name="Delete fan-out")

    target = _upload(
        client,
        project_id=project_id,
        filename="delete-target.docx",
        content=_simple_docx(SCORED_PARAGRAPH, [["项目", "分值"], ["开放接口能力", "20"]]),
        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    keeper = _upload(
        client,
        project_id=project_id,
        filename="delete-keeper.docx",
        content=_simple_docx("保留文档的独立条款。", [["项目", "分值"]]),
        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    parsed = client.post(f"/v1/documents/{target}/parse")
    assert parsed.status_code == 200, parsed.json()
    block_id = cast(str, parsed.json()["parsed_document"]["blocks"][0]["block_id"])
    assert client.post(f"/v1/documents/{keeper}/parse").status_code == 200

    _seed_completed_requirement_run(
        db_path=db_path,
        run_id="reqrun-delete",
        project_id=project_id,
        document_id=target,
        block_id=block_id,
        quote=SCORED_PARAGRAPH,
    )
    scoring = client.post(
        f"/v1/projects/{project_id}/scoring-runs",
        headers={"Idempotency-Key": "score-delete"},
        json={
            "requirement_run_id": "reqrun-delete",
            "model_name": "deterministic-scoring",
            "prompt_version": "2026-08-27",
            "max_retries": 0,
        },
    )
    assert scoring.status_code == 200, scoring.json()
    scoring_run_id = cast(str, scoring.json()["scoring_run_id"])

    search_before = client.post(
        f"/v1/projects/{project_id}/search",
        json={"query": "开放接口能力", "top_k": 5},
    )
    assert search_before.status_code == 200
    assert any(
        candidate["document_id"] == target for candidate in search_before.json()["candidates"]
    )

    deleted = client.delete(f"/v1/documents/{target}", params={"project_id": project_id})
    assert deleted.status_code == 200, deleted.json()
    assert deleted.json() == {
        "deleted": True,
        "document_id": target,
        "project_id": project_id,
    }

    # The document disappears from the project list while the sibling document stays.
    assert _document_ids(client, project_id=project_id) == [keeper]
    assert client.get(f"/v1/documents/{target}/blocks").status_code == 404
    assert client.get(f"/v1/documents/{target}/tables").status_code == 404
    assert client.get(f"/v1/documents/{keeper}/blocks").status_code == 200

    # Associated runs and retrieval data are purged with the document.
    scoring_after = client.get(
        f"/v1/scoring-runs/{scoring_run_id}",
        params={"project_id": project_id},
    )
    assert scoring_after.status_code == 404
    _error_contract(scoring_after, code="SCORING_RUN_NOT_FOUND")
    search_after = client.post(
        f"/v1/projects/{project_id}/search",
        json={"query": "开放接口能力", "top_k": 5},
    )
    assert search_after.status_code == 200
    assert all(
        candidate["document_id"] != target for candidate in search_after.json()["candidates"]
    )

    # A second delete is a structured 404 rather than a silent success.
    repeated = client.delete(f"/v1/documents/{target}", params={"project_id": project_id})
    assert repeated.status_code == 404
    _error_contract(repeated, code="DOCUMENT_NOT_FOUND")


def test_document_delete_is_project_scoped(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))
    project_a = _create_project(client, name="Delete scope A")
    project_b = _create_project(client, name="Delete scope B")
    document_a = _upload(
        client,
        project_id=project_a,
        filename="scope-a.docx",
        content=_simple_docx("项目 A 的条款。", [["项目", "分值"]]),
        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )

    cross_delete = client.delete(f"/v1/documents/{document_a}", params={"project_id": project_b})
    assert cross_delete.status_code == 404
    _error_contract(cross_delete, code="DOCUMENT_NOT_FOUND")
    cross_read = client.get(f"/v1/documents/{document_a}/blocks", params={"project_id": project_b})
    assert cross_read.status_code == 404

    # The unauthorized delete attempt must not have removed anything.
    assert _document_ids(client, project_id=project_a) == [document_a]
    assert _document_ids(client, project_id=project_b) == []

    unknown = client.delete("/v1/documents/doc_missing", params={"project_id": project_a})
    assert unknown.status_code == 404
    _error_contract(unknown, code="DOCUMENT_NOT_FOUND")


def test_document_delete_removes_the_ocr_task(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))
    project_id = _create_project(client, name="Delete with ocr task")
    document_id = _upload(
        client,
        project_id=project_id,
        filename="delete-scan.pdf",
        content=_scanned_pdf(),
        mime="application/pdf",
    )
    parsed = client.post(f"/v1/documents/{document_id}/parse")
    assert parsed.status_code == 200, parsed.json()
    assert parsed.json()["parse_task"]["error_type"] == "OCR_REQUIRED"
    created = client.post(
        f"/v1/documents/{document_id}/ocr-tasks",
        headers={"Idempotency-Key": "ocr-delete-key"},
    )
    assert created.status_code == 200, created.json()
    task_id = cast(str, created.json()["ocr_task"]["task_id"])
    assert client.get(f"/v1/ocr-tasks/{task_id}").status_code == 200

    deleted = client.delete(f"/v1/documents/{document_id}", params={"project_id": project_id})
    assert deleted.status_code == 200, deleted.json()

    # ocr_tasks cascades from parse_tasks, which document deletion removes.
    task_after = client.get(f"/v1/ocr-tasks/{task_id}")
    assert task_after.status_code == 404
    _error_contract(task_after, code="OCR_TASK_NOT_FOUND")


def _ocr_required_document(client: TestClient, *, project_id: str, filename: str) -> str:
    document_id = _upload(
        client,
        project_id=project_id,
        filename=filename,
        content=_scanned_pdf(),
        mime="application/pdf",
    )
    parsed = client.post(f"/v1/documents/{document_id}/parse")
    assert parsed.status_code == 200, parsed.json()
    assert parsed.json()["parse_task"]["error_type"] == "OCR_REQUIRED"
    assert parsed.json()["document"]["status"] == "ocr_required"
    return document_id


def _create_ocr_task(client: TestClient, *, document_id: str, key: str) -> str:
    created = client.post(
        f"/v1/documents/{document_id}/ocr-tasks",
        headers={"Idempotency-Key": key},
    )
    assert created.status_code == 200, created.json()
    return cast(str, created.json()["ocr_task"]["task_id"])


def _fail_ocr_task(client: TestClient, *, task_id: str, retryable: bool = True) -> Any:
    return client.post(
        f"/v1/ocr-tasks/{task_id}:fail",
        json={
            "error_code": "OCR_PROVIDER_UNAVAILABLE",
            "error_message": "ocr provider is unavailable",
            "retryable": retryable,
        },
    )


def test_ocr_failure_persists_the_error_and_retry_recovers_the_document(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))
    project_id = _create_project(client, name="OCR retry recovery")
    document_id = _ocr_required_document(client, project_id=project_id, filename="retry.pdf")
    task_id = _create_ocr_task(client, document_id=document_id, key="ocr-retry-key")

    started = client.post(f"/v1/ocr-tasks/{task_id}:start")
    assert started.status_code == 200, started.json()
    assert started.json()["ocr_task"]["status"] == "running"

    failed = _fail_ocr_task(client, task_id=task_id)
    assert failed.status_code == 200, failed.json()
    failed_task = failed.json()["ocr_task"]
    assert failed_task["status"] == "failed"
    assert failed_task["error_code"] == "OCR_PROVIDER_UNAVAILABLE"
    assert failed_task["retryable"] is True
    for leaked in ("storage_path", "lease_owner", "execution_context_json"):
        assert leaked not in failed_task

    # A refresh must return the same persisted failure instead of an in-memory value.
    reloaded = client.get(f"/v1/ocr-tasks/{task_id}")
    assert reloaded.status_code == 200
    assert reloaded.json()["ocr_task"]["status"] == "failed"
    assert reloaded.json()["ocr_task"]["error_code"] == "OCR_PROVIDER_UNAVAILABLE"

    retried = client.post(f"/v1/ocr-tasks/{task_id}:retry")
    assert retried.status_code == 200, retried.json()
    assert retried.json()["ocr_task"]["status"] == "pending"
    assert retried.json()["document"]["status"] == "ocr_pending"

    restarted = client.post(f"/v1/ocr-tasks/{task_id}:start")
    assert restarted.status_code == 200, restarted.json()
    assert restarted.json()["ocr_task"]["status"] == "running"

    completed = client.post(
        f"/v1/ocr-tasks/{task_id}:complete",
        json={"pages": [{"page_number": 1, "text": "OCR recovered tender clause"}]},
    )
    assert completed.status_code == 200, completed.json()
    assert completed.json()["ocr_task"]["status"] == "succeeded"
    assert completed.json()["document"]["status"] == "parsed"
    assert completed.json()["ocr_task"]["error_code"] is None

    search = client.post(
        f"/v1/projects/{project_id}/search",
        json={"query": "recovered", "top_k": 5},
    )
    assert search.status_code == 200
    assert [candidate["document_id"] for candidate in search.json()["candidates"]] == [document_id]


def test_repeated_ocr_failure_and_retry_do_not_duplicate_or_overwrite(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))
    project_id = _create_project(client, name="OCR retry idempotency")
    document_id = _ocr_required_document(client, project_id=project_id, filename="retry-dup.pdf")
    task_id = _create_ocr_task(client, document_id=document_id, key="ocr-dup-key")

    # Creating another task for the same document reuses the active one.
    assert _create_ocr_task(client, document_id=document_id, key="ocr-dup-key-2") == task_id

    first_fail = _fail_ocr_task(client, task_id=task_id)
    assert first_fail.status_code == 200, first_fail.json()
    repeated_fail = _fail_ocr_task(client, task_id=task_id)
    assert repeated_fail.status_code == 200, repeated_fail.json()
    assert repeated_fail.json()["ocr_task"]["status"] == "failed"
    assert (
        repeated_fail.json()["ocr_task"]["attempt_count"]
        == (first_fail.json()["ocr_task"]["attempt_count"])
    )

    first_retry = client.post(f"/v1/ocr-tasks/{task_id}:retry")
    assert first_retry.status_code == 200, first_retry.json()
    assert first_retry.json()["ocr_task"]["status"] == "pending"

    # Retrying a task that is already pending is rejected with a structured error.
    repeated_retry = client.post(f"/v1/ocr-tasks/{task_id}:retry")
    assert repeated_retry.status_code == 400
    _error_contract(repeated_retry, code="VALIDATION_ERROR")

    # A second failure and retry keep working on the same task id.
    assert _fail_ocr_task(client, task_id=task_id).status_code == 200
    second_retry = client.post(f"/v1/ocr-tasks/{task_id}:retry")
    assert second_retry.status_code == 200, second_retry.json()
    assert second_retry.json()["ocr_task"]["task_id"] == task_id

    completed = client.post(
        f"/v1/ocr-tasks/{task_id}:complete",
        json={"pages": [{"page_number": 1, "text": "OCR final tender clause"}]},
    )
    assert completed.status_code == 200, completed.json()
    assert completed.json()["ocr_task"]["status"] == "succeeded"

    # A succeeded task must not be failed or retried back over a valid result.
    fail_after_success = _fail_ocr_task(client, task_id=task_id)
    assert fail_after_success.status_code == 400
    _error_contract(fail_after_success, code="VALIDATION_ERROR")
    retry_after_success = client.post(f"/v1/ocr-tasks/{task_id}:retry")
    assert retry_after_success.status_code == 400
    _error_contract(retry_after_success, code="VALIDATION_ERROR")
    assert client.get(f"/v1/ocr-tasks/{task_id}").json()["ocr_task"]["status"] == "succeeded"


def test_non_retryable_failure_and_cross_project_ocr_access_are_rejected(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))
    project_a = _create_project(client, name="OCR isolation A")
    project_b = _create_project(client, name="OCR isolation B")
    document_id = _ocr_required_document(client, project_id=project_a, filename="isolated.pdf")
    task_id = _create_ocr_task(client, document_id=document_id, key="ocr-isolation-key")

    cross_fail = client.post(
        f"/v1/ocr-tasks/{task_id}:fail",
        params={"project_id": project_b},
        json={
            "error_code": "OCR_PROVIDER_UNAVAILABLE",
            "error_message": "ocr provider is unavailable",
            "retryable": True,
        },
    )
    assert cross_fail.status_code == 404
    _error_contract(cross_fail, code="OCR_TASK_NOT_FOUND")
    cross_read = client.get(f"/v1/ocr-tasks/{task_id}", params={"project_id": project_b})
    assert cross_read.status_code == 404
    _error_contract(cross_read, code="OCR_TASK_NOT_FOUND")

    non_retryable = _fail_ocr_task(client, task_id=task_id, retryable=False)
    assert non_retryable.status_code == 200, non_retryable.json()
    assert non_retryable.json()["ocr_task"]["retryable"] is False

    blocked_retry = client.post(f"/v1/ocr-tasks/{task_id}:retry")
    assert blocked_retry.status_code == 400
    _error_contract(blocked_retry, code="VALIDATION_ERROR")
    assert client.get(f"/v1/ocr-tasks/{task_id}").json()["ocr_task"]["status"] == "failed"

    cross_retry = client.post(f"/v1/ocr-tasks/{task_id}:retry", params={"project_id": project_b})
    assert cross_retry.status_code == 404
    _error_contract(cross_retry, code="OCR_TASK_NOT_FOUND")


def test_reupload_after_delete_creates_a_usable_document(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))
    project_id = _create_project(client, name="Re-upload after delete")
    content = _simple_docx(SCORED_PARAGRAPH, [["项目", "分值"], ["开放接口能力", "20"]])
    mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

    first = _upload(
        client, project_id=project_id, filename="cycle.docx", content=content, mime=mime
    )
    assert client.post(f"/v1/documents/{first}/parse").status_code == 200
    deleted = client.delete(f"/v1/documents/{first}", params={"project_id": project_id})
    assert deleted.status_code == 200, deleted.json()
    assert _document_ids(client, project_id=project_id) == []

    again = client.post(
        f"/v1/projects/{project_id}/documents",
        files={"file": ("cycle.docx", content, mime)},
    )
    assert again.status_code == 200, again.text
    revived = again.json()["document"]
    assert revived["document_id"] == first
    assert revived["status"] == "uploaded"
    assert revived["page_count"] == 0
    assert _document_ids(client, project_id=project_id) == [first]

    reparsed = client.post(f"/v1/documents/{first}/parse")
    assert reparsed.status_code == 200, reparsed.json()
    blocks = client.get(f"/v1/documents/{first}/blocks", params={"project_id": project_id})
    assert blocks.status_code == 200, blocks.json()
    assert blocks.json()["blocks"]


def test_the_same_file_can_be_uploaded_into_two_projects(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))
    project_a = _create_project(client, name="Shared fixture A")
    project_b = _create_project(client, name="Shared fixture B")
    content = _simple_docx("两个项目共用的合成条款。", [["项目", "分值"]])
    mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

    in_a = _upload(client, project_id=project_a, filename="shared.docx", content=content, mime=mime)
    in_b = _upload(client, project_id=project_b, filename="shared.docx", content=content, mime=mime)
    assert in_a != in_b
    assert _document_ids(client, project_id=project_a) == [in_a]
    assert _document_ids(client, project_id=project_b) == [in_b]

    # Re-uploading identical bytes stays idempotent inside a single project.
    repeat = _upload(
        client, project_id=project_a, filename="shared.docx", content=content, mime=mime
    )
    assert repeat == in_a

    assert client.post(f"/v1/documents/{in_a}/parse").status_code == 200
    assert client.post(f"/v1/documents/{in_b}/parse").status_code == 200
    removed = client.delete(f"/v1/documents/{in_a}", params={"project_id": project_a})
    assert removed.status_code == 200, removed.json()
    assert _document_ids(client, project_id=project_b) == [in_b]
    surviving = client.get(f"/v1/documents/{in_b}/blocks", params={"project_id": project_b})
    assert surviving.status_code == 200, surviving.json()
    assert surviving.json()["blocks"]
