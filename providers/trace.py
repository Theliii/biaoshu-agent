"""Local metadata-only trace providers."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .interfaces import TraceEvent


@dataclass(frozen=True, slots=True)
class TraceEventSummary:
    name: str
    project_id: str
    request_id: str
    attribute_keys: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class NoopTraceProvider:
    provider_name: str = "noop-trace"
    endpoint: str = "local://trace/noop"

    def emit(self, event: TraceEvent) -> None:
        del event


@dataclass(frozen=True, slots=True)
class InMemoryTraceProvider:
    provider_name: str = "memory-trace"
    endpoint: str = "local://trace/memory"
    events: list[TraceEventSummary] = field(default_factory=list, repr=False)

    def emit(self, event: TraceEvent) -> None:
        self.events.append(_summary(event))


@dataclass(frozen=True, slots=True)
class LoggingTraceProvider:
    provider_name: str = "logging-trace"
    endpoint: str = "local://trace/logging"
    logger_name: str = "providers.trace"

    def emit(self, event: TraceEvent) -> None:
        summary = _summary(event)
        try:
            logging.getLogger(self.logger_name).info(
                "trace_event",
                extra={
                    "trace_name": summary.name,
                    "project_id": summary.project_id,
                    "request_id": summary.request_id,
                    "attribute_keys": summary.attribute_keys,
                },
            )
        except (RuntimeError, TypeError, ValueError):
            return


def _summary(event: TraceEvent) -> TraceEventSummary:
    return TraceEventSummary(
        name=event.name,
        project_id=event.execution_context.project_id,
        request_id=event.execution_context.request_id,
        attribute_keys=tuple(sorted(event.attributes)),
    )
