"""Deployment topology contracts behind the Docker Compose rehearsal.

These tests cover the boundaries the Compose file relies on: an explicit migration
step, an API role that never runs the worker, a worker role that does, and two
worker replicas competing for the same task over a shared SQLite data directory.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from api.launch import create_deployment_app
from api.main import DATABASE_FILENAME, resolve_database_path
from application import OcrTaskWorker, OcrWorkerConfig
from cli.migrate import run_migration
from domain import ExecutionContext
from domain.document import (
    OcrPageText,
    OcrRecognitionResult,
    OcrTaskStatus,
    ParsedDocumentBlock,
)
from infrastructure import SCHEMA_VERSION
from providers import OCRProvider

_REPO_ROOT = Path(__file__).resolve().parent.parent
_COMPOSE_FILE = _REPO_ROOT / "docker-compose.yml"
_DOCKERFILE = _REPO_ROOT / "Dockerfile"
_ENV_EXAMPLE = _REPO_ROOT / ".env.example"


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
class _RecordingOCRProvider:
    """Fake provider that records every recognize call for replica attribution."""

    result: OcrRecognitionResult | None = None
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
        if self.result is None:
            raise RuntimeError("recording ocr provider has no result configured")
        return self.result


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


def _api_environment(data_dir: Path) -> dict[str, str]:
    """Environment for the Compose `api` role: worker disabled."""
    return {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_DATA_DIR": str(data_dir),
        "BID_AGENT_ENABLE_OCR_WORKER": "0",
    }


def _worker_environment(data_dir: Path) -> dict[str, str]:
    """Environment for the Compose `worker` role: worker enabled."""
    return {
        "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
        "BID_AGENT_OCR_PROVIDER_KIND": "fake",
        "BID_AGENT_DATA_DIR": str(data_dir),
        "BID_AGENT_ENABLE_OCR_WORKER": "1",
        "BID_AGENT_OCR_WORKER_POLL_INTERVAL_SECONDS": "0.01",
    }


def _seed_pending_ocr_task(*, data_dir: Path) -> tuple[str, str, str]:
    """Create a project, upload a scanned PDF and leave a PENDING OCR task behind."""
    app = create_deployment_app(
        data_dir=data_dir,
        environment=_api_environment(data_dir),
    )
    with TestClient(app) as client:
        project_response = client.post(
            "/v1/projects",
            json={
                "name": "Compose rehearsal project",
                "data_level": "PUBLIC",
                "deployment_mode": "PUBLIC_DEMO",
            },
        )
        assert project_response.status_code == 200, _response_json(project_response)
        project_id = cast(str, _response_json(project_response)["project_id"])

        upload_response = client.post(
            f"/v1/projects/{project_id}/documents",
            files={"file": ("scan.pdf", _scanned_pdf(), "application/pdf")},
        )
        assert upload_response.status_code == 200, _response_json(upload_response)
        document_id = cast(str, _response_json(upload_response)["document"]["document_id"])

        parse_response = client.post(f"/v1/documents/{document_id}/parse")
        assert parse_response.status_code == 200, _response_json(parse_response)
        assert _response_json(parse_response)["parse_task"]["error_type"] == "OCR_REQUIRED"

        task_response = client.post(
            f"/v1/documents/{document_id}/ocr-tasks",
            headers={"Idempotency-Key": "compose-rehearsal-key"},
        )
        assert task_response.status_code == 200, _response_json(task_response)
        task_id = cast(str, _response_json(task_response)["ocr_task"]["task_id"])
    return project_id, document_id, task_id


def _build_replica(
    *,
    data_dir: Path,
    provider: OCRProvider,
    worker_id: str,
    lease_seconds: int = 60,
) -> OcrTaskWorker:
    """Build a worker replica against the shared data directory, as Compose would."""
    app = create_deployment_app(
        data_dir=data_dir,
        environment=_api_environment(data_dir),
    )
    bundle = cast(Any, app.state.bundle)
    return OcrTaskWorker(
        document_repository=bundle.document_repository,
        project_repository=bundle.project_repository,
        policy_engine=bundle.policy_engine,
        document_service_config=bundle.document_service_config,
        document_parser=bundle.document_parser,
        ocr_provider=provider,
        config=OcrWorkerConfig(
            poll_interval_seconds=0.01,
            lease_seconds=lease_seconds,
            max_attempts=3,
        ),
        worker_id=worker_id,
    )


def test_migration_step_initialises_a_fresh_database(tmp_path: Path) -> None:
    data_dir = tmp_path / "fresh"

    result = run_migration(data_dir=data_dir)

    assert result["schema_version"] == SCHEMA_VERSION
    assert result["result"] == "succeeded"
    assert result["database_filename"] == DATABASE_FILENAME
    assert resolve_database_path(data_dir).exists()
    # The migration summary is log-facing: it must not carry absolute paths.
    assert str(data_dir) not in json.dumps(result)


def test_migration_step_is_idempotent(tmp_path: Path) -> None:
    data_dir = tmp_path / "repeat"

    first = run_migration(data_dir=data_dir)
    second = run_migration(data_dir=data_dir)

    assert first == second


def test_migration_cli_runs_as_a_standalone_container_command(tmp_path: Path) -> None:
    data_dir = tmp_path / "cli"

    completed = subprocess.run(
        [sys.executable, "-m", "cli.migrate", "--data-dir", str(data_dir)],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["schema_version"] == SCHEMA_VERSION
    assert resolve_database_path(data_dir).exists()


def test_api_role_and_worker_role_have_independent_lifecycles(tmp_path: Path) -> None:
    data_dir = tmp_path / "roles"
    run_migration(data_dir=data_dir)

    api_app = create_deployment_app(
        data_dir=data_dir,
        environment=_api_environment(data_dir),
    )
    worker_app = create_deployment_app(
        data_dir=data_dir,
        environment=_worker_environment(data_dir),
    )

    with TestClient(api_app) as api_client:
        api_ready = _response_json(api_client.get("/ready"))
        assert api_ready["status"] == "ready"
        assert api_ready["database"] == "ok"
        assert api_ready["ocr_worker"]["enabled"] is False
        assert api_app.state.ocr_worker is None

        with TestClient(worker_app) as worker_client:
            worker_ready = _response_json(worker_client.get("/ready"))
            assert worker_ready["ocr_worker"]["enabled"] is True
            assert worker_ready["ocr_worker"]["running"] is True
            assert worker_ready["ocr_worker"]["last_error_type"] is None

        # Stopping the worker role must not affect the API role.
        assert _response_json(api_client.get("/health"))["status"] == "ok"
        assert _response_json(api_client.get("/ready"))["ocr_worker"]["enabled"] is False

    stopped = cast(Any, worker_app.state.ocr_worker).runtime_status()
    assert stopped.running is False
    assert stopped.stop_requested is True


def test_two_worker_replicas_claim_the_same_task_exactly_once(tmp_path: Path) -> None:
    data_dir = tmp_path / "replicas"
    run_migration(data_dir=data_dir)
    project_id, document_id, task_id = _seed_pending_ocr_task(data_dir=data_dir)

    result = _ocr_result(
        document_id=document_id,
        task_id=task_id,
        block_text="Replica OCR text",
        block_id="replica-block",
    )
    provider_a = _RecordingOCRProvider(result=result)
    provider_b = _RecordingOCRProvider(result=result)
    replica_a = _build_replica(data_dir=data_dir, provider=provider_a, worker_id="worker-a")
    replica_b = _build_replica(data_dir=data_dir, provider=provider_b, worker_id="worker-b")

    processed = [replica_a.run_once(), replica_b.run_once()]

    assert sorted(processed) == [0, 1]
    assert len(provider_a.requests) + len(provider_b.requests) == 1

    task = replica_a.document_repository.get_ocr_task(project_id=project_id, task_id=task_id)
    assert task is not None
    assert task.status is OcrTaskStatus.SUCCEEDED
    assert task.attempt_count == 1
    assert task.lease_owner is None

    blocks = replica_a.document_repository.list_blocks(
        project_id=project_id,
        document_id=document_id,
    )
    assert [block.text for block in blocks] == ["Replica OCR text"]


def test_crashed_replica_lease_is_taken_over_after_restart(tmp_path: Path) -> None:
    data_dir = tmp_path / "takeover"
    run_migration(data_dir=data_dir)
    project_id, document_id, task_id = _seed_pending_ocr_task(data_dir=data_dir)

    provider_a = _RecordingOCRProvider()
    crashed = _build_replica(data_dir=data_dir, provider=provider_a, worker_id="worker-crashed")
    # Simulate a container killed mid-flight: the lease is claimed but already expired.
    assert crashed.document_repository.claim_ocr_task_running(
        project_id=project_id,
        task_id=task_id,
        lease_owner=crashed.worker_id,
        lease_seconds=0,
    )

    provider_b = _RecordingOCRProvider(
        result=_ocr_result(
            document_id=document_id,
            task_id=task_id,
            block_text="Recovered after restart",
            block_id="recovered-block",
        )
    )
    restarted = _build_replica(data_dir=data_dir, provider=provider_b, worker_id="worker-restarted")

    assert restarted.run_once() == 1
    assert len(provider_b.requests) == 1

    task = restarted.document_repository.get_ocr_task(project_id=project_id, task_id=task_id)
    assert task is not None
    assert task.status is OcrTaskStatus.SUCCEEDED
    # The takeover consumed a second attempt on top of the crashed claim.
    assert task.attempt_count == 2

    blocks = restarted.document_repository.list_blocks(
        project_id=project_id,
        document_id=document_id,
    )
    assert [block.text for block in blocks] == ["Recovered after restart"]


def test_fenced_replica_cannot_complete_a_task_it_no_longer_owns(tmp_path: Path) -> None:
    data_dir = tmp_path / "fencing"
    run_migration(data_dir=data_dir)
    project_id, document_id, task_id = _seed_pending_ocr_task(data_dir=data_dir)

    provider = _RecordingOCRProvider()
    stale = _build_replica(data_dir=data_dir, provider=provider, worker_id="worker-stale")
    repository = stale.document_repository

    assert repository.claim_ocr_task_running(
        project_id=project_id,
        task_id=task_id,
        lease_owner="worker-stale",
        lease_seconds=0,
    )
    assert repository.takeover_ocr_task_running(
        project_id=project_id,
        task_id=task_id,
        lease_owner="worker-current",
        lease_seconds=60,
        max_attempts=3,
    )

    # The fenced replica must not win a late claim or takeover on the live lease.
    assert (
        repository.claim_ocr_task_running(
            project_id=project_id,
            task_id=task_id,
            lease_owner="worker-stale",
            lease_seconds=60,
        )
        is None
    )
    assert (
        repository.takeover_ocr_task_running(
            project_id=project_id,
            task_id=task_id,
            lease_owner="worker-stale",
            lease_seconds=60,
            max_attempts=3,
        )
        is None
    )

    task = repository.get_ocr_task(project_id=project_id, task_id=task_id)
    assert task is not None
    assert task.status is OcrTaskStatus.RUNNING
    assert task.lease_owner == "worker-current"
    assert not provider.requests
    assert not repository.list_blocks(project_id=project_id, document_id=document_id)


def _load_compose() -> dict[str, Any]:
    """Parse docker-compose.yml. PyYAML is transitive, so skip when unavailable."""
    yaml = pytest.importorskip("yaml", reason="PyYAML is not a declared dev dependency")
    parsed = yaml.safe_load(_COMPOSE_FILE.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    return cast(dict[str, Any], parsed)


def test_compose_file_is_valid_yaml_with_the_three_deployment_roles() -> None:
    compose = _load_compose()

    services = compose["services"]
    assert sorted(services) == ["api", "migrate", "worker"]
    # A single shared volume is what makes leases visible across replicas.
    assert sorted(compose["volumes"]) == ["bid-agent-data"]


def test_compose_migration_runs_once_and_gates_the_other_roles() -> None:
    services = _load_compose()["services"]

    migrate = services["migrate"]
    assert migrate["command"] == ["python", "-m", "cli.migrate"]
    assert migrate["restart"] == "no"

    for role in ("api", "worker"):
        condition = services[role]["depends_on"]["migrate"]["condition"]
        assert condition == "service_completed_successfully", role


def test_compose_assigns_the_worker_role_to_exactly_one_service() -> None:
    services = _load_compose()["services"]

    assert services["api"]["environment"]["BID_AGENT_ENABLE_OCR_WORKER"] == "0"
    assert services["worker"]["environment"]["BID_AGENT_ENABLE_OCR_WORKER"] == "1"

    # Only the API role publishes a host port; worker replicas must not collide.
    assert services["api"]["ports"] == ["127.0.0.1:8000:8000"]
    assert "ports" not in services["worker"]
    assert "ports" not in services["migrate"]


def test_compose_shares_one_data_volume_across_every_role() -> None:
    services = _load_compose()["services"]

    mount = "bid-agent-data:/var/lib/bid-agent"
    for role in ("migrate", "api", "worker"):
        assert services[role]["volumes"] == [mount], role
        assert services[role]["environment"]["BID_AGENT_DATA_DIR"] == "/var/lib/bid-agent", role


def test_compose_probes_match_the_application_endpoints() -> None:
    services = _load_compose()["services"]

    api_probe = " ".join(services["api"]["healthcheck"]["test"])
    worker_probe = " ".join(services["worker"]["healthcheck"]["test"])

    assert "/health" in api_probe
    assert "/ready" in worker_probe
    assert "healthcheck" not in services["migrate"]
    for role in ("api", "worker"):
        assert services[role]["restart"] == "unless-stopped", role


def test_dockerfile_copies_every_package_the_container_commands_import() -> None:
    dockerfile = _DOCKERFILE.read_text(encoding="utf-8")

    copied = {
        part
        for line in dockerfile.splitlines()
        if line.startswith("COPY ")
        for part in line.removeprefix("COPY ").split()[:-1]
    }
    # pyproject packaging plus both container entrypoints depend on these paths.
    for required in ("pyproject.toml", "README.md", "api", "application", "cli", "domain"):
        assert required in copied, required
    for path in copied:
        assert (_REPO_ROOT / path).exists(), f"Dockerfile COPYs missing path {path}"


def test_deployment_files_do_not_embed_credentials() -> None:
    compose = _COMPOSE_FILE.read_text(encoding="utf-8")
    dockerfile = _DOCKERFILE.read_text(encoding="utf-8")
    env_example = _ENV_EXAMPLE.read_text(encoding="utf-8")

    for content in (compose, dockerfile):
        assert "BID_AGENT_OCR_API_KEY" not in content
    # The template may name the variable but must never assign a value to it.
    assert "# BID_AGENT_OCR_API_KEY=" in env_example
    for line in env_example.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        assert "API_KEY" not in key, f"{key} must not be assigned in the template"
        assert "SECRET" not in key.upper(), f"{key} must not be assigned in the template"
        assert "PASSWORD" not in key.upper(), f"{key} must not be assigned in the template"
        assert value == value.strip()
