from __future__ import annotations

import json
import socket
from collections.abc import Sequence

import pytest

from agents import (
    DocumentBlock,
    RequirementAgentInput,
    RequirementAgentResult,
    RequirementParseError,
    RequirementParseErrorCode,
    RequirementType,
)
from application import (
    DataRetention,
    DeploymentScope,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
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
from providers.interfaces import LLMResponse
from workflow import extract_requirement_node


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
def blocks() -> list[DocumentBlock]:
    return [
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
    ]


def _resolver(host: str, port: int | None) -> Sequence[str]:
    records = {"llm.svc.cluster.local": ("10.0.0.1",)}
    if host not in records:
        raise socket.gaierror(host)
    return records[host]


def _runtime_security_config(
    mode: DeploymentMode = DeploymentMode.PRIVATE,
) -> RuntimeSecurityConfig:
    return RuntimeSecurityConfig(
        mode=mode,
        providers=(
            ProviderEndpointConfig(
                kind=ProviderKind.LLM,
                name="provider-a",
                endpoint="https://llm.svc.cluster.local",
                deployment_scope=DeploymentScope.PRIVATE,
                data_retention=DataRetention.ENTERPRISE_CONTROLLED,
                telemetry_enabled=False,
            ),
        ),
        private_allowlist=NetworkAllowlist(
            allowed_domains=("svc.cluster.local",),
            allowed_cidrs=("10.0.0.0/8",),
        ),
        environment={},
    )


def _agent_input_state(execution_context: ExecutionContext) -> dict[str, object]:
    return {
        "project_id": "project-001",
        "document_id": "doc-001",
        "section_ids": ["section-a"],
        "execution_context": execution_context,
        "model_name": "model-a",
        "prompt_version": "v1",
        "timeout_seconds": 5.0,
        "max_retries": 1,
        "max_output_tokens": 4096,
        "status": "UNCHANGED",
        "other_state": {"keep": True},
    }


def _build_provider_registry(fake_provider: FakeLLMProvider) -> ProviderRegistry:
    return ProviderRegistry(public_llm=fake_provider, private_llm=fake_provider)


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


def test_requirement_node_extracts_requirements_and_validation_issues(
    execution_context: ExecutionContext,
    blocks: list[DocumentBlock],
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
    state = _agent_input_state(execution_context)
    original_state = state.copy()

    delta = extract_requirement_node(
        state,
        provider_registry=_build_provider_registry(fake_provider),
        runtime_security_config=_runtime_security_config(),
        source_blocks=blocks,
        source_table_references=[],
        dns_resolver=_resolver,
    )

    assert state == original_state
    assert delta["status"] == "completed"
    assert delta["error_code"] is None
    assert len(delta["requirements"]) == 1
    assert delta["requirements"][0]["requirement_id"].startswith("req-")
    assert delta["validation_issues"][0]["code"] == "INVALID_SOURCE_REF"
    assert delta["run_metadata"]["model_name"] == "model-a"
    assert delta["run_metadata"]["prompt_version"] == "v1"
    assert delta["run_metadata"]["prompt_tokens"] == 11
    assert delta["run_metadata"]["completion_tokens"] == 22
    assert delta["run_metadata"]["total_tokens"] == 33
    assert delta["run_metadata"]["latency_ms"] == 7


def test_requirement_node_returns_error_delta_for_invalid_state(
    execution_context: ExecutionContext,
    blocks: list[DocumentBlock],
) -> None:
    fake_provider = FakeLLMProvider(responses=[])
    state = {
        "project_id": "project-001",
        "execution_context": execution_context,
        "model_name": "model-a",
        "prompt_version": "v1",
        "section_ids": ["section-a"],
    }

    delta = extract_requirement_node(
        state,
        provider_registry=_build_provider_registry(fake_provider),
        runtime_security_config=_runtime_security_config(),
        source_blocks=blocks,
        source_table_references=[],
        dns_resolver=_resolver,
    )

    assert delta["status"] == "invalid_state"
    assert delta["error_code"] == "INVALID_STATE"
    assert delta["requirements"] == []
    assert delta["validation_issues"][0]["code"] == "INVALID_STATE"
    assert delta["run_metadata"]["model_name"] == "model-a"
    assert delta["run_metadata"]["prompt_version"] == "v1"


def test_requirement_node_returns_error_delta_for_security_denial(
    blocks: list[DocumentBlock],
) -> None:
    fake_provider = FakeLLMProvider(responses=[])
    public_context = ExecutionContext(
        project_id="project-001",
        request_id="request-001",
        mode=DeploymentMode.PUBLIC_DEMO,
        data_level=DataLevel.PUBLIC,
        allowed_providers=(ProviderKind.LLM,),
        network_egress_policy=NetworkEgressPolicy.PUBLIC_AND_INTERNAL,
        tracing_policy=TracingPolicy.PUBLIC_ALLOWED,
        export_approval_policy=ExportApprovalPolicy.OPTIONAL,
        retention_policy=RetentionPolicy(7),
    )
    state = _agent_input_state(public_context)

    delta = extract_requirement_node(
        state,
        provider_registry=_build_provider_registry(fake_provider),
        runtime_security_config=_runtime_security_config(mode=DeploymentMode.PRIVATE),
        source_blocks=blocks,
        source_table_references=[],
        dns_resolver=_resolver,
    )

    assert delta["status"] == "policy_denied"
    assert delta["error_code"] == "POLICY_DENIED"
    assert delta["requirements"] == []
    assert any(
        issue["code"] == "RUNTIME_MODE_MISMATCH" for issue in delta["validation_issues"]
    )


def test_requirement_node_maps_agent_parse_failure_to_error_delta(
    execution_context: ExecutionContext,
    blocks: list[DocumentBlock],
) -> None:
    class ParseFailingAgent:
        def __init__(self) -> None:
            self.calls = 0

        def extract(self, agent_input: RequirementAgentInput) -> RequirementAgentResult:
            self.calls += 1
            raise RequirementParseError(
                RequirementParseErrorCode.INVALID_JSON,
                "requirement response is not valid JSON",
            )

    state = _agent_input_state(execution_context)
    agent = ParseFailingAgent()

    delta = extract_requirement_node(
        state,
        provider_registry=_build_provider_registry(FakeLLMProvider(responses=[])),
        runtime_security_config=_runtime_security_config(),
        source_blocks=blocks,
        source_table_references=[],
        dns_resolver=_resolver,
        requirement_agent=agent,
    )

    assert agent.calls == 1
    assert delta["status"] == "invalid_json"
    assert delta["error_code"] == "INVALID_JSON"
    assert delta["requirements"] == []
    assert delta["validation_issues"][0]["code"] == "INVALID_JSON"
    assert delta["run_metadata"]["model_name"] == "model-a"


def test_requirement_node_maps_provider_timeout_to_error_delta(
    execution_context: ExecutionContext,
    blocks: list[DocumentBlock],
) -> None:
    class TimeoutAgent:
        def extract(self, agent_input: RequirementAgentInput) -> RequirementAgentResult:
            raise ProviderTimeoutError("timeout")

    state = _agent_input_state(execution_context)

    delta = extract_requirement_node(
        state,
        provider_registry=_build_provider_registry(FakeLLMProvider(responses=[])),
        runtime_security_config=_runtime_security_config(),
        source_blocks=blocks,
        source_table_references=[],
        dns_resolver=_resolver,
        requirement_agent=TimeoutAgent(),
    )

    assert delta["status"] == "retry_exhausted"
    assert delta["error_code"] == "TIMEOUT"
    assert delta["requirements"] == []
    assert delta["validation_issues"][0]["code"] == "TIMEOUT"
    assert delta["run_metadata"]["model_name"] == "model-a"
