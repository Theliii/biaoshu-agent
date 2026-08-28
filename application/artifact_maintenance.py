"""Background maintenance for generated artifact storage."""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Event, Thread

from .export_artifact_lifecycle import ExportArtifactLifecycleService


@dataclass(slots=True)
class ArtifactMaintenanceWorker:
    lifecycle: ExportArtifactLifecycleService
    poll_interval_seconds: float = 300.0
    _stop: Event = field(init=False, repr=False)
    _thread: Thread | None = field(init=False, default=None, repr=False)

    def __post_init__(self) -> None:
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll interval must be positive")
        self._stop = Event()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = Thread(target=self._run, name="artifact-maintenance", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=min(self.poll_interval_seconds, 5.0) + 1.0)
            self._thread = None

    def run_once(self) -> object:
        return self.lifecycle.reconcile_all()

    def _run(self) -> None:
        while not self._stop.wait(self.poll_interval_seconds):
            self.run_once()
