"""Requirement extraction agent runtime."""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic
from typing import Any

from domain import ProviderKind
from providers import LLMRequest, ProviderError, ProviderRegistry, ProviderTimeoutError

from .requirements import (
    RequirementAgentInput,
    RequirementAgentResult,
    RequirementOutputEnvelope,
)
from .requirements_parser import RequirementParseError, parse_requirement_output
from .requirements_prompt import build_requirement_prompts


@dataclass(frozen=True, slots=True)
class RequirementAgentConfig:
    response_schema_name: str = "RequirementOutputEnvelope"
    default_temperature: float = 0.0


class RequirementAgent:
    """Extract requirements through an injected LLM provider."""

    def __init__(
        self,
        *,
        provider_registry: ProviderRegistry,
        config: RequirementAgentConfig | None = None,
    ) -> None:
        self._provider_registry = provider_registry
        self._config = config or RequirementAgentConfig()

    def extract(self, agent_input: RequirementAgentInput) -> RequirementAgentResult:
        context = agent_input.execution_context
        if ProviderKind.LLM not in context.allowed_providers:
            raise ProviderError("LLM provider is not allowed by ExecutionContext.")

        llm_provider = self._provider_registry.llm_for(context)
        response_schema = self._response_schema()
        prompt_bundle = build_requirement_prompts(
            agent_input,
            response_schema_json=response_schema,
        )

        started_at = monotonic()
        last_model_name = agent_input.model_name
        last_tokens = (0, 0, 0)
        last_latency_ms = 0
        last_error: Exception | None = None

        for attempt in range(agent_input.max_retries + 1):
            try:
                response = llm_provider.generate(
                    LLMRequest(
                        execution_context=context,
                        model_name=agent_input.model_name,
                        system_prompt=prompt_bundle.system_prompt,
                        user_prompt=prompt_bundle.user_prompt,
                        response_schema=response_schema,
                        prompt_version=agent_input.prompt_version,
                        response_schema_name=self._config.response_schema_name,
                        response_schema_json=response_schema,
                        temperature=self._config.default_temperature,
                        timeout_seconds=agent_input.timeout_seconds,
                        max_output_tokens=agent_input.max_output_tokens,
                    )
                )
            except (ProviderTimeoutError, ProviderError) as exc:
                last_error = exc
                if attempt < agent_input.max_retries:
                    continue
                raise

            last_model_name = response.model_name
            last_tokens = (
                response.prompt_tokens,
                response.completion_tokens,
                response.total_tokens,
            )
            last_latency_ms = response.latency_ms or int((monotonic() - started_at) * 1000)

            try:
                parsed = parse_requirement_output(
                    response.content,
                    document_id=agent_input.document_id,
                    blocks=agent_input.blocks,
                    table_references=agent_input.table_references,
                )
            except RequirementParseError as exc:
                last_error = exc
                if attempt < agent_input.max_retries:
                    continue
                raise

            return RequirementAgentResult(
                requirements=parsed.requirements,
                validation_issues=parsed.validation_issues,
                prompt_version=agent_input.prompt_version,
                model_name=last_model_name,
                prompt_tokens=last_tokens[0],
                completion_tokens=last_tokens[1],
                total_tokens=last_tokens[2],
                latency_ms=last_latency_ms,
            )

        assert last_error is not None
        raise last_error

    def _response_schema(self) -> dict[str, Any]:
        return RequirementOutputEnvelope.model_json_schema()


__all__ = ["RequirementAgent", "RequirementAgentConfig"]
