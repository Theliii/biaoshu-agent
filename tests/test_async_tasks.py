from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import cast

from application import AsyncTaskService, ProviderCallContext, ProviderContractError, TaskWorker
from domain import (
    DataLevel,
    DeploymentMode,
    ExecutionContext,
    ExportApprovalPolicy,
    NetworkEgressPolicy,
    ProviderFailureClass,
    ProviderKind,
    RetentionPolicy,
    TaskRunStatus,
    TaskType,
    TracingPolicy,
)
from infrastructure import TaskRepository
from providers import (
    FakeEmbeddingContractProvider,
    FakeLLMContractProvider,
    FakeOCRContractProvider,
    FakeProviderBehavior,
    FakeProviderRegistry,
)


def _repository(tmp_path: Path) -> TaskRepository:
    repository = TaskRepository(tmp_path / "app.sqlite3")
    with sqlite3.connect(repository.db_path) as db:
        db.execute(
            "INSERT INTO projects(project_id,name,data_level,deployment_mode,status) "
            "VALUES ('p1','test','PUBLIC','PUBLIC_DEMO','ACTIVE')"
        )
    return repository


def _context() -> ExecutionContext:
    return ExecutionContext(
        project_id="p1",
        request_id="req-1",
        mode=DeploymentMode.PUBLIC_DEMO,
        data_level=DataLevel.PUBLIC,
        allowed_providers=(ProviderKind.OCR, ProviderKind.LLM, ProviderKind.EMBEDDING),
        network_egress_policy=NetworkEgressPolicy.PUBLIC_AND_INTERNAL,
        tracing_policy=TracingPolicy.PUBLIC_ALLOWED,
        export_approval_policy=ExportApprovalPolicy.OPTIONAL,
        retention_policy=RetentionPolicy(1),
    )


def test_task_idempotency_and_worker_checkpoint_do_not_store_payload(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    service = AsyncTaskService(repository=repository)
    first = service.create(
        project_id="p1",
        task_type=TaskType.LLM,
        requested_by="user-1",
        request_id="req-1",
        idempotency_key="same",
        input_metadata={"snapshot": "snapshot-1"},
    )
    second = service.create(
        project_id="p1",
        task_type=TaskType.LLM,
        requested_by="user-1",
        request_id="req-2",
        idempotency_key="same",
        input_metadata={"snapshot": "snapshot-1"},
    )
    assert first["task_id"] == second["task_id"]

    worker = TaskWorker(
        repository=repository,
        handlers={"LLM": lambda row, attempt: {"checkpoint_id": row["task_id"]}},
    )
    assert worker.run_once() == 1
    row = repository.get(task_id=str(first["task_id"]), project_id="p1")
    assert row is not None
    assert row["status"] == TaskRunStatus.COMPLETED.value
    assert "snapshot-1" not in row["checkpoint_json"]


def test_transient_provider_failure_enters_retry_wait(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    service = AsyncTaskService(repository=repository, max_attempts=2)
    created = service.create(
        project_id="p1",
        task_type=TaskType.OCR,
        requested_by="user-1",
        request_id="req-1",
        idempotency_key="retry",
    )
    worker = TaskWorker(
        repository=repository,
        handlers={
            "OCR": lambda row, attempt: (_ for _ in ()).throw(
                ProviderContractError("PROVIDER_TIMEOUT", ProviderFailureClass.TIMEOUT)
            )
        },
    )
    assert worker.run_once() == 1
    row = repository.get(task_id=str(created["task_id"]), project_id="p1")
    assert row is not None
    assert row["status"] == TaskRunStatus.RETRY_WAIT.value
    assert row["error_code"] == "PROVIDER_TIMEOUT"


def test_idempotency_conflict_is_detected_without_exposing_existing_task(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    service = AsyncTaskService(repository=repository)
    first = service.create(
        project_id="p1",
        task_type=TaskType.LLM,
        requested_by="user-1",
        request_id="req-1",
        idempotency_key="conflict",
        input_metadata={"a": 1, "b": 2},
    )

    try:
        service.create(
            project_id="p1",
            task_type=TaskType.OCR,
            requested_by="user-1",
            request_id="req-2",
            idempotency_key="conflict",
            input_metadata={"b": 2, "a": 1},
        )
    except ValueError as exc:
        assert str(exc) == "IDEMPOTENCY_KEY_CONFLICT"
    else:
        raise AssertionError("expected idempotency conflict")

    row = repository.get(task_id=str(first["task_id"]), project_id="p1")
    assert row is not None
    assert row["task_type"] == TaskType.LLM.value
    assert row["execution_context_json"]
    assert row["execution_context_hash"]
    assert "request_id" in row["execution_context_json"]


def test_old_lease_cannot_write_after_takeover(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    service = AsyncTaskService(repository=repository)
    created = service.create(
        project_id="p1",
        task_type=TaskType.OCR,
        requested_by="user-1",
        request_id="req-1",
        idempotency_key="lease",
    )
    task_id = str(created["task_id"])

    assert repository.claim(task_id=task_id, lease_owner="worker-a", lease_seconds=1)
    old_lease = repository.lease(task_id=task_id)
    assert old_lease == ("worker-a", 1)

    with sqlite3.connect(repository.db_path) as db:
        db.execute(
            "UPDATE task_runs SET lease_expires_at=datetime('now', '-1 seconds') WHERE task_id=?",
            (task_id,),
        )
    assert repository.recover_stale(stale_after_seconds=1) == 1
    assert repository.requeue(task_id=task_id)
    assert repository.claim(task_id=task_id, lease_owner="worker-b", lease_seconds=300)
    new_lease = repository.lease(task_id=task_id)
    assert new_lease == ("worker-b", 3)

    assert not repository.complete(
        task_id=task_id,
        checkpoint={"owner": "old"},
        lease_owner=old_lease[0],
        lease_version=old_lease[1],
    )
    assert repository.complete(
        task_id=task_id,
        checkpoint={"owner": "new"},
        lease_owner=new_lease[0],
        lease_version=new_lease[1],
    )


def test_fake_contract_registry_returns_structured_outputs_without_network() -> None:
    context = ProviderCallContext(execution_context=_context(), timeout_seconds=5, attempt=1)
    registry = FakeProviderRegistry()

    ocr_result = registry.for_operation("ocr").call(
        payload={"document_id": "doc-1"},
        context=context,
    )
    assert ocr_result["document_id"] == "doc-1"
    assert "fake-block-1" in str(ocr_result)

    llm_result = registry.for_operation("llm").call(
        payload={"input_hash": "abc"},
        context=context,
    )
    assert llm_result["result"]
    assert isinstance(registry.llm, FakeLLMContractProvider)

    embedding_result = registry.for_operation("embedding").call(
        payload={"texts": ["one", "two"]},
        context=context,
    )
    assert embedding_result["dimension"] == 4
    assert len(cast(list[object], embedding_result["vectors"])) == 2


def test_fake_contract_provider_failure_is_classified_and_deterministic() -> None:
    context = ProviderCallContext(execution_context=_context(), timeout_seconds=5, attempt=1)
    provider = FakeOCRContractProvider(behavior=FakeProviderBehavior.TIMEOUT)

    try:
        provider.call(payload={"document_id": "doc-1"}, context=context)
    except ProviderContractError as exc:
        assert exc.code == "PROVIDER_TIMEOUT"
        assert exc.failure_class is ProviderFailureClass.TIMEOUT
    else:
        raise AssertionError("expected fake timeout")

    provider.behavior = FakeProviderBehavior.POLICY_DENIED
    try:
        provider.call(payload={"document_id": "doc-1"}, context=context)
    except ProviderContractError as exc:
        assert exc.code == "PROVIDER_POLICY_DENIED"
        assert str(exc.failure_class) == ProviderFailureClass.POLICY_DENIED.value
    else:
        raise AssertionError("expected fake policy denial")


def test_fake_embedding_validates_fixed_dimension_and_unknown_operation() -> None:
    context = ProviderCallContext(execution_context=_context(), timeout_seconds=5, attempt=1)
    provider = FakeEmbeddingContractProvider(dimension=3)
    result = provider.call(payload={"texts": ["one"]}, context=context)
    assert result["dimension"] == 3
    assert result["vectors"] == [[0.0, 0.0, 0.0]]

    try:
        FakeProviderRegistry().for_operation("unknown")
    except ProviderContractError as exc:
        assert exc.code == "PROVIDER_OPERATION_NOT_CONFIGURED"
    else:
        raise AssertionError("expected unknown operation failure")
