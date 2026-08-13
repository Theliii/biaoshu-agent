"""LangGraph-compatible scoring extraction node."""

from __future__ import annotations

from typing import Any

from agents import DocumentBlock, ScoringAgent, ScoringAgentInput, TableReference
from application import RuntimeSecurityConfig, validate_task_security
from providers import ProviderRegistry


class ScoringNodeError(RuntimeError):
    """Raised when the scoring node cannot complete."""


def extract_scoring_node(
    state: dict[str, Any],
    *,
    provider_registry: ProviderRegistry,
    runtime_security_config: RuntimeSecurityConfig,
    source_blocks: list[DocumentBlock],
    source_table_references: list[TableReference] | None = None,
    dns_resolver: Any | None = None,
    scoring_agent: ScoringAgent | None = None,
) -> dict[str, Any]:
    """Run scoring extraction and return a minimal state delta.

    The node expects only lightweight identifiers in `state`; the caller supplies
    the source blocks separately so the checkpointed graph state does not retain
    full document text.
    """

    if scoring_agent is None:
        scoring_agent = ScoringAgent(provider_registry=provider_registry)

    try:
        source_table_references = source_table_references or []
        agent_input = ScoringAgentInput.model_validate(
            {
                "project_id": state["project_id"],
                "document_id": state["document_id"],
                "section_ids": state["section_ids"],
                "blocks": source_blocks,
                "table_references": source_table_references,
                "execution_context": state["execution_context"],
                "model_name": state["model_name"],
                "prompt_version": state["prompt_version"],
                "timeout_seconds": state.get("timeout_seconds", 30.0),
                "max_retries": state.get("max_retries", 2),
            }
        )
    except Exception as exc:  # noqa: BLE001 - node boundary converts validation failures
        raise ScoringNodeError(f"invalid scoring node state: {exc}") from exc

    security_result = validate_task_security(
        config=runtime_security_config,
        context=agent_input.execution_context,
        dns_resolver=dns_resolver,
    )
    if not security_result.allowed:
        violation_codes = ", ".join(
            violation.code.value for violation in security_result.violations
        )
        raise ScoringNodeError(f"scoring runtime security denied: {violation_codes}")

    result = scoring_agent.extract(agent_input)
    return {
        "scoring_items": [item.model_dump(mode="json") for item in result.items],
        "scoring_status": result.metadata.status.value,
        "scoring_error_code": (
            result.metadata.error_code.value if result.metadata.error_code else None
        ),
        "scoring_validation_errors": result.validation_errors,
        "scoring_run_metadata": result.metadata.model_dump(mode="json"),
    }
