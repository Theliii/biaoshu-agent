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
from providers import (
    EmbeddingRequest,
    HttpEmbeddingProvider,
    HttpEmbeddingProviderConfig,
    ProviderError,
)


def _execution_context() -> ExecutionContext:
    return ExecutionContext(
        project_id="proj_embedding_provider",
        request_id="req_embedding_provider",
        mode=DeploymentMode.PUBLIC_DEMO,
        data_level=DataLevel.PUBLIC,
        allowed_providers=(ProviderKind.EMBEDDING,),
        network_egress_policy=NetworkEgressPolicy.PUBLIC_AND_INTERNAL,
        tracing_policy=TracingPolicy.PUBLIC_ALLOWED,
        export_approval_policy=ExportApprovalPolicy.OPTIONAL,
        retention_policy=RetentionPolicy(7),
    )


def test_http_embedding_provider_posts_repo_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _urlopen(request: urllib.request.Request, timeout: float) -> _FakeHttpResponse:
        captured["timeout"] = timeout
        captured["headers"] = dict(request.header_items())
        captured["payload"] = json.loads(cast(bytes, request.data).decode("utf-8"))
        return _FakeHttpResponse(
            {
                "model_name": "remote-embedding",
                "vectors": [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]],
                "input_tokens": 5,
                "latency_ms": 12,
            }
        )

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    provider = _http_provider(dimensions=3)

    response = provider.embed(
        EmbeddingRequest(
            execution_context=_execution_context(),
            input_texts=("公开招标", "技术参数"),
            model_name="embedding-model",
        )
    )

    assert response.model_name == "remote-embedding"
    assert response.vectors == ((0.1, 0.2, 0.3), (0.4, 0.5, 0.6))
    assert response.input_tokens == 5
    assert captured["timeout"] == 5.0
    assert captured["headers"]["Authorization"] == "Bearer embedding-token-for-tests"
    assert captured["headers"]["X-bid-agent-provider"] == "embedding"
    payload = captured["payload"]
    assert payload["operation"] == "embed"
    assert payload["input_texts"] == ["公开招标", "技术参数"]
    assert payload["execution_context"] == {
        "project_id": "proj_embedding_provider",
        "request_id": "req_embedding_provider",
        "mode": "PUBLIC_DEMO",
        "data_level": "PUBLIC",
    }


def test_http_embedding_provider_rejects_dimension_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _urlopen(request: urllib.request.Request, timeout: float) -> _FakeHttpResponse:
        del request, timeout
        return _FakeHttpResponse({"vectors": [[0.1, 0.2]]})

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    provider = _http_provider(dimensions=3)

    with pytest.raises(ProviderError, match="invalid vector dimension"):
        provider.embed(
            EmbeddingRequest(
                execution_context=_execution_context(),
                input_texts=("公开招标",),
                model_name="embedding-model",
            )
        )


def _http_provider(*, dimensions: int) -> HttpEmbeddingProvider:
    return HttpEmbeddingProvider(
        HttpEmbeddingProviderConfig(
            endpoint="https://embedding.example.test",
            model_name="embedding-model",
            tenant_id="tenant-a",
            auth_token="embedding-token-for-tests",
            vendor_key="embedding-vendor-for-tests",
            timeout_seconds=5.0,
            dimensions=dimensions,
        )
    )


class _FakeHttpResponse:
    status = 200

    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: object) -> None:
        del args

    def read(self) -> bytes:
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")
