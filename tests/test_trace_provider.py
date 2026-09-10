from __future__ import annotations

import json
import urllib.request
from typing import Any, cast

import pytest

from domain import (
    DataLevel,
    DeploymentMode,
    ExecutionContext,
    ExportApprovalPolicy,
    NetworkEgressPolicy,
    ProviderKind,
    RetentionPolicy,
    TracingPolicy,
)
from providers import HttpTraceProvider, HttpTraceProviderConfig, TraceEvent


def _execution_context() -> ExecutionContext:
    return ExecutionContext(
        project_id="proj_trace_provider",
        request_id="req_trace_provider",
        mode=DeploymentMode.PUBLIC_DEMO,
        data_level=DataLevel.PUBLIC,
        allowed_providers=(ProviderKind.TRACE,),
        network_egress_policy=NetworkEgressPolicy.PUBLIC_AND_INTERNAL,
        tracing_policy=TracingPolicy.PUBLIC_ALLOWED,
        export_approval_policy=ExportApprovalPolicy.OPTIONAL,
        retention_policy=RetentionPolicy(7),
    )


def test_http_trace_provider_posts_metadata_only_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _urlopen(request: urllib.request.Request, timeout: float) -> _FakeHttpResponse:
        captured["timeout"] = timeout
        captured["headers"] = dict(request.header_items())
        captured["payload"] = json.loads(cast(bytes, request.data).decode("utf-8"))
        return _FakeHttpResponse()

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    provider = HttpTraceProvider(
        HttpTraceProviderConfig(
            endpoint="https://trace.example.test",
            provider_name="http-trace",
            timeout_seconds=5.0,
            headers={"x-bid-agent-env": "test"},
            auth_token="trace-token-for-tests",
            protocol="http",
        )
    )

    provider.emit(
        TraceEvent(
            execution_context=_execution_context(),
            name="retrieval.search",
            attributes={"candidate_count": 3, "cached": False},
        )
    )

    assert captured["timeout"] == 5.0
    assert captured["headers"]["Authorization"] == "Bearer trace-token-for-tests"
    assert captured["headers"]["X-bid-agent-trace-protocol"] == "http"
    assert captured["headers"]["X-bid-agent-env"] == "test"
    payload = captured["payload"]
    assert payload["protocol"] == "http"
    assert payload["provider_name"] == "http-trace"
    assert payload["event"] == {
        "name": "retrieval.search",
        "project_id": "proj_trace_provider",
        "request_id": "req_trace_provider",
        "attribute_keys": ["cached", "candidate_count"],
        "mode": "PUBLIC_DEMO",
        "data_level": "PUBLIC",
    }


def test_http_trace_provider_swallows_transport_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _urlopen(request: urllib.request.Request, timeout: float) -> _FakeHttpResponse:
        del request, timeout
        raise TimeoutError("timeout")

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    provider = HttpTraceProvider(
        HttpTraceProviderConfig(
            endpoint="https://trace.example.test",
            provider_name="http-trace",
            timeout_seconds=5.0,
            headers={"x-bid-agent-env": "test"},
            auth_token="trace-token-for-tests",
            protocol="http",
        )
    )

    provider.emit(TraceEvent(execution_context=_execution_context(), name="retrieval.search"))


class _FakeHttpResponse:
    status = 202

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: object) -> None:
        del args

    def read(self) -> bytes:
        return b"{}"
