"""Background worker for OCR task execution."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from uuid import uuid4

from domain import ExecutionContext, PolicyEngine, ProviderKind, execution_context_from_json
from domain.document import OcrTaskStatus, OcrTaskView
from infrastructure import ProjectRepository
from infrastructure.document_repository import (
    RUN_LEASE_SECONDS_DEFAULT,
    RUN_MAX_ATTEMPTS_DEFAULT,
    DocumentRepository,
    RunLeaseLostError,
)
from providers.document_parser import LocalDocumentParserProvider
from providers.interfaces import OCRProvider

from .document_service import DocumentParsingService, DocumentServiceConfig
from .security_validation import (
    DataRetention,
    DeploymentScope,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OcrWorkerConfig:
    poll_interval_seconds: float = 1.0
    batch_size: int = 16
    lease_seconds: int = RUN_LEASE_SECONDS_DEFAULT
    max_attempts: int = RUN_MAX_ATTEMPTS_DEFAULT

    def __post_init__(self) -> None:
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be positive")
        if self.batch_size <= 0:
            raise ValueError("batch_size must be positive")
        if self.lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        if self.lease_seconds <= self.poll_interval_seconds:
            raise ValueError("lease_seconds must be greater than poll_interval_seconds")
        if self.max_attempts <= 0:
            raise ValueError("max_attempts must be positive")


@dataclass(frozen=True, slots=True)
class OcrWorkerRuntimeStatus:
    worker_id: str
    running: bool
    thread_alive: bool
    stop_requested: bool
    last_error_type: str | None


@dataclass(slots=True)
class OcrTaskWorker:
    document_repository: DocumentRepository
    project_repository: ProjectRepository
    policy_engine: PolicyEngine
    document_service_config: DocumentServiceConfig
    document_parser: LocalDocumentParserProvider
    ocr_provider: OCRProvider
    config: OcrWorkerConfig = field(default_factory=OcrWorkerConfig)
    worker_id: str = field(default_factory=lambda: f"ocr_worker_{uuid4().hex}")
    _stop_event: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _thread: threading.Thread | None = field(default=None, init=False, repr=False)
    _thread_error: Exception | None = field(default=None, init=False, repr=False)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread_error = None
        self._thread = threading.Thread(target=self._run_forever, name=self.worker_id, daemon=True)
        self._thread.start()
        logger.info(
            "ocr worker started",
            extra={
                "event": "worker_started",
                "worker_id": self.worker_id,
            },
        )

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5)
            if thread.is_alive():
                logger.warning(
                    "ocr worker stop timed out",
                    extra={
                        "event": "worker_stopped",
                        "worker_id": self.worker_id,
                        "result": "timeout",
                    },
                )
                return
        self._thread = None
        logger.info(
            "ocr worker stopped",
            extra={
                "event": "worker_stopped",
                "worker_id": self.worker_id,
                "result": "stopped",
            },
        )

    def runtime_status(self) -> OcrWorkerRuntimeStatus:
        thread = self._thread
        thread_alive = thread is not None and thread.is_alive()
        return OcrWorkerRuntimeStatus(
            worker_id=self.worker_id,
            running=thread_alive and not self._stop_event.is_set(),
            thread_alive=thread_alive,
            stop_requested=self._stop_event.is_set(),
            last_error_type=type(self._thread_error).__name__
            if self._thread_error is not None
            else None,
        )

    def run_once(self) -> int:
        tasks = self.document_repository.list_ready_ocr_tasks(limit=self.config.batch_size)
        processed = 0
        for task in tasks:
            if self._stop_event.is_set():
                break
            try:
                acquired = self._acquire_task(task.project_id, task.task_id, task.status)
                if acquired is None:
                    continue
                logger.info(
                    "ocr task acquired",
                    extra={
                        "event": "claim" if task.status is OcrTaskStatus.PENDING else "takeover",
                        "task_id": acquired.task_id,
                        "project_id": acquired.project_id,
                        "worker_id": self.worker_id,
                        "lease_version": acquired.attempt_count,
                    },
                )
                execution_context = self._resolve_execution_context(
                    acquired.project_id,
                    acquired.task_id,
                )
                service = self._service_for(acquired.project_id)
                service.run_ocr_task(
                    project_id=acquired.project_id,
                    task_id=acquired.task_id,
                    execution_context=execution_context,
                    lease_owner=self.worker_id,
                )
                logger.info(
                    "ocr task execution completed",
                    extra={
                        "event": "success",
                        "task_id": acquired.task_id,
                        "project_id": acquired.project_id,
                        "worker_id": self.worker_id,
                        "lease_version": acquired.attempt_count,
                    },
                )
                processed += 1
            except RunLeaseLostError:
                logger.info(
                    "ocr task lease lost during execution",
                    extra={
                        "event": "lease_rejected",
                        "task_id": task.task_id,
                        "project_id": task.project_id,
                        "worker_id": self.worker_id,
                        "lease_version": task.attempt_count,
                    },
                )
            except Exception as exc:
                self._thread_error = exc
                logger.error(
                    "ocr worker failed to execute task",
                    extra={
                        "event": "worker_error",
                        "error_type": type(exc).__name__,
                        "task_id": task.task_id,
                        "project_id": task.project_id,
                        "worker_id": self.worker_id,
                    },
                    exc_info=False,
                )
        return processed

    def _run_forever(self) -> None:
        try:
            while not self._stop_event.is_set():
                processed = self.run_once()
                if processed == 0:
                    self._stop_event.wait(self.config.poll_interval_seconds)
        except Exception as exc:
            self._thread_error = exc
            self._stop_event.set()
            logger.error(
                "ocr worker loop crashed",
                extra={
                    "event": "worker_error",
                    "error_type": type(exc).__name__,
                    "worker_id": self.worker_id,
                },
                exc_info=False,
            )

    def _acquire_task(
        self,
        project_id: str,
        task_id: str,
        status: OcrTaskStatus,
    ) -> OcrTaskView | None:
        if status is OcrTaskStatus.PENDING:
            return self.document_repository.claim_ocr_task_running(
                project_id=project_id,
                task_id=task_id,
                lease_owner=self.worker_id,
                lease_seconds=self.config.lease_seconds,
            )
        return self.document_repository.takeover_ocr_task_running(
            project_id=project_id,
            task_id=task_id,
            lease_owner=self.worker_id,
            lease_seconds=self.config.lease_seconds,
            max_attempts=self.config.max_attempts,
        )

    def _resolve_execution_context(self, project_id: str, task_id: str) -> ExecutionContext:
        task = self.document_repository.get_ocr_task(project_id=project_id, task_id=task_id)
        if task is None:
            raise RuntimeError("ocr task was not found after acquisition")
        if task.execution_context_json is not None:
            return execution_context_from_json(task.execution_context_json)
        project = self.project_repository.get_project(project_id=project_id)
        if project is None:
            raise RuntimeError("project was not found while resolving ocr context")
        decision = self.policy_engine.build_execution_context(
            project_id=project.project_id,
            request_id=f"{self.worker_id}:{task_id}",
            data_level=project.data_level,
            requested_mode=project.deployment_mode,
        )
        if not decision.allowed or decision.value is None:
            error = decision.error
            if error is None:
                raise RuntimeError("policy engine denied ocr worker context")
            raise RuntimeError(error.message)
        return decision.value

    def _service_for(self, project_id: str) -> DocumentParsingService:
        project = self.project_repository.get_project(project_id=project_id)
        if project is None:
            raise RuntimeError("project was not found while building ocr service")
        runtime_config = RuntimeSecurityConfig(
            mode=project.deployment_mode,
            providers=(
                ProviderEndpointConfig(
                    kind=ProviderKind.DOCUMENT_PARSER,
                    name=self.document_parser.parser_name,
                    endpoint=self.document_parser.endpoint,
                    deployment_scope=DeploymentScope.PRIVATE,
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                ),
                ProviderEndpointConfig(
                    kind=ProviderKind.OCR,
                    name=self.ocr_provider.provider_name,
                    endpoint=self.ocr_provider.endpoint,
                    deployment_scope=DeploymentScope.PRIVATE,
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                ),
            ),
            private_allowlist=NetworkAllowlist(),
            environment={},
        )
        return DocumentParsingService(
            repository=self.document_repository,
            parser_provider=self.document_parser,
            ocr_provider=self.ocr_provider,
            runtime_security_config=runtime_config,
            config=self.document_service_config,
            policy_engine=self.policy_engine,
        )
