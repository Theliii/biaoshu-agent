from __future__ import annotations

import zlib
from pathlib import Path
from typing import Any, cast

from fastapi.testclient import TestClient

from api.main import create_app


def _simple_pdf(text: str) -> bytes:
    stream = _pdf_text_stream(text)
    compressed = zlib.compress(stream)
    return b"".join(
        [
            b"%PDF-1.4\n",
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
            b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n",
            f"4 0 obj << /Length {len(compressed)} /Filter /FlateDecode >> stream\n".encode(),
            compressed,
            b"\nendstream endobj\n",
            b"trailer << /Root 1 0 R >>\n%%EOF\n",
        ]
    )


def _pdf_text_stream(text: str) -> bytes:
    escaped = text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
    return f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode()


def _response_json(response: Any) -> dict[str, Any]:
    return cast(dict[str, Any], response.json())


def test_http_backend_closes_document_requirement_and_scoring_loop(tmp_path: Path) -> None:
    client = TestClient(create_app(data_dir=tmp_path / "data"))

    health_response = client.get("/health")
    assert health_response.status_code == 200
    assert _response_json(health_response) == {"status": "ok"}

    project_response = client.post(
        "/v1/projects",
        json={
            "name": "Synthetic tender project",
            "data_level": "PUBLIC",
            "deployment_mode": "PUBLIC_DEMO",
        },
    )
    assert project_response.status_code == 200
    project = _response_json(project_response)
    project_id = cast(str, project["project_id"])

    get_project_response = client.get(f"/v1/projects/{project_id}")
    assert get_project_response.status_code == 200
    assert _response_json(get_project_response)["project_id"] == project_id

    upload_response = client.post(
        f"/v1/projects/{project_id}/documents",
        data={"idempotency_key": "upload-http-1"},
        files={
            "file": (
                "synthetic.pdf",
                _simple_pdf("Synthetic tender scoring clause 10 points"),
                "application/pdf",
            )
        },
    )
    assert upload_response.status_code == 200
    document = _response_json(upload_response)
    document_id = cast(str, document["document_id"])
    assert document["project_id"] == project_id

    parse_response = client.post(f"/v1/documents/{document_id}/parse")
    assert parse_response.status_code == 200
    parse_task = _response_json(parse_response)
    assert parse_task["status"] == "succeeded"

    blocks_response = client.get(f"/v1/documents/{document_id}/blocks")
    assert blocks_response.status_code == 200
    blocks = cast(list[dict[str, Any]], _response_json(blocks_response)["blocks"])
    assert blocks[0]["text"] == "Synthetic tender scoring clause 10 points"

    tables_response = client.get(f"/v1/documents/{document_id}/tables")
    assert tables_response.status_code == 200
    assert _response_json(tables_response)["tables"] == []

    search_response = client.post(
        f"/v1/projects/{project_id}/search",
        json={"query": "scoring", "top_k": 5},
    )
    assert search_response.status_code == 200
    search_result = _response_json(search_response)
    assert search_result["total_candidates"] == 1
    candidates = cast(list[dict[str, Any]], search_result["candidates"])
    assert candidates[0]["document_id"] == document_id

    requirement_response = client.post(
        f"/v1/projects/{project_id}/documents/{document_id}/requirements:extract",
        headers={"Idempotency-Key": "requirements-http-1"},
    )
    assert requirement_response.status_code == 200
    requirement_payload = _response_json(requirement_response)
    requirement_run = cast(dict[str, Any], requirement_payload["run"])
    requirement_run_id = cast(str, requirement_run["run_id"])
    assert requirement_run["status"] == "completed"

    requirement_lookup_response = client.get(
        f"/v1/projects/{project_id}/requirement-runs/{requirement_run_id}"
    )
    assert requirement_lookup_response.status_code == 200
    assert _response_json(requirement_lookup_response)["run_id"] == requirement_run_id

    scoring_response = client.post(
        f"/v1/projects/{project_id}/requirement-runs/{requirement_run_id}/scoring:extract",
        headers={"Idempotency-Key": "scoring-http-1"},
    )
    assert scoring_response.status_code == 200
    scoring_payload = _response_json(scoring_response)
    scoring_run = cast(dict[str, Any], scoring_payload["run"])
    scoring_run_id = cast(str, scoring_run["run_id"])
    assert scoring_run["status"] == "completed"

    scoring_result_response = client.get(
        f"/v1/projects/{project_id}/scoring-runs/{scoring_run_id}/result"
    )
    assert scoring_result_response.status_code == 200
    scoring_result = _response_json(scoring_result_response)
    assert scoring_result["scoring_run_id"] == scoring_run_id
    result_json = cast(dict[str, Any], scoring_result["result_json"])
    assert result_json["items"]

    delete_response = client.delete(f"/v1/documents/{document_id}")
    assert delete_response.status_code == 200
    assert _response_json(delete_response) == {"deleted": True}

    deleted_blocks_response = client.get(f"/v1/documents/{document_id}/blocks")
    assert deleted_blocks_response.status_code == 400
    assert _response_json(deleted_blocks_response)["code"] == "VALIDATION_ERROR"


def test_http_project_isolation_rejects_wrong_project_requirement_path(tmp_path: Path) -> None:
    client = TestClient(create_app(data_dir=tmp_path / "data"))
    first_project = _response_json(
        client.post(
            "/v1/projects",
            json={"name": "First project", "data_level": "PUBLIC"},
        )
    )
    second_project = _response_json(
        client.post(
            "/v1/projects",
            json={"name": "Second project", "data_level": "PUBLIC"},
        )
    )

    first_project_id = cast(str, first_project["project_id"])
    second_project_id = cast(str, second_project["project_id"])
    upload_response = client.post(
        f"/v1/projects/{first_project_id}/documents",
        files={
            "file": (
                "synthetic.pdf",
                _simple_pdf("Project isolated clause"),
                "application/pdf",
            )
        },
    )
    assert upload_response.status_code == 200
    document_id = cast(str, _response_json(upload_response)["document_id"])

    wrong_project_response = client.post(
        f"/v1/projects/{second_project_id}/documents/{document_id}/requirements:extract"
    )
    assert wrong_project_response.status_code == 400
    assert _response_json(wrong_project_response)["code"] == "VALIDATION_ERROR"
