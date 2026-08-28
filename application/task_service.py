"""Application service for creating and controlling generic asynchronous tasks."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from uuid import uuid4

from domain import (
    DataLevel,
    DeploymentMode,
    ExecutionContext,
    ExportApprovalPolicy,
    NetworkEgressPolicy,
    ProviderKind,
    RetentionPolicy,
    TaskRunStatus,
    TaskType,
    TracingPolicy,
    execution_context_to_json,
)
from infrastructure import TaskRepository


@dataclass(frozen=True, slots=True)
class AsyncTaskService:
    repository: TaskRepository
    max_attempts: int = 3

    def __post_init__(self) -> None:
        if self.max_attempts <= 0:
            raise ValueError("max_attempts must be positive")

    def create(
        self,
        *,
        project_id: str,
        task_type: TaskType,
        requested_by: str,
        request_id: str,
        idempotency_key: str,
        input_snapshot_id: str | None = None,
        input_metadata: dict[str, object] | None = None,
        execution_context: ExecutionContext | None = None,
    ) -> dict[str, object]:
        metadata = input_metadata or {}
        input_hash = _sha256_json(metadata)
        context = execution_context or _default_execution_context(
            project_id=project_id,
            request_id=request_id,
        )
        context_json = execution_context_to_json(context)
        fingerprint = _sha256_json(
            {
                "project_id": project_id,
                "task_type": task_type.value,
                "input_hash": input_hash,
                "input_snapshot_id": input_snapshot_id,
                "execution_context": {
                    key: value for key, value in context_json.items() if key != "request_id"
                },
            }
        )
        row = self.repository.create_if_absent(
            {
                "task_id": f"task_{uuid4().hex}",
                "project_id": project_id,
                "task_type": task_type.value,
                "status": TaskRunStatus.PENDING.value,
                "requested_by": requested_by,
                "request_id": request_id,
                "idempotency_key": idempotency_key,
                "provider_name": None,
                "provider_operation": task_type.value.lower(),
                "input_snapshot_id": input_snapshot_id,
                "input_hash": input_hash,
                "request_fingerprint": fingerprint,
                "execution_context_json": json.dumps(
                    context_json, ensure_ascii=False, sort_keys=True
                ),
                "execution_context_hash": _sha256_json(context_json),
                "checkpoint_json": "{}",
                "max_attempts": self.max_attempts,
            }
        )
        return {key: row[key] for key in row.keys()}

    def cancel(self, *, task_id: str, project_id: str) -> bool:
        row = self.repository.get(task_id=task_id, project_id=project_id)
        if row is None:
            return False
        return self.repository.request_cancel(task_id=task_id)

    def recover(self, *, task_id: str, project_id: str) -> bool:
        row = self.repository.get(task_id=task_id, project_id=project_id)
        if row is None or row["status"] not in {
            TaskRunStatus.STALE.value,
            TaskRunStatus.FAILED.value,
        }:
            return False
        return self.repository.requeue(task_id=task_id)


def _sha256_json(value: object) -> str:
    canonical = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _default_execution_context(
    *,
    project_id: str,
    request_id: str,
) -> ExecutionContext:
    return ExecutionContext(
        project_id=project_id,
        request_id=request_id,
        mode=DeploymentMode.PUBLIC_DEMO,
        data_level=DataLevel.PUBLIC,
        allowed_providers=(ProviderKind.OCR, ProviderKind.LLM, ProviderKind.EMBEDDING),
        network_egress_policy=NetworkEgressPolicy.PUBLIC_AND_INTERNAL,
        tracing_policy=TracingPolicy.PUBLIC_ALLOWED,
        export_approval_policy=ExportApprovalPolicy.OPTIONAL,
        retention_policy=RetentionPolicy(1),
    )
