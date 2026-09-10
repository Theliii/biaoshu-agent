"""Metadata-only trace providers."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from math import isfinite
from urllib.parse import urlparse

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


@dataclass(frozen=True, slots=True)
class HttpTraceProviderConfig:
    """Configuration for the repo-defined remote trace HTTP contract."""

    endpoint: str
    provider_name: str
    timeout_seconds: float
    headers: dict[str, str]
    auth_token: str
    protocol: str = "http"

    def __post_init__(self) -> None:
        endpoint = self.endpoint.strip().rstrip("/")
        provider_name = self.provider_name.strip()
        auth_token = self.auth_token.strip()
        protocol = self.protocol.strip().lower()
        if not endpoint:
            raise ValueError("trace endpoint configuration is required")
        if not provider_name:
            raise ValueError("trace provider name configuration is required")
        if not auth_token:
            raise ValueError("trace auth token configuration is required")
        if not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("trace timeout configuration must be positive and finite")
        if protocol not in {"http", "otlp"}:
            raise ValueError("trace protocol must be http or otlp")
        for name, value in self.headers.items():
            if name.lower() in {"authorization", "proxy-authorization"}:
                raise ValueError("trace headers must not include authorization headers")
            if not name.strip() or not value.strip():
                raise ValueError("trace headers configuration is invalid")
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("trace endpoint scheme must be http or https")
        if not parsed.netloc:
            raise ValueError("trace endpoint must include a host")
        object.__setattr__(self, "endpoint", endpoint)
        object.__setattr__(self, "provider_name", provider_name)
        object.__setattr__(self, "auth_token", auth_token)
        object.__setattr__(self, "protocol", protocol)
        object.__setattr__(self, "headers", dict(self.headers))


@dataclass(frozen=True, slots=True)
class HttpTraceProvider:
    """Remote trace adapter that emits only repo-approved metadata."""

    config: HttpTraceProviderConfig

    @property
    def provider_name(self) -> str:
        return self.config.provider_name

    @property
    def endpoint(self) -> str:
        return self.config.endpoint

    def emit(self, event: TraceEvent) -> None:
        request = urllib.request.Request(
            self.config.endpoint,
            data=self._build_request_body(event=event),
            method="POST",
            headers=self._request_headers(),
        )
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout_seconds) as response:
                status = getattr(response, "status", 200)
                if status < 200 or status >= 300:
                    return
                response.read()
        except (TimeoutError, urllib.error.URLError, OSError, RuntimeError, ValueError):
            return

    def _build_request_body(self, *, event: TraceEvent) -> bytes:
        summary = _summary(event)
        payload = {
            "protocol": self.config.protocol,
            "provider_name": self.config.provider_name,
            "event": {
                "name": summary.name,
                "project_id": summary.project_id,
                "request_id": summary.request_id,
                "attribute_keys": list(summary.attribute_keys),
                "mode": event.execution_context.mode.value,
                "data_level": event.execution_context.data_level.value,
            },
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")

    def _request_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.config.auth_token}",
            "X-Bid-Agent-Trace-Protocol": self.config.protocol,
        }
        headers.update(self.config.headers)
        return headers


def _summary(event: TraceEvent) -> TraceEventSummary:
    return TraceEventSummary(
        name=event.name,
        project_id=event.execution_context.project_id,
        request_id=event.execution_context.request_id,
        attribute_keys=tuple(sorted(event.attributes)),
    )
