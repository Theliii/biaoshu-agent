from __future__ import annotations

import json
import urllib.error
import urllib.request
from email.message import Message
from io import BytesIO
from typing import Any, cast

import pytest

from agents import ScoringAgent, ScoringAgentInput
from agents.schemas import ScoringRunStatus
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
    DETERMINISTIC_SCORING_PROVIDER_ENDPOINT,
    DeterministicScoringLLMProvider,
    HttpScoringLLMProvider,
    HttpScoringLLMProviderConfig,
    LLMRequest,
    LLMResponse,
    ProviderError,
    ProviderRegistry,
    ProviderTimeoutError,
    build_scoring_llm_provider_from_environment,
)


def _execution_context() -> ExecutionContext:
    return ExecutionContext(
        project_id="proj_scoring_provider",
        request_id="req_scoring_provider",
        mode=DeploymentMode.PUBLIC_DEMO,
        data_level=DataLevel.PUBLIC,
        allowed_providers=(ProviderKind.LLM,),
        network_egress_policy=NetworkEgressPolicy.PUBLIC_AND_INTERNAL,
        tracing_policy=TracingPolicy.PUBLIC_ALLOWED,
        export_approval_policy=ExportApprovalPolicy.OPTIONAL,
        retention_policy=RetentionPolicy(7),
    )


def _agent_input(text: str) -> ScoringAgentInput:
    return ScoringAgentInput.model_validate(
        {
            "project_id": "proj_scoring_provider",
            "document_id": "doc_scoring_provider",
            "section_ids": ["block-1"],
            "blocks": [
                {
                    "document_id": "doc_scoring_provider",
                    "page_number": 1,
                    "block_id": "block-1",
                    "text": text,
                    "block_type": "paragraph",
                }
            ],
            "execution_context": _execution_context(),
            "model_name": "deterministic-scoring",
            "prompt_version": "2026-08-27",
            "timeout_seconds": 5.0,
            "max_retries": 0,
        }
    )


def test_deterministic_provider_extracts_scored_lines_from_prompt() -> None:
    agent_input = _agent_input("评分项：开放接口能力 20 分\n评分项：售后响应时效 10分")
    agent = ScoringAgent(provider_registry=ProviderRegistry(public_llm=_provider()))

    result = agent.extract(agent_input)

    assert result.metadata.status is ScoringRunStatus.OK
    assert result.validation_errors == []
    assert [(item.item_name, item.max_score) for item in result.items] == [
        ("开放接口能力", 20),
        ("售后响应时效", 10),
    ]
    first_ref = result.items[0].source_refs[0]
    assert first_ref.document_id == "doc_scoring_provider"
    assert first_ref.page_number == 1
    assert first_ref.block_id == "block-1"
    assert first_ref.quote == "评分项：开放接口能力 20 分"
    assert all(item.needs_review for item in result.items)


def test_deterministic_provider_is_reproducible() -> None:
    agent_input = _agent_input("评分项：开放接口能力 20 分")
    first = ScoringAgent(provider_registry=ProviderRegistry(public_llm=_provider())).extract(
        agent_input
    )
    second = ScoringAgent(provider_registry=ProviderRegistry(public_llm=_provider())).extract(
        agent_input
    )

    assert [item.model_dump(mode="json") for item in first.items] == [
        item.model_dump(mode="json") for item in second.items
    ]


def test_deterministic_provider_returns_no_items_without_scores() -> None:
    agent_input = _agent_input("本节仅描述投标文件的装订要求，不包含评分。")
    agent = ScoringAgent(provider_registry=ProviderRegistry(public_llm=_provider()))

    result = agent.extract(agent_input)

    assert result.metadata.status is ScoringRunStatus.OK
    assert result.items == []


def test_deterministic_provider_emits_schema_valid_json_directly() -> None:
    provider = _provider()
    prompt = (
        "TEXT_BLOCKS:\n\n"
        "[doc_1|page=2|block=b7|type=paragraph]\n"
        "技术方案完整性 15 分\n\n"
        "TABLE_REFERENCES:\n\n"
        "[doc_1|page=3|block=t1|table=scoring]\n"
        "项目 | 分值\n价格分 | 30 分"
    )
    response = provider.generate(_llm_request(prompt))

    payload = json.loads(response.content)
    assert [
        (item["source_refs"][0]["block_id"], item["max_score"]) for item in payload["items"]
    ] == [("b7", 15), ("t1", 30)]
    assert payload["items"][1]["source_refs"][0]["page_number"] == 3


def test_environment_builder_selects_provider_or_disables_scoring() -> None:
    assert build_scoring_llm_provider_from_environment(environment={}) is None
    assert (
        build_scoring_llm_provider_from_environment(
            environment={"BID_AGENT_SCORING_PROVIDER_KIND": "none"}
        )
        is None
    )
    provider = build_scoring_llm_provider_from_environment(
        environment={"BID_AGENT_SCORING_PROVIDER_KIND": "fake"}
    )
    assert isinstance(provider, DeterministicScoringLLMProvider)
    assert provider.endpoint == DETERMINISTIC_SCORING_PROVIDER_ENDPOINT
    for provider_kind in ("local", "heuristic", "local-heuristic"):
        provider = build_scoring_llm_provider_from_environment(
            environment={"BID_AGENT_SCORING_PROVIDER_KIND": provider_kind}
        )
        assert isinstance(provider, DeterministicScoringLLMProvider)


def test_environment_builder_rejects_unsupported_kinds() -> None:
    with pytest.raises(RuntimeError, match="HTTP LLM adapter"):
        build_scoring_llm_provider_from_environment(
            environment={"BID_AGENT_SCORING_PROVIDER_KIND": "http"}
        )
    with pytest.raises(RuntimeError, match="must be fake, local, heuristic"):
        build_scoring_llm_provider_from_environment(
            environment={"BID_AGENT_SCORING_PROVIDER_KIND": "openai"}
        )


def test_http_scoring_provider_posts_stable_contract_and_validates_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    content = {
        "items": [
            {
                "item_name": "开放接口能力",
                "category": "技术",
                "max_score": 20,
                "scoring_rule": "开放接口能力 20 分。",
                "required_evidence": ["接口清单"],
                "source_refs": [
                    {
                        "document_id": "doc_scoring_provider",
                        "page_number": 1,
                        "block_id": "block-1",
                        "quote": "开放接口能力 20 分",
                    }
                ],
                "confidence": 0.9,
                "needs_review": False,
                "validation_errors": [],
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
                "model_name": "remote-scoring-v1",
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
                "TEXT_BLOCKS:\n"
                "[doc_scoring_provider|page=1|block=block-1|type=text]\n"
                "开放接口能力 20 分"
            ),
            model_name="request-side-model",
            response_schema={"type": "object"},
            prompt_version="scoring-v1",
            response_schema_name="ScoreItemList",
            temperature=0.0,
            timeout_seconds=2.5,
            max_output_tokens=1024,
        )
    )

    assert captured["url"] == "https://scoring.internal.example.com/v1/scoring"
    assert captured["timeout"] == 2.5
    assert captured["headers"]["Authorization"] == "Bearer scoring-auth-token"
    assert captured["headers"]["X-bid-agent-tenant-id"] == "tenant-a"
    assert captured["headers"]["X-bid-agent-vendor-key"] == "scoring-vendor-key"
    body = captured["body"]
    assert body["operation"] == "extract_scoring"
    assert body["model_name"] == "scoring-model"
    assert body["tenant_id"] == "tenant-a"
    assert body["prompt_version"] == "scoring-v1"
    assert body["system_prompt"] == "system prompt"
    assert "开放接口能力 20 分" in body["user_prompt"]
    assert body["response_schema_name"] == "ScoreItemList"
    assert body["response_schema_json"] == {"type": "object"}
    assert body["execution_context"] == {
        "project_id": "proj_scoring_provider",
        "request_id": "req_scoring_provider",
        "mode": "PUBLIC_DEMO",
        "data_level": "PUBLIC",
    }
    assert response == LLMResponse(
        content=json.dumps(content, ensure_ascii=False, sort_keys=True),
        model_name="remote-scoring-v1",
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
            json.dumps({"content": {"items": [{"item_name": "missing-fields"}]}}).encode("utf-8"),
            "invalid scoring schema",
        ),
        (json.dumps({"content": []}).encode("utf-8"), "invalid response"),
    ],
)
def test_http_scoring_provider_rejects_invalid_remote_responses(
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
    assert "scoring-auth-token" not in error_text
    assert "scoring-vendor-key" not in error_text
    assert "sensitive tender body" not in error_text


def test_http_scoring_provider_sanitizes_non_success_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _urlopen(request: urllib.request.Request, timeout: float) -> _RawHttpResponse:
        raise urllib.error.HTTPError(
            "https://scoring.internal.example.com/v1/scoring?token=scoring-auth-token",
            500,
            "server failed",
            Message(),
            BytesIO(b"raw provider response with scoring-vendor-key and prompt"),
        )

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)

    with pytest.raises(ProviderError, match="scoring provider request failed") as exc_info:
        _http_provider().generate(_llm_request("prompt must not leak"))

    error_text = str(exc_info.value)
    assert "scoring-auth-token" not in error_text
    assert "scoring-vendor-key" not in error_text
    assert "prompt must not leak" not in error_text
    assert "/v1/scoring" not in error_text


def test_http_scoring_provider_maps_timeout_and_network_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _timeout(request: urllib.request.Request, timeout: float) -> _RawHttpResponse:
        raise urllib.error.URLError(TimeoutError("socket timed out"))

    monkeypatch.setattr(urllib.request, "urlopen", _timeout)
    with pytest.raises(ProviderTimeoutError, match="scoring provider request timed out"):
        _http_provider().generate(_llm_request("timeout body"))

    def _network(request: urllib.request.Request, timeout: float) -> _RawHttpResponse:
        raise urllib.error.URLError("network failed with scoring-auth-token")

    monkeypatch.setattr(urllib.request, "urlopen", _network)
    with pytest.raises(ProviderError, match="network request failed") as exc_info:
        _http_provider().generate(_llm_request("network body"))
    assert "scoring-auth-token" not in str(exc_info.value)


def _provider() -> DeterministicScoringLLMProvider:
    return DeterministicScoringLLMProvider()


def _http_provider() -> HttpScoringLLMProvider:
    return HttpScoringLLMProvider(
        HttpScoringLLMProviderConfig(
            endpoint="https://scoring.internal.example.com/v1/scoring",
            model_name="scoring-model",
            tenant_id="tenant-a",
            auth_token="scoring-auth-token",
            vendor_key="scoring-vendor-key",
            timeout_seconds=5.0,
        )
    )


def _llm_request(user_prompt: str) -> LLMRequest:
    return LLMRequest(
        execution_context=_execution_context(),
        system_prompt="system",
        user_prompt=user_prompt,
        model_name="deterministic-scoring",
    )


class _RawHttpResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def __enter__(self) -> _RawHttpResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        return None


class _FakeHttpResponse(_RawHttpResponse):
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        super().__init__(json.dumps(payload).encode("utf-8"), status=status)
