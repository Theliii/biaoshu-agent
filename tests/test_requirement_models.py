from __future__ import annotations

import pytest
from pydantic import ValidationError

from agents import (
    DocumentBlock,
    RequirementAgentInput,
    RequirementAgentResult,
    RequirementItem,
    RequirementOutputEnvelope,
    RequirementOutputItem,
    RequirementType,
    RequirementValidationIssue,
    SourceRef,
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


@pytest.fixture()
def source_ref() -> SourceRef:
    return SourceRef(
        document_id="doc-001",
        page_number=1,
        block_id="block-001",
        quote="投标人应提供三年质保。",
    )


def test_requirement_item_requires_clean_values(source_ref: SourceRef) -> None:
    item = RequirementItem(
        requirement_id="  req-001  ",
        requirement_text="  投标人应提供三年质保。  ",
        requirement_type=RequirementType.service,
        source_refs=(source_ref,),
        confidence=0.8,
        needs_review=False,
    )

    assert item.requirement_id == "req-001"
    assert item.requirement_text == "投标人应提供三年质保。"
    assert isinstance(item.source_refs, tuple)
    assert item.validation_errors == ()
    assert item.model_dump(mode="json")["source_refs"][0]["block_id"] == "block-001"


def test_requirement_item_rejects_empty_requirement_text(source_ref: SourceRef) -> None:
    with pytest.raises(ValidationError):
        RequirementItem(
            requirement_id="req-001",
            requirement_text="   ",
            requirement_type=RequirementType.service,
            source_refs=(source_ref,),
            confidence=0.8,
            needs_review=False,
        )


def test_requirement_item_rejects_empty_source_refs() -> None:
    with pytest.raises(ValidationError):
        RequirementItem(
            requirement_id="req-001",
            requirement_text="投标人应提供三年质保。",
            requirement_type=RequirementType.service,
            source_refs=(),
            confidence=0.8,
            needs_review=False,
        )


def test_requirement_output_item_rejects_empty_source_refs() -> None:
    with pytest.raises(ValidationError):
        RequirementOutputItem(
            requirement_text="投标人应提供三年质保。",
            requirement_type=RequirementType.service,
            source_refs=(),
            confidence=0.8,
            needs_review=False,
        )


@pytest.mark.parametrize("confidence", [-0.1, -1.0])
def test_requirement_item_rejects_low_confidence(
    confidence: float,
    source_ref: SourceRef,
) -> None:
    with pytest.raises(ValidationError):
        RequirementItem(
            requirement_id="req-001",
            requirement_text="投标人应提供三年质保。",
            requirement_type=RequirementType.service,
            source_refs=(source_ref,),
            confidence=confidence,
            needs_review=False,
        )


@pytest.mark.parametrize("confidence", [1.1, 2.0])
def test_requirement_item_rejects_high_confidence(
    confidence: float,
    source_ref: SourceRef,
) -> None:
    with pytest.raises(ValidationError):
        RequirementItem(
            requirement_id="req-001",
            requirement_text="投标人应提供三年质保。",
            requirement_type=RequirementType.service,
            source_refs=(source_ref,),
            confidence=confidence,
            needs_review=False,
        )


def test_requirement_output_item_rejects_requirement_id(source_ref: SourceRef) -> None:
    with pytest.raises(
        ValidationError,
        match="Extra inputs are not permitted|extra fields not permitted",
    ):
        RequirementOutputItem.model_validate(
            {
                "requirement_text": "投标人应提供三年质保。",
                "requirement_type": RequirementType.service,
                "source_refs": (source_ref,),
                "confidence": 0.8,
                "needs_review": False,
                "requirement_id": "req-001",
            }
        )


def test_requirement_agent_input_dedupes_sections_and_validates_blocks(
    execution_context: ExecutionContext,
    blocks: tuple[DocumentBlock, ...],
) -> None:
    input_model = RequirementAgentInput(
        execution_context=execution_context,
        project_id=" project-001 ",
        document_id=" doc-001 ",
        section_ids=("sec-1", "sec-1", "sec-2", "sec-1"),
        blocks=blocks,
        model_name=" model-a ",
        prompt_version=" v1 ",
    )

    assert input_model.project_id == "project-001"
    assert input_model.document_id == "doc-001"
    assert input_model.section_ids == ("sec-1", "sec-2")
    assert input_model.model_name == "model-a"
    assert input_model.prompt_version == "v1"
    assert isinstance(input_model.blocks, tuple)
    assert input_model.model_dump(mode="json")["section_ids"] == ["sec-1", "sec-2"]


def test_requirement_agent_input_rejects_empty_blocks(
    execution_context: ExecutionContext,
) -> None:
    with pytest.raises(ValidationError):
        RequirementAgentInput(
            execution_context=execution_context,
            project_id="project-001",
            document_id="doc-001",
            section_ids=("sec-1",),
            blocks=(),
            model_name="model-a",
            prompt_version="v1",
        )


def test_requirement_agent_input_rejects_mixed_document_ids(
    execution_context: ExecutionContext,
    blocks: tuple[DocumentBlock, ...],
) -> None:
    mixed_blocks = blocks + (
        DocumentBlock(
            document_id="doc-002",
            page_number=3,
            block_id="block-003",
            text="补充说明。",
        ),
    )

    with pytest.raises(ValidationError, match="same document_id"):
        RequirementAgentInput(
            execution_context=execution_context,
            project_id="project-001",
            document_id="doc-001",
            section_ids=("sec-1",),
            blocks=mixed_blocks,
            model_name="model-a",
            prompt_version="v1",
        )


def test_requirement_agent_result_and_validation_issue_are_serializable(
    source_ref: SourceRef,
) -> None:
    issue = RequirementValidationIssue(
        code="INVALID_SOURCE_REF",
        message="source reference is not aligned",
        item_index=0,
        source_ref=source_ref,
        retryable=False,
    )

    result = RequirementOutputEnvelope(
        requirements=(
            RequirementOutputItem(
                requirement_text="投标人应提供三年质保。",
                requirement_type=RequirementType.service,
                source_refs=(source_ref,),
                confidence=0.8,
                needs_review=False,
            ),
        )
    )
    agent_result = RequirementAgentResult(
        requirements=(),
        validation_issues=(issue,),
        prompt_version="v1",
        model_name="model-a",
        prompt_tokens=10,
        completion_tokens=20,
        total_tokens=30,
        latency_ms=40,
    )

    assert issue.model_dump(mode="json")["source_ref"]["page_number"] == 1
    assert (
        result.model_dump(mode="json")["requirements"][0]["requirement_type"]
        == "service"
    )
    validation_issues = agent_result.model_dump(mode="json")["validation_issues"]
    assert validation_issues[0]["code"] == "INVALID_SOURCE_REF"


def test_requirement_models_are_frozen_and_immutable(
    source_ref: SourceRef,
    execution_context: ExecutionContext,
) -> None:
    item = RequirementItem(
        requirement_id="req-001",
        requirement_text="投标人应提供三年质保。",
        requirement_type=RequirementType.service,
        source_refs=(source_ref,),
        confidence=0.8,
        needs_review=False,
    )
    input_model = RequirementAgentInput(
        execution_context=execution_context,
        project_id="project-001",
        document_id="doc-001",
        section_ids=("sec-1",),
        blocks=(
            DocumentBlock(
                document_id="doc-001",
                page_number=1,
                block_id="block-001",
                text="投标人应提供三年质保。",
            ),
        ),
        model_name="model-a",
        prompt_version="v1",
    )

    with pytest.raises((AttributeError, TypeError, ValidationError)):
        item.__setattr__("requirement_text", "changed")
    with pytest.raises((AttributeError, TypeError, ValidationError)):
        input_model.__setattr__("project_id", "changed")
