"""Small durable in-process worker for Contract-based asynchronous tasks."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event, Thread

from domain import ProviderFailureClass
from infrastructure import TaskRepository

from .provider_contract import classify_provider_error, redact_provider_log

logger = logging.getLogger(__name__)
TaskHandler = Callable[[sqlite3.Row, int], dict[str, object] | None]


@dataclass(slots=True)
class TaskWorker:
    repository: TaskRepository
    handlers: dict[str, TaskHandler]
    poll_interval_seconds: float = 0.5
    max_retry_delay_seconds: int = 300
    lease_seconds: int = 300
    _stop: Event = field(default_factory=Event, init=False, repr=False)
    _thread: Thread | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if (
            self.poll_interval_seconds <= 0
            or self.max_retry_delay_seconds < 0
            or self.lease_seconds <= 0
        ):
            raise ValueError("invalid worker configuration")

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = Thread(target=self._run, name="task-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def run_once(self) -> int:
        rows = self.repository.list_ready(limit=16)
        processed = 0
        for row in rows:
            task_id = str(row["task_id"])
            if not self.repository.claim(task_id=task_id, lease_seconds=self.lease_seconds):
                continue
            processed += 1
            lease = self.repository.lease(task_id=task_id)
            if lease is not None:
                self._execute(row, lease_owner=lease[0], lease_version=lease[1])
        return processed

    def _execute(self, row: sqlite3.Row, *, lease_owner: str, lease_version: int) -> None:
        task_id = str(row["task_id"])
        task_type = str(row["task_type"])
        handler = self.handlers.get(task_type)
        if handler is None:
            self.repository.fail(
                task_id=task_id,
                error_code="TASK_HANDLER_NOT_CONFIGURED",
                lease_owner=lease_owner,
                lease_version=lease_version,
            )
            return
        try:
            checkpoint = handler(row, int(row["attempt_count"]))
        except Exception as exc:
            error = classify_provider_error(exc)
            if error.failure_class in {
                ProviderFailureClass.TIMEOUT,
                ProviderFailureClass.TRANSIENT,
            }:
                if int(row["attempt_count"]) >= int(row["max_attempts"]):
                    self.repository.fail(
                        task_id=task_id,
                        error_code="TASK_RETRY_EXHAUSTED",
                        lease_owner=lease_owner,
                        lease_version=lease_version,
                    )
                else:
                    delay = min(
                        2 ** max(int(row["attempt_count"]) - 1, 0),
                        self.max_retry_delay_seconds,
                    )
                    self.repository.retry(
                        task_id=task_id,
                        error_code=error.code,
                        delay_seconds=delay,
                        lease_owner=lease_owner,
                        lease_version=lease_version,
                    )
            else:
                self.repository.fail(
                    task_id=task_id,
                    error_code=error.code,
                    lease_owner=lease_owner,
                    lease_version=lease_version,
                )
            logger.warning(
                "async task provider call failed",
                extra=redact_provider_log(
                    {"task_id": task_id, "operation": task_type, "error_code": error.code}
                ),
            )
            return
        if self.repository.is_cancel_requested(task_id=task_id):
            self.repository.cancel(task_id=task_id)
            return
        self.repository.complete(
            task_id=task_id,
            checkpoint=checkpoint,
            lease_owner=lease_owner,
            lease_version=lease_version,
        )

    def _run(self) -> None:
        while not self._stop.is_set():
            if self.run_once() == 0:
                self._stop.wait(self.poll_interval_seconds)
