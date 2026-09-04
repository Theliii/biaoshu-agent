"""HTTP tests for export approval, the audit trail and their failure policies."""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.launch import create_deployment_app
from api.main import create_app
from application import (
    EXPORT_APPROVAL_ENV_VAR,
    EXPORT_APPROVAL_HEADER,
    ExportApprovalConfig,
    ExportApprovalConfigError,
    build_export_approval_config_from_environment,
)
from domain import (
    AUDIT_DETAIL_MAX_VALUE_LENGTH,
    AuditAction,
    AuditDetail,
    AuditEventRecord,
    AuditResult,
    DataLevel,
    DeploymentMode,
    validate_audit_detail,
)
from infrastructure import AuditRepository, AuditWriteError
from providers import FakeOCRProvider

APPROVAL_TOKEN = "approval-token-for-tests"
OTHER_TOKEN = "another-token-entirely"


def _app(data_dir: Path, *, approval: ExportApprovalConfig | None = None) -> FastAPI:
    return create_app(
        data_dir=data_dir,
        ocr_provider=FakeOCRProvider(responses=[]),
        export_approval=approval if approval is not None else ExportApprovalConfig(),
    )


class _FailingAuditRepository(AuditRepository):
    """Audit store that cannot accept new events."""

    def record_event(
        self,
        *,
        project_id: str,
        request_id: str,
        actor: str,
        action: AuditAction,
        result: AuditResult,
        deployment_mode: DeploymentMode,
        data_level: DataLevel,
        detail: AuditDetail | None = None,
    ) -> AuditEventRecord:
        raise AuditWriteError("audit store is offline for this test")


def _break_audit_store(app: FastAPI, data_dir: Path) -> None:
    """Swap the audit repository for one that always fails, keeping everything else."""
    bundle = app.state.bundle
    failing = _FailingAuditRepository(data_dir / "app.sqlite3")
    app.state.bundle = dataclasses.replace(
        bundle,
        audit_repository=failing,
        project_lifecycle_service=dataclasses.replace(
            bundle.project_lifecycle_service,
            audit_repository=failing,
        ),
    )


def _create_project(
    client: TestClient,
    *,
    name: str,
    data_level: str = "PUBLIC",
    deployment_mode: str = "PUBLIC_DEMO",
) -> str:
    response = client.post(
        "/v1/projects",
        json={"name": name, "data_level": data_level, "deployment_mode": deployment_mode},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["project_id"])


def _private_project(client: TestClient, *, name: str) -> str:
    """A PRIVATE project, which policy marks as REQUIRED export approval."""
    project_id = _create_project(
        client, name=name, data_level="INTERNAL", deployment_mode="PRIVATE"
    )
    detail = client.get(f"/v1/projects/{project_id}")
    assert detail.json()["deployment_mode"] == "PRIVATE"
    return project_id


def _audit_events(client: TestClient, project_id: str) -> list[dict[str, Any]]:
    response = client.get(f"/v1/projects/{project_id}/audit-events")
    assert response.status_code == 200, response.json()
    return cast(list[dict[str, Any]], response.json()["events"])


def _error_contract(response: Any, *, code: str) -> None:
    payload = response.json()
    assert payload["code"] == code
    assert payload["message"]
    assert payload["request_id"]
    for needle in ("storage_path", "Traceback", "/Users/", "/private/", APPROVAL_TOKEN):
        assert needle not in response.text


def _row_count(db_path: Path, sql: str, project_id: str) -> int:
    connection = sqlite3.connect(db_path)
    try:
        return cast(int, connection.execute(sql, (project_id,)).fetchone()[0])
    finally:
        connection.close()


def test_public_project_export_needs_no_approval_and_is_audited(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        project_id = _create_project(client, name="公开项目")
        response = client.get(f"/v1/projects/{project_id}/export")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")

        events = _audit_events(client, project_id)
        assert [event["action"] for event in events] == ["PROJECT_EXPORT"]
        event = events[0]
        assert event["result"] == "SUCCEEDED"
        assert event["actor"] == "local-development-user"
        assert event["deployment_mode"] == "PUBLIC_DEMO"
        assert event["data_level"] == "PUBLIC"
        assert event["request_id"] == response.headers["x-request-id"]
        assert event["detail"]["approval_policy"] == "OPTIONAL"
        assert event["detail"]["approval_presented"] is False
        assert event["detail"]["artifact_bytes"] == len(response.content)


def test_private_project_export_is_denied_without_approval(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path, approval=ExportApprovalConfig(APPROVAL_TOKEN))) as client:
        project_id = _private_project(client, name="内部项目")

        response = client.get(f"/v1/projects/{project_id}/export")
        assert response.status_code == 403
        _error_contract(response, code="EXPORT_APPROVAL_REQUIRED")
        # A denial must not hand back an artifact of any kind.
        assert "content-disposition" not in response.headers
        assert "schema_version" not in response.text

        events = _audit_events(client, project_id)
        assert [event["result"] for event in events] == ["DENIED"]
        detail = events[0]["detail"]
        assert detail["approval_policy"] == "REQUIRED"
        assert detail["approval_presented"] is False
        assert detail["approval_configured"] is True
        assert detail["denial_code"] == "EXPORT_APPROVAL_REQUIRED"


def test_private_project_export_is_denied_with_a_wrong_approval_secret(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path, approval=ExportApprovalConfig(APPROVAL_TOKEN))) as client:
        project_id = _private_project(client, name="内部项目")

        response = client.get(
            f"/v1/projects/{project_id}/export",
            headers={EXPORT_APPROVAL_HEADER: OTHER_TOKEN},
        )
        assert response.status_code == 403
        _error_contract(response, code="EXPORT_APPROVAL_REQUIRED")

        detail = _audit_events(client, project_id)[0]["detail"]
        assert detail["approval_presented"] is True
        # The presented secret is never part of the trail.
        assert OTHER_TOKEN not in str(detail)


def test_private_project_export_succeeds_with_the_configured_approval_secret(
    tmp_path: Path,
) -> None:
    with TestClient(_app(tmp_path, approval=ExportApprovalConfig(APPROVAL_TOKEN))) as client:
        project_id = _private_project(client, name="内部项目")

        response = client.get(
            f"/v1/projects/{project_id}/export",
            headers={EXPORT_APPROVAL_HEADER: APPROVAL_TOKEN},
        )
        assert response.status_code == 200
        payload = response.json()
        # The approved artifact keeps the contract the JSON export already had.
        assert payload["schema_version"] == "1.0"
        assert payload["excludes_deleted_documents"] is True
        assert payload["counts"] == {
            "documents": 0,
            "blocks": 0,
            "tables": 0,
            "ocr_tasks": 0,
            "requirement_runs": 0,
            "scoring_runs": 0,
        }
        assert APPROVAL_TOKEN not in response.text

        detail = _audit_events(client, project_id)[0]["detail"]
        assert detail["approval_presented"] is True
        assert detail["artifact_bytes"] == len(response.content)


def test_private_final_export_run_keeps_approval_token_gate(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path, approval=ExportApprovalConfig(APPROVAL_TOKEN))) as client:
        project_id = _private_project(client, name="内部导出中心项目")
        body = {"export_type": "PROJECT_JSON", "export_mode": "FINAL"}

        denied = client.post(f"/v1/projects/{project_id}/export-runs", json=body)
        approved = client.post(
            f"/v1/projects/{project_id}/export-runs",
            json=body,
            headers={EXPORT_APPROVAL_HEADER: APPROVAL_TOKEN},
        )

        assert denied.status_code == 403
        _error_contract(denied, code="EXPORT_APPROVAL_REQUIRED")
        assert approved.status_code == 200, approved.text
        export_run = approved.json()["export_run"]
        assert export_run["export_mode"] == "FINAL"
        assert export_run["requested_by"] == "local-development-user"
        assert APPROVAL_TOKEN not in approved.text


def test_export_is_denied_when_no_approval_secret_is_configured(tmp_path: Path) -> None:
    # An unconfigured deployment fails closed instead of releasing internal data.
    with TestClient(_app(tmp_path)) as client:
        project_id = _private_project(client, name="内部项目")

        response = client.get(
            f"/v1/projects/{project_id}/export",
            headers={EXPORT_APPROVAL_HEADER: APPROVAL_TOKEN},
        )
        assert response.status_code == 403
        _error_contract(response, code="EXPORT_APPROVAL_REQUIRED")
        assert _audit_events(client, project_id)[0]["detail"]["approval_configured"] is False


@pytest.mark.parametrize("token", ["short", " padded-approval-token ", "with\ttab-character"])
def test_an_invalid_approval_secret_is_rejected_at_configuration_time(token: str) -> None:
    with pytest.raises(ExportApprovalConfigError):
        ExportApprovalConfig(token)


def test_the_environment_builder_treats_a_blank_value_as_unconfigured() -> None:
    assert build_export_approval_config_from_environment(environment={}).configured is False
    blank = build_export_approval_config_from_environment(
        environment={EXPORT_APPROVAL_ENV_VAR: "   "}
    )
    assert blank.configured is False
    configured = build_export_approval_config_from_environment(
        environment={EXPORT_APPROVAL_ENV_VAR: APPROVAL_TOKEN}
    )
    assert configured.approves(APPROVAL_TOKEN) is True
    assert configured.approves(OTHER_TOKEN) is False
    assert configured.approves(None) is False


def test_deployment_startup_rejects_an_invalid_approval_secret(tmp_path: Path) -> None:
    environment = {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        EXPORT_APPROVAL_ENV_VAR: "too-short",
    }
    with pytest.raises(ExportApprovalConfigError):
        create_deployment_app(data_dir=tmp_path, environment=environment)


def test_project_delete_writes_an_audit_record_that_outlives_the_project(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        project_id = _create_project(client, name="待删除项目")

        deleted = client.delete(f"/v1/projects/{project_id}")
        assert deleted.status_code == 200, deleted.json()
        assert deleted.json()["deleted"] is True

        # The project row is gone, yet its deletion stays readable.
        assert client.get(f"/v1/projects/{project_id}").status_code == 404
        events = _audit_events(client, project_id)
        assert [event["action"] for event in events] == ["PROJECT_DELETE"]
        event = events[0]
        assert event["result"] == "SUCCEEDED"
        assert event["project_id"] == project_id
        assert event["request_id"] == deleted.headers["x-request-id"]
        assert event["actor"] == "local-development-user"
        assert event["detail"]["purged_documents"] == 0
        assert event["detail"]["purged_blocks"] == 0
        assert event["created_at"] and event["updated_at"]


def test_audit_details_stay_metadata_only(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        project_id = _create_project(client, name="审计字段项目")
        client.get(f"/v1/projects/{project_id}/export")
        client.delete(f"/v1/projects/{project_id}")

        response = client.get(f"/v1/projects/{project_id}/audit-events")
        assert response.status_code == 200
        for needle in ("storage_path", "/Users/", "/private/", "Traceback", "lease_owner"):
            assert needle not in response.text
        for event in response.json()["events"]:
            for value in event["detail"].values():
                assert isinstance(value, bool | int | str)
                if isinstance(value, str):
                    assert len(value) <= AUDIT_DETAIL_MAX_VALUE_LENGTH


def test_the_audit_detail_guard_rejects_content_shaped_values() -> None:
    assert validate_audit_detail({"purged_documents": 2, "ok": True, "code": "X"})
    with pytest.raises(ValueError):
        validate_audit_detail({"quote": "正文" * 200})
    with pytest.raises(ValueError):
        validate_audit_detail(cast(AuditDetail, {"blocks": [{"text": "正文"}]}))


def test_audit_reads_are_isolated_per_project(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        first = _create_project(client, name="项目甲")
        second = _create_project(client, name="项目乙")
        client.get(f"/v1/projects/{first}/export")
        client.delete(f"/v1/projects/{first}")
        client.get(f"/v1/projects/{second}/export")

        first_events = _audit_events(client, first)
        second_events = _audit_events(client, second)
        assert {event["action"] for event in first_events} == {
            "PROJECT_EXPORT",
            "PROJECT_DELETE",
        }
        assert [event["action"] for event in second_events] == ["PROJECT_EXPORT"]
        assert all(event["project_id"] == first for event in first_events)
        assert all(event["project_id"] == second for event in second_events)
        assert second not in client.get(f"/v1/projects/{first}/audit-events").text
        # An unknown id yields an empty trail rather than a probe for project existence.
        unknown = client.get("/v1/projects/proj-does-not-exist/audit-events")
        assert unknown.status_code == 200
        assert unknown.json()["events"] == []


def test_a_failed_audit_write_blocks_the_project_delete(tmp_path: Path) -> None:
    app = _app(tmp_path)
    db_path = tmp_path / "app.sqlite3"
    with TestClient(app) as client:
        project_id = _create_project(client, name="不可审计项目")
        _break_audit_store(app, tmp_path)

        response = client.delete(f"/v1/projects/{project_id}")
        assert response.status_code == 503
        _error_contract(response, code="AUDIT_UNAVAILABLE")

        # Nothing was purged: the project is still there to delete once audit recovers.
        assert (
            _row_count(db_path, "SELECT COUNT(*) FROM projects WHERE project_id = ?", project_id)
            == 1
        )
        assert client.get(f"/v1/projects/{project_id}").status_code == 200


def test_a_failed_audit_write_does_not_block_a_read_only_export(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        project_id = _create_project(client, name="导出仍可用项目")
        _break_audit_store(app, tmp_path)

        response = client.get(f"/v1/projects/{project_id}/export")
        assert response.status_code == 200
        assert response.json()["project"]["project_id"] == project_id


def test_a_failed_audit_write_does_not_turn_a_denial_into_an_export(tmp_path: Path) -> None:
    app = _app(tmp_path, approval=ExportApprovalConfig(APPROVAL_TOKEN))
    with TestClient(app) as client:
        project_id = _private_project(client, name="内部项目")
        _break_audit_store(app, tmp_path)

        response = client.get(f"/v1/projects/{project_id}/export")
        assert response.status_code == 403
        _error_contract(response, code="EXPORT_APPROVAL_REQUIRED")
