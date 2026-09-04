from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any, cast
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.main import create_app
from application.authentication import (
    AuthConfig,
    AuthenticationService,
    AuthMode,
    ConfiguredIdentity,
    ConfiguredIdentityProvider,
    hash_token,
)
from domain import (
    AuditAction,
    DeploymentMode,
    MatrixResponseStatus,
    RequirementItemRecord,
    RequirementReviewStatus,
    RequirementRunRecord,
    RequirementRunStatus,
    RuleCode,
    RuleResult,
    RuleStatus,
)
from providers import FakeOCRProvider


def _identity(token: str, user_id: str, display_name: str) -> ConfiguredIdentity:
    return ConfiguredIdentity(
        token_digest=hash_token(token),
        user_id=user_id,
        display_name=display_name,
        email=f"{user_id}@example.test",
        tenant_id="tenant-a",
    )


def _app(data_dir: Path) -> FastAPI:
    authentication = AuthenticationService(
        config=AuthConfig(AuthMode.REQUIRED, DeploymentMode.PUBLIC_DEMO),
        provider=ConfiguredIdentityProvider(
            (
                _identity("owner-token", "owner-user", "Owner User"),
                _identity("admin-token", "admin-user", "Admin User"),
                _identity("analyst-token", "analyst-user", "Analyst User"),
                _identity("reviewer-token", "reviewer-user", "Reviewer User"),
                _identity("viewer-token", "viewer-user", "Viewer User"),
                _identity("outsider-token", "outsider-user", "Outsider User"),
            )
        ),
    )
    return create_app(
        data_dir=data_dir,
        ocr_provider=FakeOCRProvider(responses=[]),
        authentication_service=authentication,
    )


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _json(response: Any) -> dict[str, Any]:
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


def _create_project(client: TestClient, token: str, name: str = "RBAC Project") -> str:
    response = client.post(
        "/v1/projects",
        json={
            "name": name,
            "data_level": "PUBLIC",
            "deployment_mode": "PUBLIC_DEMO",
        },
        headers=_headers(token),
    )
    assert response.status_code == 200, response.text
    return cast(str, _json(response)["project_id"])


def _upload_docx(client: TestClient, *, project_id: str, token: str, name: str) -> str:
    response = client.post(
        f"/v1/projects/{project_id}/documents",
        files={
            "file": (
                f"{name}.docx",
                _simple_docx("Synthetic authorization clause", [["Item", "Score"]]),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
        headers=_headers(token),
    )
    assert response.status_code == 200, response.text
    return cast(str, _json(response)["document"]["document_id"])


def _upload_scanned_pdf(client: TestClient, *, project_id: str, token: str, name: str) -> str:
    response = client.post(
        f"/v1/projects/{project_id}/documents",
        files={"file": (f"{name}.pdf", _scanned_pdf(), "application/pdf")},
        headers=_headers(token),
    )
    assert response.status_code == 200, response.text
    return cast(str, _json(response)["document"]["document_id"])


def _parse_document(client: TestClient, *, document_id: str, token: str) -> None:
    response = client.post(
        f"/v1/documents/{document_id}/parse",
        headers=_headers(token),
    )
    assert response.status_code == 200, response.text


def _set_member(
    client: TestClient,
    *,
    project_id: str,
    actor_token: str,
    user_id: str,
    display_name: str,
    role: str,
) -> None:
    response = client.put(
        f"/v1/projects/{project_id}/members",
        json={"user_id": user_id, "display_name": display_name, "role": role},
        headers=_headers(actor_token),
    )
    assert response.status_code == 200, response.text


def _seed_members(client: TestClient, project_id: str) -> None:
    for user_id, display_name, role in (
        ("admin-user", "Admin User", "ADMIN"),
        ("analyst-user", "Analyst User", "ANALYST"),
        ("reviewer-user", "Reviewer User", "REVIEWER"),
        ("viewer-user", "Viewer User", "VIEWER"),
    ):
        _set_member(
            client,
            project_id=project_id,
            actor_token="owner-token",
            user_id=user_id,
            display_name=display_name,
            role=role,
        )


def _seed_response_matrix_item(
    client: TestClient,
    *,
    app: FastAPI,
    project_id: str,
    document_id: str,
) -> str:
    bundle = cast(Any, app.state.bundle)
    requirement_run_id = f"requirement-run-{project_id}"
    bundle.document_repository.insert_requirement_run_if_absent(
        RequirementRunRecord(
            run_id=requirement_run_id,
            project_id=project_id,
            document_id=document_id,
            operation_name="rbac-requirements",
            idempotency_key=requirement_run_id,
            request_fingerprint=requirement_run_id,
            status=RequirementRunStatus.COMPLETED,
            result_json={"source": "rbac-test"},
        )
    )
    bundle.document_repository.replace_requirement_items(
        project_id=project_id,
        requirement_run_id=requirement_run_id,
        document_id=document_id,
        items=[
            RequirementItemRecord(
                requirement_id=f"requirement-{project_id}",
                project_id=project_id,
                requirement_run_id=requirement_run_id,
                document_id=document_id,
                requirement_type="business",
                title="Synthetic requirement",
                normalized_text="Synthetic authorization requirement",
                mandatory=True,
                evidence=[],
                confidence=0.9,
            )
        ],
    )
    response = client.post(
        f"/v1/projects/{project_id}/response-matrix",
        headers=_headers("analyst-token"),
    )
    assert response.status_code == 200, response.text
    items = cast(list[dict[str, Any]], _json(response)["items"])
    assert len(items) == 1
    return cast(str, items[0]["matrix_item_id"])


def _approve_response_matrix_item_for_final_export(
    client: TestClient,
    *,
    app: FastAPI,
    project_id: str,
    matrix_item_id: str,
) -> None:
    bundle = cast(Any, app.state.bundle)
    item = bundle.document_repository.get_response_matrix_item(
        project_id=project_id,
        matrix_item_id=matrix_item_id,
    )
    assert item is not None
    updated = bundle.document_repository.update_response_matrix_item(
        item.model_copy(
            update={
                "response_text": "Synthetic response text long enough for final export.",
                "validation_status": MatrixResponseStatus.PASS,
                "rule_results": [
                    RuleResult(
                        rule_code=RuleCode.MANDATORY_RESPONSE_REQUIRED,
                        status=RuleStatus.PASS,
                        message="synthetic response passed",
                    )
                ],
                "review_status": RequirementReviewStatus.NEEDS_REVIEW,
            }
        ),
        expected_version=item.version,
    )
    reviewed = client.post(
        f"/v1/response-matrix/{matrix_item_id}:review",
        json={"expected_version": updated.version, "review_status": "APPROVED"},
        headers=_headers("reviewer-token"),
    )
    assert reviewed.status_code == 200, reviewed.text


def test_project_creator_becomes_owner_and_receives_all_permissions(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id = _create_project(client, "owner-token")

    response = client.get(
        f"/v1/projects/{project_id}/permissions",
        headers=_headers("owner-token"),
    )

    assert response.status_code == 200, response.text
    payload = _json(response)
    assert payload["role"] == "OWNER"
    assert set(payload["permissions"]) == {
        "project:read",
        "project:manage_members",
        "project:delete",
        "document:upload",
        "document:delete",
        "analysis:run",
        "response_matrix:edit",
        "response_matrix:review",
        "export:create",
        "export:download",
        "audit:read",
    }


def test_role_permission_queries_return_effective_project_permissions(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id = _create_project(client, "owner-token")
    _seed_members(client, project_id)

    expected: dict[str, tuple[str, set[str]]] = {
        "admin-token": (
            "ADMIN",
            {
                "project:read",
                "project:manage_members",
                "document:upload",
                "document:delete",
                "analysis:run",
                "response_matrix:edit",
                "response_matrix:review",
                "export:create",
                "export:download",
                "audit:read",
            },
        ),
        "analyst-token": (
            "ANALYST",
            {
                "project:read",
                "document:upload",
                "document:delete",
                "analysis:run",
                "response_matrix:edit",
                "export:create",
                "export:download",
            },
        ),
        "reviewer-token": (
            "REVIEWER",
            {"project:read", "response_matrix:review", "export:download"},
        ),
        "viewer-token": ("VIEWER", {"project:read", "export:download"}),
    }

    for token, (role, permissions) in expected.items():
        response = client.get(
            f"/v1/projects/{project_id}/permissions",
            headers=_headers(token),
        )
        assert response.status_code == 200, response.text
        payload = _json(response)
        assert payload["role"] == role
        assert set(payload["permissions"]) == permissions


def test_member_read_is_project_scoped_and_management_requires_owner_or_admin(
    tmp_path: Path,
) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id = _create_project(client, "owner-token")
    _seed_members(client, project_id)

    viewer_read = client.get(
        f"/v1/projects/{project_id}/members",
        headers=_headers("viewer-token"),
    )
    viewer_write = client.put(
        f"/v1/projects/{project_id}/members",
        json={
            "user_id": "outsider-user",
            "display_name": "Outsider User",
            "role": "VIEWER",
        },
        headers=_headers("viewer-token"),
    )
    admin_write = client.put(
        f"/v1/projects/{project_id}/members",
        json={
            "user_id": "outsider-user",
            "display_name": "Outsider User",
            "role": "VIEWER",
        },
        headers=_headers("admin-token"),
    )

    assert viewer_read.status_code == 200, viewer_read.text
    assert _json(viewer_read)["total"] == 5
    assert viewer_write.status_code == 403
    assert _json(viewer_write)["code"] == "PERMISSION_DENIED"
    assert admin_write.status_code == 200, admin_write.text


def test_cross_project_membership_is_not_visible(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    owner_project_id = _create_project(client, "owner-token", name="Owner Project")
    outsider_project_id = _create_project(client, "outsider-token", name="Outsider Project")
    _set_member(
        client,
        project_id=owner_project_id,
        actor_token="owner-token",
        user_id="viewer-user",
        display_name="Viewer User",
        role="VIEWER",
    )

    visible = client.get(
        f"/v1/projects/{owner_project_id}",
        headers=_headers("viewer-token"),
    )
    hidden = client.get(
        f"/v1/projects/{outsider_project_id}",
        headers=_headers("viewer-token"),
    )

    assert visible.status_code == 200, visible.text
    assert hidden.status_code == 404
    assert _json(hidden)["code"] == "PROJECT_NOT_FOUND"


def test_project_delete_requires_owner_permission(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id = _create_project(client, "owner-token")
    _set_member(
        client,
        project_id=project_id,
        actor_token="owner-token",
        user_id="admin-user",
        display_name="Admin User",
        role="ADMIN",
    )

    admin_delete = client.delete(
        f"/v1/projects/{project_id}",
        headers=_headers("admin-token"),
    )
    owner_delete = client.delete(
        f"/v1/projects/{project_id}",
        headers=_headers("owner-token"),
    )

    assert admin_delete.status_code == 403
    assert _json(admin_delete)["code"] == "PERMISSION_DENIED"
    assert owner_delete.status_code == 200, owner_delete.text
    assert _json(owner_delete)["deleted"] is True


def test_document_resource_routes_authorize_after_scope_resolution(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id = _create_project(client, "owner-token")
    other_project_id = _create_project(client, "outsider-token", name="Other Project")
    _seed_members(client, project_id)

    viewer_upload = client.post(
        f"/v1/projects/{project_id}/documents",
        files={
            "file": (
                "viewer.docx",
                _simple_docx("Viewer upload should be denied", []),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
        headers=_headers("viewer-token"),
    )
    document_id = _upload_docx(
        client,
        project_id=project_id,
        token="analyst-token",
        name="scoped-document",
    )
    _parse_document(client, document_id=document_id, token="analyst-token")

    viewer_blocks = client.get(
        f"/v1/documents/{document_id}/blocks",
        headers=_headers("viewer-token"),
    )
    reviewer_delete = client.delete(
        f"/v1/documents/{document_id}",
        headers=_headers("reviewer-token"),
    )
    outsider_blocks = client.get(
        f"/v1/documents/{document_id}/blocks",
        headers=_headers("outsider-token"),
    )
    mismatched_project = client.get(
        f"/v1/documents/{document_id}/blocks?project_id={other_project_id}",
        headers=_headers("outsider-token"),
    )

    assert viewer_upload.status_code == 403
    assert _json(viewer_upload)["code"] == "PERMISSION_DENIED"
    assert viewer_blocks.status_code == 200, viewer_blocks.text
    assert reviewer_delete.status_code == 403
    assert _json(reviewer_delete)["code"] == "PERMISSION_DENIED"
    assert outsider_blocks.status_code == 404
    assert _json(outsider_blocks)["code"] == "DOCUMENT_NOT_FOUND"
    assert mismatched_project.status_code == 404
    assert _json(mismatched_project)["code"] == "DOCUMENT_NOT_FOUND"

    analyst_delete = client.delete(
        f"/v1/documents/{document_id}",
        headers=_headers("analyst-token"),
    )
    assert analyst_delete.status_code == 200, analyst_delete.text


def test_ocr_task_routes_require_analysis_permission_for_state_changes(
    tmp_path: Path,
) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id = _create_project(client, "owner-token")
    _seed_members(client, project_id)
    document_id = _upload_scanned_pdf(
        client,
        project_id=project_id,
        token="analyst-token",
        name="scanned",
    )
    parsed = client.post(
        f"/v1/documents/{document_id}/parse",
        headers=_headers("analyst-token"),
    )
    assert parsed.status_code == 200, parsed.text
    assert _json(parsed)["parse_task"]["error_type"] == "OCR_REQUIRED"
    created = client.post(
        f"/v1/documents/{document_id}/ocr-tasks",
        headers=_headers("analyst-token"),
    )
    assert created.status_code == 200, created.text
    task_id = cast(str, _json(created)["ocr_task"]["task_id"])

    viewer_read = client.get(f"/v1/ocr-tasks/{task_id}", headers=_headers("viewer-token"))
    outsider_read = client.get(f"/v1/ocr-tasks/{task_id}", headers=_headers("outsider-token"))
    assert viewer_read.status_code == 200, viewer_read.text
    assert outsider_read.status_code == 404
    assert _json(outsider_read)["code"] == "OCR_TASK_NOT_FOUND"

    denied_actions = (
        client.post(f"/v1/ocr-tasks/{task_id}:start", headers=_headers("viewer-token")),
        client.post(f"/v1/ocr-tasks/{task_id}:retry", headers=_headers("viewer-token")),
        client.post(
            f"/v1/ocr-tasks/{task_id}:fail",
            json={
                "error_code": "SYNTHETIC_FAILURE",
                "error_message": "synthetic failure",
                "retryable": True,
            },
            headers=_headers("viewer-token"),
        ),
        client.post(
            f"/v1/ocr-tasks/{task_id}:complete",
            json={"pages": [{"page_number": 1, "text": "synthetic text"}]},
            headers=_headers("viewer-token"),
        ),
        client.post(f"/v1/ocr-tasks/{task_id}:start", headers=_headers("reviewer-token")),
    )
    for response in denied_actions:
        assert response.status_code == 403
        assert _json(response)["code"] == "PERMISSION_DENIED"

    analyst_start = client.post(
        f"/v1/ocr-tasks/{task_id}:start",
        headers=_headers("analyst-token"),
    )
    assert analyst_start.status_code == 200, analyst_start.text


def test_response_matrix_resource_routes_separate_edit_and_review_permissions(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path / "data")
    client = TestClient(app)
    project_id = _create_project(client, "owner-token")
    _seed_members(client, project_id)
    document_id = _upload_docx(
        client,
        project_id=project_id,
        token="analyst-token",
        name="matrix",
    )
    _parse_document(client, document_id=document_id, token="analyst-token")
    matrix_item_id = _seed_response_matrix_item(
        client,
        app=app,
        project_id=project_id,
        document_id=document_id,
    )

    viewer_validation = client.get(
        f"/v1/response-matrix/{matrix_item_id}/validation",
        headers=_headers("viewer-token"),
    )
    analyst_edit = client.patch(
        f"/v1/response-matrix/{matrix_item_id}",
        json={"expected_version": 1, "response_text": "Synthetic response"},
        headers=_headers("analyst-token"),
    )
    analyst_review = client.post(
        f"/v1/response-matrix/{matrix_item_id}:review",
        json={"expected_version": 2, "review_status": "APPROVED"},
        headers=_headers("analyst-token"),
    )
    unauthenticated_review = client.post(
        f"/v1/response-matrix/{matrix_item_id}:review",
        json={"expected_version": 2, "review_status": "NEEDS_REVIEW"},
    )
    reviewer_edit = client.patch(
        f"/v1/response-matrix/{matrix_item_id}",
        json={"expected_version": 2, "response_text": "Reviewer edit"},
        headers=_headers("reviewer-token"),
    )
    reviewer_manage_members = client.put(
        f"/v1/projects/{project_id}/members",
        json={
            "user_id": "outsider-user",
            "display_name": "Outsider User",
            "role": "VIEWER",
        },
        headers=_headers("reviewer-token"),
    )
    forged_reviewer = client.post(
        f"/v1/response-matrix/{matrix_item_id}:review",
        json={
            "expected_version": 2,
            "review_status": "NEEDS_REVIEW",
            "reviewer_id": "forged-user",
        },
        headers=_headers("reviewer-token"),
    )
    reviewer_review = client.post(
        f"/v1/response-matrix/{matrix_item_id}:review",
        json={"expected_version": 2, "review_status": "NEEDS_REVIEW"},
        headers=_headers("reviewer-token"),
    )
    stale_review = client.post(
        f"/v1/response-matrix/{matrix_item_id}:review",
        json={"expected_version": 2, "review_status": "REJECTED"},
        headers=_headers("reviewer-token"),
    )
    review_history = client.get(
        f"/v1/response-matrix/{matrix_item_id}/review-history",
        headers=_headers("viewer-token"),
    )
    audit_events = client.get(
        f"/v1/projects/{project_id}/audit-events",
        headers=_headers("owner-token"),
    )
    outsider_history = client.get(
        f"/v1/response-matrix/{matrix_item_id}/review-history",
        headers=_headers("outsider-token"),
    )

    assert viewer_validation.status_code == 200, viewer_validation.text
    assert analyst_edit.status_code == 200, analyst_edit.text
    assert analyst_review.status_code == 403
    assert _json(analyst_review)["code"] == "PERMISSION_DENIED"
    assert unauthenticated_review.status_code == 401
    assert reviewer_edit.status_code == 403
    assert _json(reviewer_edit)["code"] == "PERMISSION_DENIED"
    assert reviewer_manage_members.status_code == 403
    assert _json(reviewer_manage_members)["code"] == "PERMISSION_DENIED"
    assert forged_reviewer.status_code == 422
    assert reviewer_review.status_code == 200, reviewer_review.text
    reviewer_payload = _json(reviewer_review)["review"]
    assert _json(reviewer_review)["item"]["review_status"] == "NEEDS_REVIEW"
    assert reviewer_payload["reviewer_id"] == "reviewer-user"
    assert reviewer_payload["reviewer"] == {
        "user_id": "reviewer-user",
        "display_name": "Reviewer User",
        "email": "reviewer-user@example.test",
    }
    assert stale_review.status_code == 409
    assert _json(stale_review)["code"] == "RESPONSE_MATRIX_VERSION_CONFLICT"
    assert review_history.status_code == 200, review_history.text
    history_entries = cast(list[dict[str, Any]], _json(review_history)["reviews"])
    assert history_entries[0]["reviewer_id"] == "reviewer-user"
    assert history_entries[0]["reviewer"] == reviewer_payload["reviewer"]
    assert audit_events.status_code == 200, audit_events.text
    review_audits = [
        event
        for event in cast(list[dict[str, Any]], _json(audit_events)["events"])
        if event["action"] == AuditAction.RESPONSE_MATRIX_REVIEW.value
    ]
    succeeded_review_audits = [event for event in review_audits if event["result"] == "SUCCEEDED"]
    failed_review_audits = [event for event in review_audits if event["result"] == "FAILED"]
    assert len(succeeded_review_audits) == 1
    assert len(failed_review_audits) == 1
    assert succeeded_review_audits[0]["project_id"] == project_id
    assert succeeded_review_audits[0]["actor"] == "reviewer-user"
    assert succeeded_review_audits[0]["request_id"] == reviewer_payload["request_id"]
    assert succeeded_review_audits[0]["detail"] == {
        "matrix_item_id": matrix_item_id,
        "previous_status": "DRAFT",
        "new_status": "NEEDS_REVIEW",
    }
    assert failed_review_audits[0]["detail"] == {
        "matrix_item_id": matrix_item_id,
        "previous_status": "NEEDS_REVIEW",
        "new_status": "REJECTED",
    }
    assert outsider_history.status_code == 404
    assert _json(outsider_history)["code"] == "MATRIX_ITEM_NOT_FOUND"


def test_export_run_permissions_final_readiness_snapshot_and_audit_actor(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path / "data")
    client = TestClient(app)
    project_id = _create_project(client, "owner-token")
    other_project_id = _create_project(client, "outsider-token", name="Other Project")
    _seed_members(client, project_id)
    document_id = _upload_docx(
        client,
        project_id=project_id,
        token="analyst-token",
        name="export-matrix",
    )
    _parse_document(client, document_id=document_id, token="analyst-token")
    matrix_item_id = _seed_response_matrix_item(
        client,
        app=app,
        project_id=project_id,
        document_id=document_id,
    )

    viewer_create = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "DRAFT"},
        headers=_headers("viewer-token"),
    )
    unready_final = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "FINAL"},
        headers=_headers("analyst-token"),
    )
    draft = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "DRAFT"},
        headers=_headers("analyst-token"),
    )

    assert viewer_create.status_code == 403
    assert _json(viewer_create)["code"] == "PERMISSION_DENIED"
    assert unready_final.status_code == 409
    readiness_codes = {
        item["code"]
        for item in cast(list[dict[str, str]], _json(unready_final)["details"]["items"])
    }
    assert "EXPORT_NOT_APPROVED" in readiness_codes
    assert "EXPORT_VALIDATION_FAILED" in readiness_codes
    assert draft.status_code == 200, draft.text
    draft_run = _json(draft)["export_run"]
    assert draft_run["requested_by"] == "analyst-user"
    assert draft_run["artifact_created_by"] == "analyst-user"
    assert draft_run["export_mode"] == "DRAFT"
    assert "snapshot_json" not in draft.text
    assert "storage_key" not in draft.text

    draft_download = client.get(
        f"/v1/export-artifacts/{draft_run['artifact_id']}/download",
        params={"project_id": project_id},
        headers=_headers("viewer-token"),
    )
    outsider_download = client.get(
        f"/v1/export-artifacts/{draft_run['artifact_id']}/download",
        params={"project_id": project_id},
        headers=_headers("outsider-token"),
    )
    cross_project_download = client.get(
        f"/v1/export-artifacts/{draft_run['artifact_id']}/download",
        params={"project_id": other_project_id},
        headers=_headers("owner-token"),
    )

    assert draft_download.status_code == 200, draft_download.text
    draft_snapshot = draft_download.json()
    assert draft_snapshot["project_id"] == project_id
    assert draft_snapshot["export_type"] == "PROJECT_JSON"
    assert draft_snapshot["export_mode"] == "DRAFT"
    assert draft_snapshot["is_final"] is False
    assert draft_snapshot["draft_notice"] == "内部草稿，非投标承诺"
    assert draft_snapshot["commitment_boundary"] == "INTERNAL_DRAFT_NON_BID_COMMITMENT"
    assert draft_snapshot["creator"] == {
        "user_id": "analyst-user",
        "display_name": "Analyst User",
        "email": "analyst-user@example.test",
        "tenant_id": "tenant-a",
    }
    assert "owner-token" not in draft_download.text
    assert "storage_key" not in draft_download.text
    assert outsider_download.status_code == 404
    assert _json(outsider_download)["code"] == "EXPORT_ARTIFACT_NOT_FOUND"
    assert cross_project_download.status_code == 404
    assert _json(cross_project_download)["code"] == "EXPORT_ARTIFACT_NOT_FOUND"

    _approve_response_matrix_item_for_final_export(
        client,
        app=app,
        project_id=project_id,
        matrix_item_id=matrix_item_id,
    )
    final = client.post(
        f"/v1/projects/{project_id}/export-runs",
        json={"export_type": "PROJECT_JSON", "export_mode": "FINAL"},
        headers=_headers("analyst-token"),
    )
    audit_events = client.get(
        f"/v1/projects/{project_id}/audit-events",
        headers=_headers("owner-token"),
    )

    assert final.status_code == 200, final.text
    final_run = _json(final)["export_run"]
    assert final_run["requested_by"] == "analyst-user"
    assert final_run["artifact_created_by"] == "analyst-user"
    assert final_run["export_mode"] == "FINAL"
    assert audit_events.status_code == 200, audit_events.text
    export_audits = [
        event
        for event in cast(list[dict[str, Any]], _json(audit_events)["events"])
        if event["action"] == AuditAction.PROJECT_EXPORT.value
    ]
    assert any(
        event["actor"] == "analyst-user"
        and event["detail"]["export_run_id"] == final_run["export_run_id"]
        and event["detail"]["export_mode"] == "FINAL"
        for event in export_audits
    )
