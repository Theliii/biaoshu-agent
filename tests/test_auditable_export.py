"""Integration boundaries for snapshot-based export runs."""

from __future__ import annotations

import hashlib
import sqlite3
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from docx import Document
from fastapi.testclient import TestClient

from api.main import create_app
from application import ArtifactScanResult, ArtifactScanStatus, ArtifactSecurityScanner
from application.docx_export_renderer import ReviewReportDocxRenderer
from application.export_service import _xlsx
from providers import FakeOCRProvider


class _ReturningArtifactScanner(ArtifactSecurityScanner):
    result: ArtifactScanResult

    def __init__(self, result: ArtifactScanResult) -> None:
        self.result = result

    def scan(self, *, artifact_id: str, content: bytes) -> ArtifactScanResult:
        del artifact_id, content
        return self.result


class _RaisingArtifactScanner(ArtifactSecurityScanner):
    def scan(self, *, artifact_id: str, content: bytes) -> ArtifactScanResult:
        del artifact_id, content
        raise RuntimeError(
            "scanner leaked /private/tmp/export.json "
            "bucket=bid-agent-artifacts key=exports/project/object raw=FOUND secret"
        )


def _create_project(client: TestClient) -> str:
    response = client.post(
        "/v1/projects",
        json={
            "name": "合成导出测试项目",
            "data_level": "PUBLIC",
            "deployment_mode": "PUBLIC_DEMO",
        },
    )
    assert response.status_code == 200
    return str(response.json()["project_id"])


def test_draft_export_is_idempotent_and_downloadable(tmp_path: Path) -> None:
    client = TestClient(create_app(data_dir=tmp_path, ocr_provider=FakeOCRProvider(responses=[])))
    project_id = _create_project(client)
    body = {"export_type": "PROJECT_JSON", "export_mode": "DRAFT"}
    headers = {"Idempotency-Key": "draft-json-1"}

    first = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json=body,
        headers=headers,
    )
    second = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json=body,
        headers=headers,
    )

    assert first.status_code == second.status_code == 200
    first_run = first.json()["export_run"]
    second_run = second.json()["export_run"]
    assert second_run == first_run
    assert "snapshot_json" not in first_run
    assert "idempotency_key" not in first_run

    artifact_id = first_run["artifact_id"]
    download = client.get(
        f"/v1/export-artifacts/{artifact_id}/download",
        params={"project_id": project_id},
    )
    assert download.status_code == 200
    assert hashlib.sha256(download.content).hexdigest() == first_run["sha256"]
    assert b'"export_mode": "DRAFT"' in download.content


def test_infected_artifact_fails_export_and_removes_stored_file(tmp_path: Path) -> None:
    scanner = _ReturningArtifactScanner(
        ArtifactScanResult(
            ArtifactScanStatus.INFECTED,
            "clamav",
            "clamd",
            "MALWARE_DETECTED",
        )
    )
    client = TestClient(
        create_app(
            data_dir=tmp_path,
            ocr_provider=FakeOCRProvider(responses=[]),
            artifact_scanner=scanner,
        )
    )
    project_id = _create_project(client)

    created = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "DRAFT"},
    )
    runs = client.get(f"/v1/projects/{project_id}/export-runs")
    project_export_root = tmp_path / "exports" / project_id

    assert created.status_code == 503
    assert created.json()["code"] == "EXPORT_SERVICE_UNAVAILABLE"
    assert "MALWARE_DETECTED" not in created.text
    assert runs.status_code == 200
    failed_run = runs.json()["export_runs"][0]
    assert failed_run["status"] == "FAILED"
    assert failed_run["safe_error_code"] == "EXPORT_SERVICE_UNAVAILABLE"
    assert failed_run["artifact_id"] is None
    assert failed_run["scan_error_code"] is None
    assert not project_export_root.exists() or not any(project_export_root.iterdir())


def test_scanner_exception_fails_export_without_leaking_details(tmp_path: Path) -> None:
    client = TestClient(
        create_app(
            data_dir=tmp_path,
            ocr_provider=FakeOCRProvider(responses=[]),
            artifact_scanner=_RaisingArtifactScanner(),
        )
    )
    project_id = _create_project(client)

    created = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "DRAFT"},
    )
    runs = client.get(f"/v1/projects/{project_id}/export-runs")
    combined_text = created.text + runs.text

    assert created.status_code == 503
    assert created.json()["code"] == "EXPORT_SERVICE_UNAVAILABLE"
    assert runs.status_code == 200
    assert runs.json()["export_runs"][0]["status"] == "FAILED"
    for leaked in (
        "Traceback",
        "/private/tmp/export.json",
        "bid-agent-artifacts",
        "exports/project/object",
        "raw=FOUND",
        "secret",
    ):
        assert leaked not in combined_text


def test_scanner_unavailable_fails_export_without_leaking_scanner_detail(
    tmp_path: Path,
) -> None:
    scanner = _ReturningArtifactScanner(
        ArtifactScanResult(
            ArtifactScanStatus.SCAN_UNAVAILABLE,
            "clamav",
            "clamd",
            "SCANNER_UNAVAILABLE",
        )
    )
    client = TestClient(
        create_app(
            data_dir=tmp_path,
            ocr_provider=FakeOCRProvider(responses=[]),
            artifact_scanner=scanner,
        )
    )
    project_id = _create_project(client)

    created = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "DRAFT"},
    )

    assert created.status_code == 503
    assert created.json()["code"] == "EXPORT_SERVICE_UNAVAILABLE"
    assert "SCANNER_UNAVAILABLE" not in created.text


def test_export_idempotency_key_rejects_different_parameters(tmp_path: Path) -> None:
    client = TestClient(create_app(data_dir=tmp_path, ocr_provider=FakeOCRProvider(responses=[])))
    project_id = _create_project(client)
    headers = {"Idempotency-Key": "same-key"}

    first = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "DRAFT"},
        headers=headers,
    )
    conflict = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "RESPONSE_MATRIX_XLSX", "export_mode": "DRAFT"},
        headers=headers,
    )

    assert first.status_code == 200
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "EXPORT_IDEMPOTENCY_CONFLICT"


def test_review_report_docx_is_valid_and_snapshot_only() -> None:
    snapshot: dict[str, Any] = {
        "schema_version": "1.0",
        "project_id": "project-test",
        "project_name": "合成项目/不安全名称",
        "export_mode": "DRAFT",
        "generated_at": "2026-08-28T00:00:00+00:00",
        "requested_by": "test-user",
        "requirement_items": [
            {
                "requirement_id": "req-1",
                "requirement_type": "TECHNICAL",
                "title": "技术响应",
                "mandatory": True,
                "parameter_name": "吞吐量",
                "operator": ">=",
                "expected_value": "100",
                "unit": "QPS",
                "evidence": [
                    {
                        "document_id": "doc-1",
                        "page_number": 2,
                        "block_id": "block-1",
                    }
                ],
            }
        ],
        "response_matrix_items": [
            {
                "matrix_item_id": "matrix-1",
                "requirement_id": "req-1",
                "response_text": "满足要求",
                "validation_status": "PASS",
                "review_status": "DRAFT",
                "reviewer_id": None,
                "evidence": [
                    {
                        "document_id": "doc-1",
                        "page_number": 2,
                        "block_id": "block-1",
                    }
                ],
                "rule_results": [
                    {
                        "rule_code": "RESPONSE_PRESENT",
                        "status": "PASS",
                        "message": "响应已填写",
                    }
                ],
            }
        ],
        "validation_results": [
            {
                "matrix_item_id": "matrix-1",
                "rule_code": "RESPONSE_PRESENT",
                "status": "PASS",
                "message": "响应已填写",
            }
        ],
        "review_history": {
            "matrix-1": [
                {
                    "previous_status": "DRAFT",
                    "new_status": "NEEDS_REVIEW",
                    "reviewer_id": "reviewer-1",
                    "review_comment": "请补充证据",
                    "request_id": "request-1",
                    "created_at": "2026-08-28T00:00:00+00:00",
                }
            ]
        },
        "source_documents": [{"document_id": "doc-1", "file_name": "evidence.docx"}],
    }

    content = ReviewReportDocxRenderer().render(snapshot)
    assert content[:2] == b"PK"
    document = Document(BytesIO(content))
    text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    text += "\n" + "\n".join(
        cell.text for table in document.tables for row in table.rows for cell in row.cells
    )
    assert "响应矩阵审核报告" in text
    assert "合成项目/不安全名称" in text
    assert "内部草稿，非投标承诺" in text
    assert "技术响应" in text
    assert "RESPONSE_PRESENT" in text
    assert "请补充证据" in text


def test_review_report_docx_export_run_supports_draft_and_final(tmp_path: Path) -> None:
    client = TestClient(create_app(data_dir=tmp_path, ocr_provider=FakeOCRProvider(responses=[])))
    project_id = _create_project(client)

    draft = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "REVIEW_REPORT_DOCX", "export_mode": "DRAFT"},
        headers={"Idempotency-Key": "docx-draft-1"},
    )
    final = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "REVIEW_REPORT_DOCX", "export_mode": "FINAL"},
        headers={"Idempotency-Key": "docx-final-1"},
    )

    assert draft.status_code == final.status_code == 200
    draft_run = draft.json()["export_run"]
    final_run = final.json()["export_run"]
    assert draft_run["status"] == final_run["status"] == "COMPLETED"
    assert draft_run["media_type"] == (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert draft_run["file_name"].endswith("-review-report-draft.docx")
    assert final_run["file_name"].endswith("-review-report-final.docx")
    downloaded = client.get(
        f"/v1/export-artifacts/{draft_run['artifact_id']}/download",
        params={"project_id": project_id},
    )
    assert downloaded.status_code == 200
    assert downloaded.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert "filename*=UTF-8''" in downloaded.headers["content-disposition"]
    assert hashlib.sha256(downloaded.content).hexdigest() == draft_run["sha256"]


def test_download_requires_clean_artifact_scan_status(tmp_path: Path) -> None:
    client = TestClient(create_app(data_dir=tmp_path, ocr_provider=FakeOCRProvider(responses=[])))
    project_id = _create_project(client)
    created = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "DRAFT"},
    )
    artifact_id = created.json()["export_run"]["artifact_id"]
    with sqlite3.connect(tmp_path / "app.sqlite3") as db:
        db.execute(
            "UPDATE export_artifacts SET scan_status='INFECTED', "
            "scan_error_code='MALWARE_DETECTED' WHERE artifact_id=?",
            (artifact_id,),
        )

    download = client.get(
        f"/v1/export-artifacts/{artifact_id}/download",
        params={"project_id": project_id},
    )

    assert download.status_code == 409
    assert download.json()["code"] == "EXPORT_ARTIFACT_SCAN_REQUIRED"
    assert "MALWARE_DETECTED" not in download.text


def test_xlsx_contains_required_sheets_and_escapes_formula_text() -> None:
    snapshot: dict[str, Any] = {
        "schema_version": "1.0",
        "project_id": "project-test",
        "project_name": "合成项目",
        "export_mode": "DRAFT",
        "generated_at": "2026-08-28T00:00:00+00:00",
        "requested_by": "test-user",
        "requirement_items": [
            {
                "requirement_id": "req-1",
                "requirement_type": "TECHNICAL",
                "title": "技术响应",
                "mandatory": True,
                "parameter_name": "吞吐量",
                "operator": ">=",
                "expected_value": "100",
                "unit": "QPS",
            }
        ],
        "response_matrix_items": [
            {
                "matrix_item_id": "matrix-1",
                "requirement_id": "req-1",
                "response_text": '=HYPERLINK("unsafe")',
                "validation_status": "PASS",
                "review_status": "DRAFT",
                "reviewer_id": None,
                "evidence": [],
                "rule_results": [],
            }
        ],
        "review_history": {"matrix-1": []},
    }

    with ZipFile(BytesIO(_xlsx(snapshot))) as workbook:
        workbook_xml = workbook.read("xl/workbook.xml").decode()
        matrix_xml = workbook.read("xl/worksheets/sheet2.xml").decode()
        assert all(
            sheet_name in workbook_xml
            for sheet_name in ("项目信息", "响应矩阵", "校验明细", "审核历史")
        )
        assert 'state="frozen"' in matrix_xml
        assert "<autoFilter " in matrix_xml
        assert "内部草稿，非投标承诺" in matrix_xml
        assert "'=HYPERLINK" in matrix_xml


def test_expired_artifact_is_reconciled_and_cannot_download(tmp_path: Path) -> None:
    client = TestClient(create_app(data_dir=tmp_path, ocr_provider=FakeOCRProvider(responses=[])))
    project_id = _create_project(client)
    created = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "DRAFT"},
    )
    artifact_id = created.json()["export_run"]["artifact_id"]
    with sqlite3.connect(tmp_path / "app.sqlite3") as db:
        db.execute(
            "UPDATE export_artifacts SET expires_at='2000-01-01T00:00:00+00:00' "
            "WHERE artifact_id=?",
            (artifact_id,),
        )

    reconciled = client.post(f"/v1/projects/{project_id}/export-artifacts:reconcile")
    download = client.get(
        f"/v1/export-artifacts/{artifact_id}/download",
        params={"project_id": project_id},
    )

    assert reconciled.status_code == 200
    assert reconciled.json()["expired"] == 1
    assert download.status_code == 409
    assert download.json()["code"] == "EXPORT_ARTIFACT_NOT_AVAILABLE"


def test_reconciliation_detects_missing_and_orphaned_files(tmp_path: Path) -> None:
    client = TestClient(create_app(data_dir=tmp_path, ocr_provider=FakeOCRProvider(responses=[])))
    project_id = _create_project(client)
    created = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "DRAFT"},
    )
    artifact_id = created.json()["export_run"]["artifact_id"]
    project_root = tmp_path / "exports" / project_id
    artifact_file = next(path for path in project_root.iterdir() if artifact_id in path.name)
    artifact_file.unlink()
    orphan = project_root / "orphan.json"
    orphan.write_bytes(b"orphan")

    reconciled = client.post(f"/v1/projects/{project_id}/export-artifacts:reconcile")

    assert reconciled.status_code == 200
    assert reconciled.json()["missing"] == 1
    assert reconciled.json()["orphaned"] == 1
    assert reconciled.json()["cleaned"] == 1
    assert not orphan.exists()


def test_hash_mismatch_and_storage_key_escape_are_rejected(tmp_path: Path) -> None:
    client = TestClient(create_app(data_dir=tmp_path, ocr_provider=FakeOCRProvider(responses=[])))
    project_id = _create_project(client)
    created = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "DRAFT"},
    )
    artifact_id = created.json()["export_run"]["artifact_id"]
    project_root = tmp_path / "exports" / project_id
    artifact_file = next(path for path in project_root.iterdir() if artifact_id in path.name)
    artifact_file.write_bytes(b"tampered")

    invalid = client.get(
        f"/v1/export-artifacts/{artifact_id}/download",
        params={"project_id": project_id},
    )
    assert invalid.status_code == 409
    assert invalid.json()["code"] == "EXPORT_ARTIFACT_INVALID"

    second = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "DRAFT"},
    )
    second_artifact = second.json()["export_run"]["artifact_id"]
    with sqlite3.connect(tmp_path / "app.sqlite3") as db:
        db.execute(
            "UPDATE export_artifacts SET storage_key='../../outside' WHERE artifact_id=?",
            (second_artifact,),
        )
    escaped = client.get(
        f"/v1/export-artifacts/{second_artifact}/download",
        params={"project_id": project_id},
    )
    assert escaped.status_code == 404
    assert "/private/" not in escaped.text
