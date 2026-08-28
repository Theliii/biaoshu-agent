"""Tests for audit retention, archival and the maintenance entry point."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.main import DATABASE_FILENAME, create_app, resolve_database_path
from application import (
    AUDIT_RETENTION_ENV_VAR,
    AUDIT_RETENTION_MAX_DAYS,
    AuditRetentionConfig,
    AuditRetentionConfigError,
    AuditRetentionService,
    build_audit_retention_config_from_environment,
)
from cli.audit_retention import run_audit_retention
from domain import (
    AUDIT_ACTOR_UNAUTHENTICATED,
    AuditAction,
    AuditResult,
    DataLevel,
    DeploymentMode,
)
from infrastructure import AUDIT_ARCHIVE_MAX_BATCH_SIZE, AuditRepository, AuditWriteError
from providers import FakeOCRProvider

RETENTION_DAYS = 7

# Absolute paths, storage layout and document text must never reach the archive.
LEAK_NEEDLES = ("/Users/", "/private/", "storage_path", "Traceback", "SCORED_PARAGRAPH")


def _repository(data_dir: Path) -> AuditRepository:
    return AuditRepository(data_dir / DATABASE_FILENAME)


def _service(data_dir: Path) -> AuditRetentionService:
    return AuditRetentionService(audit_repository=_repository(data_dir))


def _seed_event(
    repository: AuditRepository,
    *,
    project_id: str,
    action: AuditAction = AuditAction.PROJECT_EXPORT,
    result: AuditResult = AuditResult.SUCCEEDED,
) -> str:
    event = repository.record_event(
        project_id=project_id,
        request_id=f"req-{project_id}-{result.value.lower()}",
        actor=AUDIT_ACTOR_UNAUTHENTICATED,
        action=action,
        result=result,
        deployment_mode=DeploymentMode.PUBLIC_DEMO,
        data_level=DataLevel.PUBLIC,
        detail={"artifact_bytes": 128},
    )
    return event.event_id


def _shift_created_at(
    data_dir: Path,
    *,
    modifiers: tuple[str, ...],
    event_ids: list[str] | None = None,
) -> None:
    """Move seeded events in time so retention boundaries can be tested deterministically.

    SQLite computes both the stored timestamp and the retention cutoff, so the fixture uses
    the same UTC clock as production code. Each modifier is passed separately, the way
    ``datetime()`` expects them.
    """
    offsets = ",".join("?" for _ in modifiers)
    with sqlite3.connect(data_dir / DATABASE_FILENAME) as connection:
        if event_ids is None:
            connection.execute(
                f"UPDATE audit_events SET created_at = datetime('now', {offsets})",
                modifiers,
            )
        else:
            placeholders = ",".join("?" for _ in event_ids)
            connection.execute(
                f"UPDATE audit_events SET created_at = datetime('now', {offsets}) "
                f"WHERE event_id IN ({placeholders})",
                (*modifiers, *event_ids),
            )


def _app(data_dir: Path) -> FastAPI:
    return create_app(data_dir=data_dir, ocr_provider=FakeOCRProvider(responses=[]))


def _create_project(client: TestClient, *, name: str) -> str:
    response = client.post(
        "/v1/projects",
        json={"name": name, "data_level": "PUBLIC", "deployment_mode": "PUBLIC_DEMO"},
    )
    assert response.status_code == 200, response.json()
    return cast(str, response.json()["project_id"])


def _audit_events(client: TestClient, project_id: str) -> list[dict[str, Any]]:
    response = client.get(f"/v1/projects/{project_id}/audit-events")
    assert response.status_code == 200, response.json()
    return cast(list[dict[str, Any]], response.json()["events"])


def _drop_archive_table(data_dir: Path) -> None:
    """Break the archive so a real SQLite failure can be observed."""
    with sqlite3.connect(data_dir / DATABASE_FILENAME) as connection:
        connection.execute("DROP TABLE audit_events_archive")


def _archive_rows(data_dir: Path) -> list[dict[str, Any]]:
    with sqlite3.connect(data_dir / DATABASE_FILENAME) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute("SELECT * FROM audit_events_archive").fetchall()
    return [dict(row) for row in rows]


@pytest.mark.parametrize("retention_days", [0, -1, AUDIT_RETENTION_MAX_DAYS + 1])
def test_retention_config_rejects_impossible_windows(retention_days: int) -> None:
    with pytest.raises(AuditRetentionConfigError):
        AuditRetentionConfig(retention_days=retention_days)


@pytest.mark.parametrize("batch_size", [0, -5, AUDIT_ARCHIVE_MAX_BATCH_SIZE + 1])
def test_retention_config_rejects_impossible_batch_sizes(batch_size: int) -> None:
    with pytest.raises(AuditRetentionConfigError):
        AuditRetentionConfig(retention_days=RETENTION_DAYS, batch_size=batch_size)


@pytest.mark.parametrize("raw", ["", "   "])
def test_unset_retention_window_means_do_nothing(raw: str) -> None:
    assert build_audit_retention_config_from_environment(environment={}) is None
    assert (
        build_audit_retention_config_from_environment(environment={AUDIT_RETENTION_ENV_VAR: raw})
        is None
    )


def test_illegal_retention_window_is_rejected_not_defaulted() -> None:
    with pytest.raises(AuditRetentionConfigError):
        build_audit_retention_config_from_environment(
            environment={AUDIT_RETENTION_ENV_VAR: "forever"}
        )


def test_valid_retention_window_is_accepted() -> None:
    config = build_audit_retention_config_from_environment(
        environment={AUDIT_RETENTION_ENV_VAR: " 30 "}
    )
    assert config is not None
    assert config.retention_days == 30


def test_events_inside_the_window_are_not_expired(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    fresh = _seed_event(repository, project_id="project-fresh")
    # One second younger than the cutoff must survive.
    _shift_created_at(
        tmp_path, modifiers=(f"-{RETENTION_DAYS} days", "+1 second"), event_ids=[fresh]
    )
    assert repository.count_expired_events(retention_days=RETENTION_DAYS) == 0

    summary = _service(tmp_path).archive_expired_events(
        config=AuditRetentionConfig(retention_days=RETENTION_DAYS)
    )
    assert summary.archived == 0
    assert summary.batches == 0
    assert repository.count_live_events() == 1
    assert repository.count_archived_events() == 0


def test_events_on_the_boundary_are_expired(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    stale = _seed_event(repository, project_id="project-stale")
    _shift_created_at(tmp_path, modifiers=(f"-{RETENTION_DAYS} days",), event_ids=[stale])
    assert repository.count_expired_events(retention_days=RETENTION_DAYS) == 1


def test_archival_moves_expired_events_and_keeps_them_readable(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    stale = _seed_event(repository, project_id="project-a")
    _shift_created_at(tmp_path, modifiers=("-40 days",), event_ids=[stale])

    summary = _service(tmp_path).archive_expired_events(
        config=AuditRetentionConfig(retention_days=RETENTION_DAYS)
    )
    assert summary.expired_before_run == 1
    assert summary.archived == 1
    assert summary.batches == 1
    assert summary.live_events == 0
    assert summary.archived_events == 1

    events = repository.list_events(project_id="project-a")
    assert [event.event_id for event in events] == [stale]
    assert events[0].archived is True
    assert events[0].result is AuditResult.SUCCEEDED


def test_repeated_archival_is_idempotent(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_event(repository, project_id="project-a")
    _shift_created_at(tmp_path, modifiers=("-40 days",))
    config = AuditRetentionConfig(retention_days=RETENTION_DAYS)
    service = _service(tmp_path)

    first = service.archive_expired_events(config=config)
    second = service.archive_expired_events(config=config)

    assert first.archived == 1
    assert second.archived == 0
    assert second.batches == 0
    assert repository.count_archived_events() == 1
    assert len(repository.list_events(project_id="project-a")) == 1


def test_archival_with_nothing_expired_reports_an_empty_run(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_event(repository, project_id="project-a")

    summary = _service(tmp_path).archive_expired_events(
        config=AuditRetentionConfig(retention_days=RETENTION_DAYS)
    )
    assert summary.as_payload() == {
        "retention_days": RETENTION_DAYS,
        "batch_size": summary.batch_size,
        "expired_before_run": 0,
        "archived": 0,
        "batches": 0,
        "live_events": 1,
        "archived_events": 0,
        "dry_run": False,
    }


def test_archival_batches_a_backlog(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    for index in range(5):
        _seed_event(repository, project_id=f"project-{index}")
    _shift_created_at(tmp_path, modifiers=("-40 days",))

    summary = _service(tmp_path).archive_expired_events(
        config=AuditRetentionConfig(retention_days=RETENTION_DAYS, batch_size=2)
    )
    assert summary.archived == 5
    assert summary.batches == 3
    assert repository.count_live_events() == 0
    assert repository.count_archived_events() == 5


def test_dry_run_reports_without_moving_anything(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_event(repository, project_id="project-a")
    _shift_created_at(tmp_path, modifiers=("-40 days",))

    summary = _service(tmp_path).archive_expired_events(
        config=AuditRetentionConfig(retention_days=RETENTION_DAYS), dry_run=True
    )
    assert summary.dry_run is True
    assert summary.expired_before_run == 1
    assert summary.archived == 0
    assert repository.count_live_events() == 1
    assert repository.count_archived_events() == 0


def test_archival_failure_is_loud_and_loses_nothing(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_event(repository, project_id="project-a")
    _shift_created_at(tmp_path, modifiers=("-40 days",))
    _drop_archive_table(tmp_path)

    with pytest.raises(AuditWriteError):
        repository.archive_expired_events(retention_days=RETENTION_DAYS)
    assert repository.count_live_events() == 1


def test_delete_audit_survives_project_deletion_and_archival(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        project_id = _create_project(client, name="Retention Delete Case")
        deleted = client.delete(f"/v1/projects/{project_id}")
        assert deleted.status_code == 200, deleted.json()
        assert client.get(f"/v1/projects/{project_id}").status_code == 404

        _shift_created_at(tmp_path, modifiers=("-400 days",))
        summary = _service(tmp_path).archive_expired_events(
            config=AuditRetentionConfig(retention_days=RETENTION_DAYS)
        )
        assert summary.archived >= 1

        events = _audit_events(client, project_id)
        deletes = [event for event in events if event["action"] == AuditAction.PROJECT_DELETE.value]
        assert deletes, events
        assert deletes[0]["result"] == AuditResult.SUCCEEDED.value
        assert deletes[0]["archived"] is True


def test_denied_export_events_survive_archival(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    denied = _seed_event(
        repository,
        project_id="project-denied",
        action=AuditAction.PROJECT_EXPORT,
        result=AuditResult.DENIED,
    )
    _shift_created_at(tmp_path, modifiers=("-40 days",))
    _service(tmp_path).archive_expired_events(
        config=AuditRetentionConfig(retention_days=RETENTION_DAYS)
    )

    events = repository.list_events(project_id="project-denied")
    assert [(event.event_id, event.result) for event in events] == [(denied, AuditResult.DENIED)]


def test_archive_holds_metadata_only(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        project_id = _create_project(client, name="Retention Leak Case")
        assert client.delete(f"/v1/projects/{project_id}").status_code == 200
    _shift_created_at(tmp_path, modifiers=("-40 days",))
    _service(tmp_path).archive_expired_events(
        config=AuditRetentionConfig(retention_days=RETENTION_DAYS)
    )

    dumped = json.dumps(_archive_rows(tmp_path), ensure_ascii=False)
    for needle in LEAK_NEEDLES:
        assert needle not in dumped, needle


def test_archived_events_stay_project_scoped(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    archived = _seed_event(repository, project_id="project-old")
    _shift_created_at(tmp_path, modifiers=("-40 days",), event_ids=[archived])
    live = _seed_event(repository, project_id="project-new")
    _service(tmp_path).archive_expired_events(
        config=AuditRetentionConfig(retention_days=RETENTION_DAYS)
    )

    assert [event.event_id for event in repository.list_events(project_id="project-old")] == [
        archived
    ]
    assert [event.event_id for event in repository.list_events(project_id="project-new")] == [live]
    assert repository.list_events(project_id="project-unknown") == []


def test_client_supplied_actor_is_never_trusted(tmp_path: Path) -> None:
    """Client-supplied actor fields cannot override the authenticated identity."""
    app = _app(tmp_path)
    with TestClient(app) as client:
        project_id = _create_project(client, name="Retention Actor Case")
        deleted = client.delete(
            f"/v1/projects/{project_id}",
            params={"actor": "auditor-impersonation"},
            headers={"x-actor": "auditor-impersonation"},
        )
        assert deleted.status_code == 200, deleted.json()
        events = _audit_events(client, project_id)

    actors = {event["actor"] for event in events}
    assert actors == {"local-development-user"}


def test_maintenance_command_refuses_without_a_configured_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(AUDIT_RETENTION_ENV_VAR, raising=False)
    repository = _repository(tmp_path)
    _seed_event(repository, project_id="project-a")
    _shift_created_at(tmp_path, modifiers=("-40 days",))

    result = run_audit_retention(data_dir=tmp_path)
    assert result["result"] == "not_configured"
    assert result["reason"] == "AUDIT_RETENTION_NOT_CONFIGURED"
    assert result["archived"] == 0
    assert repository.count_live_events() == 1
    assert result["database_filename"] == resolve_database_path(tmp_path).name


def test_maintenance_command_reads_the_configured_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(AUDIT_RETENTION_ENV_VAR, str(RETENTION_DAYS))
    repository = _repository(tmp_path)
    _seed_event(repository, project_id="project-a")
    _shift_created_at(tmp_path, modifiers=("-40 days",))

    first = run_audit_retention(data_dir=tmp_path)
    second = run_audit_retention(data_dir=tmp_path)

    assert first["result"] == "succeeded"
    assert first["archived"] == 1
    assert second["archived"] == 0
    assert repository.count_archived_events() == 1


def test_maintenance_command_rejects_an_illegal_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(AUDIT_RETENTION_ENV_VAR, "0")
    repository = _repository(tmp_path)
    _seed_event(repository, project_id="project-a")
    _shift_created_at(tmp_path, modifiers=("-40 days",))

    with pytest.raises(AuditRetentionConfigError):
        run_audit_retention(data_dir=tmp_path)
    assert repository.count_live_events() == 1


def test_maintenance_command_supports_a_dry_run(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_event(repository, project_id="project-a")
    _shift_created_at(tmp_path, modifiers=("-40 days",))

    result = run_audit_retention(data_dir=tmp_path, retention_days=RETENTION_DAYS, dry_run=True)
    assert result["dry_run"] is True
    assert result["expired_before_run"] == 1
    assert result["archived"] == 0
    assert repository.count_live_events() == 1
