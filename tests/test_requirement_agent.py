from __future__ import annotations

import json
from typing import Any

import pytest

from agents import (
    DocumentBlock,
    RequirementAgent,
    RequirementAgentInput,
    RequirementAgentResult,
    RequirementType,
)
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
from providers import ProviderRegistry, ProviderTimeoutError
from providers.fake import FakeLLMProvider
from providers.interfaces import LLMRequest, LLMResponse


@pytest.fixture()
def execution_context() -> ExecutionContext:
    return ExecutionContext(
        project_id="project-001",
        request_id="request-001",
        mode=DeploymentMode.PRIVATE,
        data_level=DataLevel.INTERNAL,
        allowed_providers=(ProviderKind.LLM,),
        network_egress_policy=NetworkEgressPolicy.INTERNAL_ONLY,
        tracing_policy=TracingPolicy.INTERNAL_ONLY,
        export_approval_policy=ExportApprovalPolicy.REQUIRED,
        retention_policy=RetentionPolicy(30),
    )


@pytest.fixture()
def blocks() -> tuple[DocumentBlock, ...]:
    return (
        DocumentBlock(
            document_id="doc-001",
            page_number=1,
            block_id="block-001",
            text="投标人应提供三年质保。",
        ),
        DocumentBlock(
            document_id="doc-001",
            page_number=2,
            block_id="block-002",
            text="交付周期不得超过 30 天。",
        ),
    )


def _agent_input(
    *,
    execution_context: ExecutionContext,
    blocks: tuple[DocumentBlock, ...],
    max_retries: int = 1,
) -> RequirementAgentInput:
    return RequirementAgentInput(
        execution_context=execution_context,
        project_id="project-001",
        document_id="doc-001",
        section_ids=("section-a",),
        blocks=blocks,
        model_name="model-a",
        prompt_version="v1",
        timeout_seconds=5.0,
        max_retries=max_retries,
    )


def _provider_registry(provider: Any) -> ProviderRegistry:
    return ProviderRegistry(public_llm=provider, private_llm=provider)


def _valid_payload(*, extra_item: dict[str, object] | None = None) -> str:
    items: list[dict[str, object]] = [
        {
            "requirement_text": "投标人应提供三年质保",
            "requirement_type": RequirementType.service.value,
            "source_refs": [
                {
                    "document_id": "doc-001",
                    "page_number": 1,
                    "block_id": "block-001",
                    "quote": "投标人应提供三年质保。",
                }
            ],
            "confidence": 0.93,
            "needs_review": False,
        }
    ]
    if extra_item is not None:
        items.append(extra_item)
    return json.dumps({"requirements": items}, ensure_ascii=False)


def test_requirement_agent_extracts_requirements_and_validation_issues(
    execution_context: ExecutionContext,
    blocks: tuple[DocumentBlock, ...],
) -> None:
    fake_provider = FakeLLMProvider(
        responses=[
            LLMResponse(
                model_name="model-a",
                content=_valid_payload(
                    extra_item={
                        "requirement_text": "交付周期不得超过 30 天",
                        "requirement_type": RequirementType.delivery.value,
                        "source_refs": [
                            {
                                "document_id": "doc-001",
                                "page_number": 9,
                                "block_id": "missing-block",
                                "quote": "不存在",
                            }
                        ],
                        "confidence": 0.5,
                        "needs_review": True,
                    }
                ),
                prompt_tokens=11,
                completion_tokens=22,
                total_tokens=33,
                latency_ms=7,
            )
        ]
    )
    agent = RequirementAgent(provider_registry=_provider_registry(fake_provider))

    result = agent.extract(_agent_input(execution_context=execution_context, blocks=blocks))

    assert isinstance(result, RequirementAgentResult)
    assert len(result.requirements) == 1
    assert result.requirements[0].requirement_text == "投标人应提供三年质保"
    assert result.requirements[0].requirement_id.startswith("req-")
    assert result.validation_issues
    assert result.validation_issues[0].code == "INVALID_SOURCE_REF"
    assert result.prompt_version == "v1"
    assert result.model_name == "model-a"
    assert result.prompt_tokens == 11
    assert result.completion_tokens == 22
    assert result.total_tokens == 33
    assert result.latency_ms == 7

    request = fake_provider.requests[0]
    assert request.prompt_version == "v1"
    assert request.response_schema_name == "RequirementOutputEnvelope"
    assert request.response_schema_json is not None
    assert request.response_schema_json["title"] == "RequirementOutputEnvelope"
    assert request.response_schema == request.response_schema_json
    assert "project_id=project-001" in request.user_prompt


def test_requirement_agent_retries_provider_timeout_before_success(
    execution_context: ExecutionContext,
    blocks: tuple[DocumentBlock, ...],
) -> None:
    class FlakyLLMProvider:
        def __init__(self) -> None:
            self.requests: list[LLMRequest] = []
            self.calls = 0

        @property
        def provider_name(self) -> str:
            return "flaky"

        def generate(self, request: LLMRequest) -> LLMResponse:
            self.requests.append(request)
            self.calls += 1
            if self.calls == 1:
                raise ProviderTimeoutError("timeout")
            return LLMResponse(
                model_name="model-a",
                content=_valid_payload(),
                prompt_tokens=5,
                completion_tokens=6,
                total_tokens=11,
                latency_ms=9,
            )

    provider = FlakyLLMProvider()
    agent = RequirementAgent(provider_registry=_provider_registry(provider))

    result = agent.extract(_agent_input(execution_context=execution_context, blocks=blocks))

    assert len(provider.requests) == 2
    assert len(result.requirements) == 1
    assert result.requirements[0].requirement_type is RequirementType.service
    assert result.latency_ms == 9


def test_requirement_agent_retries_parse_failure_before_success(
    execution_context: ExecutionContext,
    blocks: tuple[DocumentBlock, ...],
) -> None:
    fake_provider = FakeLLMProvider(
        responses=[
            LLMResponse(
                model_name="model-a",
                content="not-json",
                prompt_tokens=3,
                completion_tokens=4,
                total_tokens=7,
                latency_ms=1,
            ),
            LLMResponse(
                model_name="model-a",
                content=_valid_payload(),
                prompt_tokens=8,
                completion_tokens=9,
                total_tokens=17,
                latency_ms=2,
            ),
        ],
        repeat_last=False,
    )
    agent = RequirementAgent(provider_registry=_provider_registry(fake_provider))

    result = agent.extract(
        _agent_input(execution_context=execution_context, blocks=blocks, max_retries=1)
    )

    assert len(fake_provider.requests) == 2
    assert len(result.requirements) == 1
    assert result.prompt_tokens == 8
    assert result.completion_tokens == 9
    assert result.total_tokens == 17
    assert result.latency_ms == 2
    assert result.requirements[0].requirement_type is RequirementType.service
