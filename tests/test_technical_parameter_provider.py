from __future__ import annotations

import json
import urllib.error
import urllib.request
from email.message import Message
from io import BytesIO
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
    HttpTechnicalParameterLLMProvider,
    HttpTechnicalParameterLLMProviderConfig,
    LLMRequest,
    LLMResponse,
    ProviderError,
    ProviderTimeoutError,
)


def _execution_context() -> ExecutionContext:
    return ExecutionContext(
        project_id="proj_technical_parameter_provider",
        request_id="req_technical_parameter_provider",
        mode=DeploymentMode.PUBLIC_DEMO,
        data_level=DataLevel.PUBLIC,
        allowed_providers=(ProviderKind.LLM,),
        network_egress_policy=NetworkEgressPolicy.PUBLIC_AND_INTERNAL,
        tracing_policy=TracingPolicy.PUBLIC_ALLOWED,
        export_approval_policy=ExportApprovalPolicy.OPTIONAL,
        retention_policy=RetentionPolicy(7),
    )


def test_http_technical_parameter_provider_posts_stable_contract_and_validates_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    content = {
        "parameters": [
            {
                "name": "CPU核心数",
                "expected_value": 8,
                "operator": ">=",
                "unit": "核",
                "category": "performance",
                "normalized_text": "CPU核心数 >= 8核",
                "source_refs": [
                    {
                        "document_id": "doc_technical_parameter_provider",
                        "page_number": 1,
                        "block_id": "block-1",
                        "quote": "CPU核心数不低于8核。",
                    }
                ],
                "confidence": 0.9,
                "needs_review": False,
            }
        ]
    }

    def _urlopen(request: urllib.request.Request, timeout: float) -> _FakeHttpResponse:
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["headers"] = dict(request.header_items())
        captured["body"] = json.loads(cast(bytes, request.data).decode("utf-8"))
        return _FakeHttpResponse(
            {
                "content": content,
                "model_name": "remote-technical-v1",
                "prompt_tokens": 11,
                "completion_tokens": 22,
                "total_tokens": 33,
                "latency_ms": 44,
            }
        )

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    provider = _http_provider()

    response = provider.generate(
        LLMRequest(
            execution_context=_execution_context(),
            system_prompt="system prompt",
            user_prompt=(
                "TEXT_BLOCKS:\n\n"
                "[doc_technical_parameter_provider|page=1|block=block-1|type=paragraph]\n"
                "CPU核心数不低于8核。"
            ),
            model_name="request-side-model",
            response_schema={"type": "object"},
            prompt_version="technical-parameters-v1",
            response_schema_name="TechnicalParameterList",
            temperature=0.0,
            timeout_seconds=2.5,
            max_output_tokens=1024,
        )
    )

    assert captured["url"] == "https://technical.internal.example.com/v1/extract"
    assert captured["timeout"] == 2.5
    assert captured["headers"]["Authorization"] == "Bearer technical-auth-token"
    assert captured["headers"]["X-bid-agent-tenant-id"] == "tenant-a"
    assert captured["headers"]["X-bid-agent-vendor-key"] == "technical-vendor-key"
    body = captured["body"]
    assert body["operation"] == "extract_technical_parameters"
    assert body["model_name"] == "technical-model"
    assert body["tenant_id"] == "tenant-a"
    assert body["prompt_version"] == "technical-parameters-v1"
    assert body["system_prompt"] == "system prompt"
    assert "CPU核心数不低于8核。" in body["user_prompt"]
    assert body["response_schema_name"] == "TechnicalParameterList"
    assert body["response_schema_json"] == {"type": "object"}
    assert body["execution_context"] == {
        "project_id": "proj_technical_parameter_provider",
        "request_id": "req_technical_parameter_provider",
        "mode": "PUBLIC_DEMO",
        "data_level": "PUBLIC",
    }
    assert response == LLMResponse(
        content=json.dumps(content, ensure_ascii=False, sort_keys=True),
        model_name="remote-technical-v1",
        prompt_tokens=11,
        completion_tokens=22,
        total_tokens=33,
        latency_ms=44,
    )


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (b"not-json", "invalid json"),
        (
            json.dumps({"content": {"parameters": [{"name": "missing-fields"}]}}).encode("utf-8"),
            "invalid technical parameter schema",
        ),
        (
            json.dumps(
                {
                    "content": {
                        "parameters": [
                            {
                                "name": "CPU核心数",
                                "expected_value": 8,
                                "operator": "between",
                                "unit": "核",
                                "category": "performance",
                                "normalized_text": "CPU核心数 between 8核",
                                "source_refs": [
                                    {
                                        "document_id": "doc_technical_parameter_provider",
                                        "page_number": 1,
                                        "block_id": "block-1",
                                        "quote": "CPU核心数不低于8核。",
                                    }
                                ],
                                "confidence": 0.9,
                                "needs_review": False,
                            }
                        ]
                    }
                }
            ).encode("utf-8"),
            "invalid operator",
        ),
        (
            json.dumps(
                {
                    "content": {
                        "parameters": [
                            {
                                "name": "CPU核心数",
                                "expected_value": 8,
                                "operator": ">=",
                                "unit": "核",
                                "category": "illegal",
                                "normalized_text": "CPU核心数 >= 8核",
                                "source_refs": [
                                    {
                                        "document_id": "doc_technical_parameter_provider",
                                        "page_number": 1,
                                        "block_id": "block-1",
                                        "quote": "CPU核心数不低于8核。",
                                    }
                                ],
                                "confidence": 0.9,
                                "needs_review": False,
                            }
                        ]
                    }
                }
            ).encode("utf-8"),
            "invalid category",
        ),
        (json.dumps({"content": []}).encode("utf-8"), "invalid response"),
    ],
)
def test_http_technical_parameter_provider_rejects_invalid_remote_responses(
    monkeypatch: pytest.MonkeyPatch,
    payload: bytes,
    message: str,
) -> None:
    def _urlopen(request: urllib.request.Request, timeout: float) -> _RawHttpResponse:
        return _RawHttpResponse(payload)

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)

    with pytest.raises(ProviderError, match=message) as exc_info:
        _http_provider().generate(_llm_request("user prompt with sensitive tender body"))

    error_text = str(exc_info.value)
    assert "technical-auth-token" not in error_text
    assert "technical-vendor-key" not in error_text
    assert "sensitive tender body" not in error_text


def test_http_technical_parameter_provider_sanitizes_non_success_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _urlopen(request: urllib.request.Request, timeout: float) -> _RawHttpResponse:
        raise urllib.error.HTTPError(
            "https://technical.internal.example.com/v1/extract?token=technical-auth-token",
            500,
            "server failed",
            Message(),
            BytesIO(b"raw provider response with technical-vendor-key and prompt"),
        )

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)

    with pytest.raises(
        ProviderError,
        match="technical parameter provider request failed",
    ) as exc_info:
        _http_provider().generate(_llm_request("prompt must not leak"))

    error_text = str(exc_info.value)
    assert "technical-auth-token" not in error_text
    assert "technical-vendor-key" not in error_text
    assert "prompt must not leak" not in error_text
    assert "/v1/extract" not in error_text


def test_http_technical_parameter_provider_maps_timeout_and_network_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _timeout(request: urllib.request.Request, timeout: float) -> _RawHttpResponse:
        raise urllib.error.URLError(TimeoutError("socket timed out"))

    monkeypatch.setattr(urllib.request, "urlopen", _timeout)
    with pytest.raises(
        ProviderTimeoutError,
        match="technical parameter provider request timed out",
    ):
        _http_provider().generate(_llm_request("timeout body"))

    def _network(request: urllib.request.Request, timeout: float) -> _RawHttpResponse:
        raise urllib.error.URLError("network failed with technical-auth-token")

    monkeypatch.setattr(urllib.request, "urlopen", _network)
    with pytest.raises(ProviderError, match="network request failed") as exc_info:
        _http_provider().generate(_llm_request("network body"))
    assert "technical-auth-token" not in str(exc_info.value)


def _http_provider() -> HttpTechnicalParameterLLMProvider:
    return HttpTechnicalParameterLLMProvider(
        HttpTechnicalParameterLLMProviderConfig(
            endpoint="https://technical.internal.example.com/v1/extract",
            model_name="technical-model",
            tenant_id="tenant-a",
            auth_token="technical-auth-token",
            vendor_key="technical-vendor-key",
            timeout_seconds=5.0,
        )
    )


def _llm_request(user_prompt: str) -> LLMRequest:
    return LLMRequest(
        execution_context=_execution_context(),
        system_prompt="system",
        user_prompt=user_prompt,
        model_name="request-side-model",
        response_schema={"type": "object"},
        prompt_version="technical-parameters-v1",
        response_schema_name="TechnicalParameterList",
        response_schema_json={"type": "object"},
        timeout_seconds=3.0,
    )


class _FakeHttpResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.status = 200
        self._payload = payload

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        self.close()

    def read(self) -> bytes:
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")

    def close(self) -> None:
        return None


class _RawHttpResponse:
    def __init__(self, payload: bytes, *, status: int = 200) -> None:
        self.status = status
        self._payload = payload

    def __enter__(self) -> _RawHttpResponse:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        self.close()

    def read(self) -> bytes:
        return self._payload

    def close(self) -> None:
        return None
