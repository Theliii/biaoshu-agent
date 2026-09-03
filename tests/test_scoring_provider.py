from __future__ import annotations

import json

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
    LLMRequest,
    ProviderRegistry,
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


def _provider() -> DeterministicScoringLLMProvider:
    return DeterministicScoringLLMProvider()


def _llm_request(user_prompt: str) -> LLMRequest:
    return LLMRequest(
        execution_context=_execution_context(),
        system_prompt="system",
        user_prompt=user_prompt,
        model_name="deterministic-scoring",
    )
