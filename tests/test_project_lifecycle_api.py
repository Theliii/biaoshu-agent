"""HTTP tests for project level deletion and the project export download."""

from __future__ import annotations

import json
import sqlite3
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
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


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


def _app(data_dir: Path) -> FastAPI:
    provider = DeterministicScoringLLMProvider()
    scoring_service = ScoringExtractionService(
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
    return create_app(
        data_dir=data_dir,
        ocr_provider=FakeOCRProvider(responses=[]),
        scoring_service=scoring_service,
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


def _error_contract(response: Any, *, code: str) -> None:
    payload = response.json()
    assert payload["code"] == code
    assert payload["message"]
    assert payload["request_id"]
    for needle in ("storage_path", "Traceback", "/Users/", "/private/"):
        assert needle not in response.text


def _row_counts(db_path: Path, project_id: str) -> dict[str, int]:
    scoped = {
        "documents": "SELECT COUNT(*) FROM documents WHERE project_id = ?",
        "parse_tasks": "SELECT COUNT(*) FROM parse_tasks WHERE project_id = ?",
        "ocr_tasks": "SELECT COUNT(*) FROM ocr_tasks WHERE project_id = ?",
        "requirement_runs": "SELECT COUNT(*) FROM requirement_runs WHERE project_id = ?",
        "scoring_runs": "SELECT COUNT(*) FROM scoring_runs WHERE project_id = ?",
        "technical_parameter_runs": (
            "SELECT COUNT(*) FROM technical_parameter_runs WHERE project_id = ?"
        ),
        "analysis_runs": "SELECT COUNT(*) FROM analysis_runs WHERE project_id = ?",
        "requirement_items": "SELECT COUNT(*) FROM requirement_items WHERE project_id = ?",
        "technical_parameter_items": (
            "SELECT COUNT(*) FROM technical_parameter_items WHERE project_id = ?"
        ),
        "response_matrix_items": (
            "SELECT COUNT(*) FROM response_matrix_items WHERE project_id = ?"
        ),
        "response_matrix_reviews": (
            "SELECT COUNT(*) FROM response_matrix_reviews WHERE project_id = ?"
        ),
        "review_agent_runs": ("SELECT COUNT(*) FROM review_agent_runs WHERE project_id = ?"),
        "review_suggestions": ("SELECT COUNT(*) FROM review_suggestions WHERE project_id = ?"),
        "blocks": (
            "SELECT COUNT(*) FROM document_blocks WHERE document_id IN "
            "(SELECT document_id FROM documents WHERE project_id = ?)"
        ),
        "tables": (
            "SELECT COUNT(*) FROM document_tables WHERE document_id IN "
            "(SELECT document_id FROM documents WHERE project_id = ?)"
        ),
        "projects": "SELECT COUNT(*) FROM projects WHERE project_id = ?",
    }
    connection = sqlite3.connect(db_path)
    try:
        return {
            name: cast(int, connection.execute(sql, (project_id,)).fetchone()[0])
            for name, sql in scoped.items()
        }
    finally:
        connection.close()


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


def _seed_project_with_data(client: TestClient, *, data_dir: Path, name: str) -> dict[str, str]:
    """Build a project that owns a parsed document, an OCR task and a scoring run."""
    db_path = data_dir / "app.sqlite3"
    project_id = _create_project(client, name=name)
    document_id = _upload(
        client,
        project_id=project_id,
        filename="tender.docx",
        content=_simple_docx(SCORED_PARAGRAPH, [["项目", "分值"], ["开放接口能力", "20"]]),
        mime=DOCX_MIME,
    )
    parsed = client.post(f"/v1/documents/{document_id}/parse")
    assert parsed.status_code == 200, parsed.json()
    block_id = cast(str, parsed.json()["parsed_document"]["blocks"][0]["block_id"])

    scanned_id = _upload(
        client,
        project_id=project_id,
        filename="scanned.pdf",
        content=_scanned_pdf(),
        mime="application/pdf",
    )
    scanned_parse = client.post(f"/v1/documents/{scanned_id}/parse")
    assert scanned_parse.status_code == 200, scanned_parse.json()
    assert scanned_parse.json()["parse_task"]["error_type"] == "OCR_REQUIRED"
    ocr_created = client.post(
        f"/v1/documents/{scanned_id}/ocr-tasks",
        headers={"Idempotency-Key": f"{name}:ocr"},
    )
    assert ocr_created.status_code == 200, ocr_created.json()
    ocr_task_id = cast(str, ocr_created.json()["ocr_task"]["task_id"])

    run_id = f"reqrun-{project_id}"
    _seed_completed_requirement_run(
        db_path=db_path,
        run_id=run_id,
        project_id=project_id,
        document_id=document_id,
        block_id=block_id,
        quote=SCORED_PARAGRAPH,
    )
    scoring = client.post(
        f"/v1/projects/{project_id}/scoring-runs",
        headers={"Idempotency-Key": f"{name}:score"},
        json={
            "requirement_run_id": run_id,
            "model_name": "deterministic-scoring",
            "prompt_version": "2026-08-27",
            "max_retries": 0,
        },
    )
    assert scoring.status_code == 200, scoring.json()
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO analysis_runs(
                run_id,
                document_id,
                project_id,
                operation_name,
                idempotency_key,
                request_fingerprint,
                status,
                stages_json,
                result_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"analysis-{project_id}",
                document_id,
                project_id,
                "run_project_analysis",
                f"{name}:analysis",
                f"{name}:analysis:fingerprint",
                "completed",
                json.dumps(
                    [
                        {
                            "stage": "REQUIREMENT_EXTRACTION",
                            "status": "SUCCEEDED",
                            "requirement_run_id": run_id,
                        }
                    ],
                    sort_keys=True,
                ),
                json.dumps({"status": "completed"}, sort_keys=True),
            ),
        )
    return {
        "project_id": project_id,
        "document_id": document_id,
        "scanned_id": scanned_id,
        "ocr_task_id": ocr_task_id,
        "requirement_run_id": run_id,
        "scoring_run_id": cast(str, scoring.json()["scoring_run_id"]),
        "block_id": block_id,
    }


def _export(client: TestClient, project_id: str) -> Any:
    response = client.get(f"/v1/projects/{project_id}/export")
    assert response.status_code == 200, response.text
    return response


def test_project_delete_purges_every_associated_row_and_the_originals(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    db_path = data_dir / "app.sqlite3"
    client = TestClient(_app(data_dir))
    seeded = _seed_project_with_data(client, data_dir=data_dir, name="Purge target")
    project_id = seeded["project_id"]

    before = _row_counts(db_path, project_id)
    assert before["projects"] == 1
    assert before["documents"] == 2
    assert before["blocks"] > 0
    assert before["tables"] > 0
    assert before["ocr_tasks"] == 1
    assert before["scoring_runs"] == 1
    assert before["analysis_runs"] == 1
    storage_dir = data_dir / "documents" / project_id
    assert storage_dir.is_dir()

    deleted = client.delete(f"/v1/projects/{project_id}")
    assert deleted.status_code == 200, deleted.json()
    payload = deleted.json()
    assert payload["deleted"] is True
    assert payload["project_id"] == project_id
    assert payload["purged"] == {
        "documents": before["documents"],
        "blocks": before["blocks"],
        "tables": before["tables"],
        "parse_tasks": before["parse_tasks"],
        "ocr_tasks": before["ocr_tasks"],
        "requirement_runs": before["requirement_runs"],
        "scoring_runs": before["scoring_runs"],
        "technical_parameter_runs": before["technical_parameter_runs"],
        "analysis_runs": before["analysis_runs"],
        "requirement_items": before["requirement_items"],
        "technical_parameter_items": before["technical_parameter_items"],
        "response_matrix_items": before["response_matrix_items"],
        "response_matrix_reviews": before["response_matrix_reviews"],
        "review_agent_runs": before["review_agent_runs"],
        "review_suggestions": before["review_suggestions"],
    }

    # Nothing survives in the database and the originals are gone from disk.
    assert _row_counts(db_path, project_id) == dict.fromkeys(before, 0)
    assert not storage_dir.exists()

    # Every project scoped read now resolves to a structured 404.
    project_after = client.get(f"/v1/projects/{project_id}")
    assert project_after.status_code == 404
    _error_contract(project_after, code="PROJECT_NOT_FOUND")
    assert client.get(f"/v1/projects/{project_id}/documents").status_code == 404
    blocks_after = client.get(
        f"/v1/documents/{seeded['document_id']}/blocks",
        params={"project_id": project_id},
    )
    assert blocks_after.status_code == 404
    scoring_after = client.get(
        f"/v1/scoring-runs/{seeded['scoring_run_id']}",
        params={"project_id": project_id},
    )
    assert scoring_after.status_code == 404

    # The delete audit survives the purge and carries what was removed.
    audit = client.get(f"/v1/projects/{project_id}/audit-events")
    assert audit.status_code == 200, audit.json()
    events = [event for event in audit.json()["events"] if event["action"] == "PROJECT_DELETE"]
    assert len(events) == 1
    assert events[0]["result"] == "SUCCEEDED"
    assert events[0]["detail"]["purged_documents"] == before["documents"]
    assert events[0]["detail"]["purged_blocks"] == before["blocks"]
    assert events[0]["detail"]["purged_scoring_runs"] == before["scoring_runs"]
    for needle in ("storage_path", "Traceback", "/Users/", "/private/", SCORED_PARAGRAPH):
        assert needle not in audit.text
    ocr_after = client.get(f"/v1/ocr-tasks/{seeded['ocr_task_id']}")
    assert ocr_after.status_code == 404
    assert project_id not in [
        project["project_id"] for project in client.get("/v1/projects").json()["projects"]
    ]

    repeated = client.delete(f"/v1/projects/{project_id}")
    assert repeated.status_code == 404
    _error_contract(repeated, code="PROJECT_NOT_FOUND")


def test_project_delete_is_scoped_to_one_project(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    db_path = data_dir / "app.sqlite3"
    client = TestClient(_app(data_dir))
    first = _seed_project_with_data(client, data_dir=data_dir, name="Scoped A")
    second = _seed_project_with_data(client, data_dir=data_dir, name="Scoped B")

    assert client.delete(f"/v1/projects/{first['project_id']}").status_code == 200

    survivor = _row_counts(db_path, second["project_id"])
    assert survivor["projects"] == 1
    assert survivor["documents"] == 2
    assert survivor["blocks"] > 0
    assert survivor["scoring_runs"] == 1
    assert (data_dir / "documents" / second["project_id"]).is_dir()
    assert client.get(f"/v1/projects/{second['project_id']}").status_code == 200
    blocks = client.get(
        f"/v1/documents/{second['document_id']}/blocks",
        params={"project_id": second["project_id"]},
    )
    assert blocks.status_code == 200, blocks.json()

    unknown = client.delete("/v1/projects/proj-missing")
    assert unknown.status_code == 404
    _error_contract(unknown, code="PROJECT_NOT_FOUND")


def test_project_export_carries_content_evidence_and_no_internals(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))
    seeded = _seed_project_with_data(client, data_dir=data_dir, name="Export source")
    project_id = seeded["project_id"]

    response = _export(client, project_id)
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["content-disposition"] == (
        f'attachment; filename="bid-agent-project-{project_id}.json"'
    )
    assert response.headers["x-request-id"]

    bundle = json.loads(response.content)
    assert bundle["schema_version"] == "1.0"
    assert bundle["excludes_deleted_documents"] is True
    assert bundle["project"]["project_id"] == project_id
    assert bundle["project"]["deployment_mode"] == "PUBLIC_DEMO"
    assert bundle["counts"]["documents"] == 2
    assert bundle["counts"]["blocks"] > 0
    assert bundle["counts"]["tables"] > 0
    assert bundle["counts"]["ocr_tasks"] == 1
    assert bundle["counts"]["requirement_runs"] == 1
    assert bundle["counts"]["scoring_runs"] == 1

    exported = {document["document_id"]: document for document in bundle["documents"]}
    assert set(exported) == {seeded["document_id"], seeded["scanned_id"]}
    parsed_document = exported[seeded["document_id"]]
    assert parsed_document["status"] == "parsed"
    assert any(block["text"] == SCORED_PARAGRAPH for block in parsed_document["blocks"])
    assert any(["开放接口能力", "20"] in table["rows"] for table in parsed_document["tables"])

    # Evidence stays traceable: the scoring result keeps its source refs and quotes.
    scoring_run = bundle["scoring_runs"][0]
    assert scoring_run["document_id"] == seeded["document_id"]
    assert scoring_run["status"] == "completed"
    items = scoring_run["result"]["items"]
    assert items and items[0]["source_refs"][0]["block_id"] == seeded["block_id"]
    assert items[0]["source_refs"][0]["quote"] == SCORED_PARAGRAPH
    requirement_run = bundle["requirement_runs"][0]
    assert requirement_run["run_id"] == seeded["requirement_run_id"]
    assert requirement_run["result"]["requirements"][0]["source_refs"][0]["quote"]

    ocr_task = bundle["ocr_tasks"][0]
    assert ocr_task["document_id"] == seeded["scanned_id"]
    assert set(ocr_task) == {
        "task_id",
        "document_id",
        "source_parse_task_id",
        "status",
        "attempt_count",
        "error_code",
        "retryable",
        "provider_name",
        "provider_version",
    }

    # The artifact must not disclose server paths, leases or stack traces.
    text = response.content.decode()
    for needle in ("storage_path", "lease_owner", "execution_context", "Traceback", "/Users/"):
        assert needle not in text
    for document in bundle["documents"]:
        assert "storage_path" not in document


def test_project_export_is_valid_for_an_empty_project(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))
    project_id = _create_project(client, name="Empty export")

    bundle = json.loads(_export(client, project_id).content)
    assert bundle["project"]["project_id"] == project_id
    assert bundle["documents"] == []
    assert bundle["ocr_tasks"] == []
    assert bundle["requirement_runs"] == []
    assert bundle["scoring_runs"] == []
    assert bundle["counts"] == {
        "documents": 0,
        "blocks": 0,
        "tables": 0,
        "ocr_tasks": 0,
        "requirement_runs": 0,
        "scoring_runs": 0,
    }


def test_project_export_skips_deleted_documents_and_stops_after_project_delete(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))
    seeded = _seed_project_with_data(client, data_dir=data_dir, name="Export after delete")
    project_id = seeded["project_id"]

    removed = client.delete(
        f"/v1/documents/{seeded['document_id']}",
        params={"project_id": project_id},
    )
    assert removed.status_code == 200, removed.json()

    bundle = json.loads(_export(client, project_id).content)
    assert [document["document_id"] for document in bundle["documents"]] == [seeded["scanned_id"]]
    assert bundle["counts"]["documents"] == 1
    # The scoring run belonged to the deleted document and is purged with it.
    assert bundle["scoring_runs"] == []
    assert bundle["requirement_runs"] == []
    assert seeded["document_id"] not in _export(client, project_id).content.decode()

    assert client.delete(f"/v1/projects/{project_id}").status_code == 200
    after = client.get(f"/v1/projects/{project_id}/export")
    assert after.status_code == 404
    _error_contract(after, code="PROJECT_NOT_FOUND")


def test_project_export_never_reveals_another_project(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    client = TestClient(_app(data_dir))
    first = _seed_project_with_data(client, data_dir=data_dir, name="Isolated A")
    second = _seed_project_with_data(client, data_dir=data_dir, name="Isolated B")

    first_text = _export(client, first["project_id"]).content.decode()
    second_text = _export(client, second["project_id"]).content.decode()

    assert second["project_id"] not in first_text
    assert second["document_id"] not in first_text
    assert second["scoring_run_id"] not in first_text
    assert first["project_id"] not in second_text
    assert first["document_id"] not in second_text
    assert first["scoring_run_id"] not in second_text
