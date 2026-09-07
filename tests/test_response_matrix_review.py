"""Deterministic rule validation and human review for the response matrix."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from typing import Any, cast
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.main import build_requirement_extraction_service, create_app
from application import (
    ANALYSIS_RECOVERY_EXHAUSTED_ERROR_CODE,
    ANALYSIS_RECOVERY_EXHAUSTED_MESSAGE,
    ANALYSIS_RUN_OPERATION,
    AnalysisRunService,
    DataRetention,
    DeploymentScope,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
    ScoringExtractionService,
    TechnicalParameterExtractionService,
)
from application.analysis_run_service import _build_request_fingerprint
from application.requirement_service import REQUIREMENT_EXTRACTION_OPERATION
from application.scoring_service import SCORING_EXTRACTION_OPERATION
from domain import (
    DataLevel,
    DeploymentMode,
    EvidenceReference,
    InvalidReviewTransitionError,
    MatrixResponseStatus,
    PolicyEngine,
    ProviderKind,
    RequirementItemRecord,
    RequirementReviewStatus,
    ResponseMatrixItem,
    ReviewSuggestionReasonCode,
    RuleCode,
    RuleEvaluationContext,
    RuleResult,
    RuleStatus,
    TechnicalParameterRuleFact,
    aggregate_rule_status,
    derive_requirement_attributes,
    evaluate_response_rules,
    validate_review_transition,
)
from domain.document import (
    AnalysisRunRecord,
    AnalysisRunStage,
    AnalysisRunStageRecord,
    AnalysisRunStageStatus,
    AnalysisRunStatus,
    DocumentFileType,
    DocumentRecord,
    DocumentStatus,
    RequirementRunRecord,
    RequirementRunStatus,
    ScoringRunRecord,
    ScoringRunStatus,
)
from infrastructure.document_repository import DocumentRepository
from providers import (
    DETERMINISTIC_SCORING_PROVIDER_ENDPOINT,
    DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT,
    DeterministicRequirementLLMProvider,
    DeterministicScoringLLMProvider,
    DeterministicTechnicalParameterLLMProvider,
    FakeOCRProvider,
    ProviderRegistry,
)

SOURCE_DOCUMENT_ID = "doc-tender"
OTHER_DOCUMENT_ID = "doc-company"
DELETED_DOCUMENT_ID = "doc-removed"
UNKNOWN_DOCUMENT_ID = "doc-unknown"

CONTEXT = RuleEvaluationContext(
    active_document_ids=frozenset({SOURCE_DOCUMENT_ID, OTHER_DOCUMENT_ID}),
    deleted_document_ids=frozenset({DELETED_DOCUMENT_ID}),
)


def _evidence(document_id: str = SOURCE_DOCUMENT_ID) -> EvidenceReference:
    return EvidenceReference(
        document_id=document_id,
        page_number=1,
        block_id="p1-b1",
        quote="投标人必须提供有效的营业执照",
    )


def _technical_parameter_fact(
    *,
    parameter_id: str = "techparam-1",
    document_id: str = SOURCE_DOCUMENT_ID,
    name: str = "系统响应时间",
    expected_value: str | float | int | None = 2,
    operator: str | None = "<=",
    unit: str | None = "秒",
    evidence: tuple[EvidenceReference, ...] | None = None,
    needs_review: bool = False,
) -> TechnicalParameterRuleFact:
    return TechnicalParameterRuleFact(
        parameter_id=parameter_id,
        document_id=document_id,
        name=name,
        expected_value=expected_value,
        operator=operator,
        unit=unit,
        evidence=evidence or (_evidence(),),
        needs_review=needs_review,
    )


def _context_with_parameter(
    parameter: TechnicalParameterRuleFact,
) -> RuleEvaluationContext:
    return RuleEvaluationContext(
        active_document_ids=CONTEXT.active_document_ids,
        deleted_document_ids=CONTEXT.deleted_document_ids,
        technical_parameters={parameter.parameter_id: parameter},
    )


def _requirement(**overrides: Any) -> RequirementItemRecord:
    payload: dict[str, Any] = {
        "requirement_id": "req-1",
        "project_id": "proj-1",
        "requirement_run_id": "run-1",
        "document_id": SOURCE_DOCUMENT_ID,
        "requirement_type": "qualification",
        "title": "营业执照",
        "normalized_text": "投标人必须提供有效的营业执照",
        "mandatory": False,
        "evidence": [_evidence()],
        "confidence": 0.4,
    }
    payload.update(overrides)
    return RequirementItemRecord.model_validate(payload)


def _item(**overrides: Any) -> ResponseMatrixItem:
    payload: dict[str, Any] = {
        "matrix_item_id": "matrix-1",
        "project_id": "proj-1",
        "requirement_id": "req-1",
    }
    payload.update(overrides)
    return ResponseMatrixItem.model_validate(payload)


def _verdict(
    *,
    rule_code: RuleCode,
    requirement: RequirementItemRecord,
    item: ResponseMatrixItem,
    context: RuleEvaluationContext = CONTEXT,
) -> RuleResult:
    results = evaluate_response_rules(requirement=requirement, item=item, context=context)
    matching = [result for result in results if result.rule_code is rule_code]
    assert len(matching) == 1
    return matching[0]


_LONG_RESPONSE = "已提供有效的营业执照副本"
_CLAIM_RESPONSE = "我们完全满足全部招标要求"


@pytest.mark.parametrize(
    ("requirement_kwargs", "item_kwargs", "expected"),
    [
        ({"mandatory": False}, {}, RuleStatus.NOT_APPLICABLE),
        ({"mandatory": True}, {"response_text": "  "}, RuleStatus.FAIL),
        ({"mandatory": True}, {"response_text": "已提供"}, RuleStatus.NEEDS_REVIEW),
        ({"mandatory": True}, {"response_text": _LONG_RESPONSE}, RuleStatus.PASS),
    ],
)
def test_mandatory_response_required_covers_every_status(
    requirement_kwargs: dict[str, Any],
    item_kwargs: dict[str, Any],
    expected: RuleStatus,
) -> None:
    result = _verdict(
        rule_code=RuleCode.MANDATORY_RESPONSE_REQUIRED,
        requirement=_requirement(**requirement_kwargs),
        item=_item(**item_kwargs),
    )
    assert result.status is expected
    assert result.message


@pytest.mark.parametrize(
    ("item_kwargs", "expected"),
    [
        ({}, RuleStatus.NOT_APPLICABLE),
        ({"response_text": _LONG_RESPONSE}, RuleStatus.FAIL),
        (
            {"response_text": _LONG_RESPONSE, "evidence": [_evidence(OTHER_DOCUMENT_ID)]},
            RuleStatus.NEEDS_REVIEW,
        ),
        ({"response_text": _LONG_RESPONSE, "evidence": [_evidence()]}, RuleStatus.PASS),
    ],
)
def test_evidence_required_covers_every_status(
    item_kwargs: dict[str, Any], expected: RuleStatus
) -> None:
    result = _verdict(
        rule_code=RuleCode.EVIDENCE_REQUIRED,
        requirement=_requirement(),
        item=_item(**item_kwargs),
    )
    assert result.status is expected


@pytest.mark.parametrize(
    ("requirement_kwargs", "item_kwargs", "expected"),
    [
        ({}, {"response_text": _LONG_RESPONSE}, RuleStatus.NOT_APPLICABLE),
        (
            {"mandatory": True, "parameter_name": "响应时间", "expected_value": 2, "unit": "秒"},
            {"response_text": ""},
            RuleStatus.FAIL,
        ),
        (
            {"parameter_name": "响应时间", "expected_value": 2, "operator": "<=", "unit": "秒"},
            {"response_text": "我们满足该项要求"},
            RuleStatus.NEEDS_REVIEW,
        ),
        (
            {"parameter_name": "响应时间", "expected_value": 2, "operator": "<=", "unit": "秒"},
            {"response_text": "平均响应时间为2秒"},
            RuleStatus.NEEDS_REVIEW,
        ),
        (
            {"parameter_name": "响应时间", "expected_value": 2, "operator": "<=", "unit": "秒"},
            {
                "technical_parameter_id": "techparam-1",
                "response_text": "系统响应时间不高于2秒",
            },
            RuleStatus.PASS,
        ),
    ],
)
def test_technical_parameter_complete_covers_every_status(
    requirement_kwargs: dict[str, Any],
    item_kwargs: dict[str, Any],
    expected: RuleStatus,
) -> None:
    result = _verdict(
        rule_code=RuleCode.TECHNICAL_PARAMETER_COMPLETE,
        requirement=_requirement(**requirement_kwargs),
        item=_item(**item_kwargs),
        context=_context_with_parameter(_technical_parameter_fact()),
    )
    assert result.status is expected


@pytest.mark.parametrize(
    ("parameter_kwargs", "expected"),
    [
        ({"expected_value": None}, RuleStatus.NEEDS_REVIEW),
        ({"operator": None}, RuleStatus.NEEDS_REVIEW),
        ({"unit": None}, RuleStatus.NEEDS_REVIEW),
        ({"needs_review": True}, RuleStatus.NEEDS_REVIEW),
    ],
)
def test_technical_parameter_complete_requires_complete_extracted_parameter(
    parameter_kwargs: dict[str, Any], expected: RuleStatus
) -> None:
    parameter = _technical_parameter_fact(**parameter_kwargs)
    result = _verdict(
        rule_code=RuleCode.TECHNICAL_PARAMETER_COMPLETE,
        requirement=_requirement(
            requirement_type="technical",
            parameter_name="系统响应时间",
            expected_value=2,
            operator="<=",
            unit="秒",
        ),
        item=_item(
            technical_parameter_id=parameter.parameter_id,
            response_text="系统响应时间不高于2秒",
        ),
        context=_context_with_parameter(parameter),
    )
    assert result.status is expected


def test_technical_parameter_complete_fails_when_linked_parameter_disappears() -> None:
    result = _verdict(
        rule_code=RuleCode.TECHNICAL_PARAMETER_COMPLETE,
        requirement=_requirement(
            requirement_type="technical",
            parameter_name="系统响应时间",
            expected_value=2,
            operator="<=",
            unit="秒",
        ),
        item=_item(
            technical_parameter_id="techparam-missing", response_text="系统响应时间不高于2秒"
        ),
    )
    assert result.status is RuleStatus.FAIL


@pytest.mark.parametrize(
    ("item_kwargs", "expected"),
    [
        ({}, RuleStatus.NOT_APPLICABLE),
        ({"evidence": [_evidence(DELETED_DOCUMENT_ID)]}, RuleStatus.FAIL),
        ({"evidence": [_evidence(UNKNOWN_DOCUMENT_ID)]}, RuleStatus.NEEDS_REVIEW),
        ({"evidence": [_evidence()]}, RuleStatus.PASS),
    ],
)
def test_deleted_source_invalid_covers_every_status(
    item_kwargs: dict[str, Any], expected: RuleStatus
) -> None:
    result = _verdict(
        rule_code=RuleCode.DELETED_SOURCE_INVALID,
        requirement=_requirement(),
        item=_item(**item_kwargs),
    )
    assert result.status is expected


def test_deleted_source_invalid_fails_when_the_requirement_document_is_deleted() -> None:
    result = _verdict(
        rule_code=RuleCode.DELETED_SOURCE_INVALID,
        requirement=_requirement(document_id=DELETED_DOCUMENT_ID),
        item=_item(evidence=[_evidence()]),
    )
    assert result.status is RuleStatus.FAIL


@pytest.mark.parametrize(
    ("item_kwargs", "expected"),
    [
        ({}, RuleStatus.NOT_APPLICABLE),
        ({"response_text": _CLAIM_RESPONSE}, RuleStatus.FAIL),
        (
            {"response_text": _CLAIM_RESPONSE, "evidence": [_evidence()]},
            RuleStatus.NEEDS_REVIEW,
        ),
        (
            {"response_text": _LONG_RESPONSE, "evidence": [_evidence()]},
            RuleStatus.PASS,
        ),
    ],
)
def test_unsupported_claim_requires_review_covers_every_status(
    item_kwargs: dict[str, Any], expected: RuleStatus
) -> None:
    result = _verdict(
        rule_code=RuleCode.UNSUPPORTED_CLAIM_REQUIRES_REVIEW,
        requirement=_requirement(),
        item=_item(**item_kwargs),
    )
    assert result.status is expected


def test_a_mandatory_requirement_without_a_response_fails_the_item() -> None:
    results = evaluate_response_rules(
        requirement=_requirement(mandatory=True), item=_item(), context=CONTEXT
    )
    assert aggregate_rule_status(results) is MatrixResponseStatus.FAIL


def test_complete_technical_parameter_response_can_aggregate_to_pass() -> None:
    parameter = _technical_parameter_fact()
    results = evaluate_response_rules(
        requirement=_requirement(
            mandatory=True,
            requirement_type="technical",
            parameter_name="系统响应时间",
            expected_value=2,
            operator="<=",
            unit="秒",
        ),
        item=_item(
            technical_parameter_id=parameter.parameter_id,
            response_text="系统响应时间不高于2秒",
            evidence=[_evidence()],
        ),
        context=_context_with_parameter(parameter),
    )
    assert aggregate_rule_status(results) is MatrixResponseStatus.PASS


def test_an_item_with_only_inapplicable_rules_is_never_auto_passed() -> None:
    results = evaluate_response_rules(requirement=_requirement(), item=_item(), context=CONTEXT)
    assert {result.status for result in results} == {RuleStatus.NOT_APPLICABLE}
    assert aggregate_rule_status(results) is MatrixResponseStatus.NEEDS_REVIEW


def test_rule_messages_never_repeat_the_response_or_document_text() -> None:
    secret_response = "内部编号 X-42 的保密材料原文"
    results = evaluate_response_rules(
        requirement=_requirement(mandatory=True),
        item=_item(response_text=secret_response, evidence=[_evidence(DELETED_DOCUMENT_ID)]),
        context=CONTEXT,
    )
    for result in results:
        assert secret_response not in result.message
        assert "投标人必须提供有效的营业执照" not in result.message


@pytest.mark.parametrize(
    ("previous", "new"),
    [
        (RequirementReviewStatus.DRAFT, RequirementReviewStatus.NEEDS_REVIEW),
        (RequirementReviewStatus.NEEDS_REVIEW, RequirementReviewStatus.APPROVED),
        (RequirementReviewStatus.NEEDS_REVIEW, RequirementReviewStatus.REJECTED),
        (RequirementReviewStatus.REJECTED, RequirementReviewStatus.DRAFT),
        (RequirementReviewStatus.APPROVED, RequirementReviewStatus.NEEDS_REVIEW),
    ],
)
def test_allowed_review_transitions(
    previous: RequirementReviewStatus, new: RequirementReviewStatus
) -> None:
    assert validate_review_transition(previous=previous, new=new) is new


@pytest.mark.parametrize(
    ("previous", "new"),
    [
        (RequirementReviewStatus.DRAFT, RequirementReviewStatus.APPROVED),
        (RequirementReviewStatus.DRAFT, RequirementReviewStatus.REJECTED),
        (RequirementReviewStatus.DRAFT, RequirementReviewStatus.DRAFT),
        (RequirementReviewStatus.APPROVED, RequirementReviewStatus.DRAFT),
        (RequirementReviewStatus.REJECTED, RequirementReviewStatus.APPROVED),
        (RequirementReviewStatus.NEEDS_REVIEW, RequirementReviewStatus.DRAFT),
    ],
)
def test_rejected_review_transitions(
    previous: RequirementReviewStatus, new: RequirementReviewStatus
) -> None:
    with pytest.raises(InvalidReviewTransitionError):
        validate_review_transition(previous=previous, new=new)


def test_requirement_attributes_are_derived_deterministically() -> None:
    mandatory = derive_requirement_attributes("投标人必须提供有效的营业执照")
    assert mandatory.mandatory is True
    assert mandatory.parameter_name is None
    assert mandatory.expected_value is None

    parameter = derive_requirement_attributes("系统响应时间应不高于2秒")
    assert parameter.parameter_name == "系统响应时间"
    assert parameter.operator == "<="
    assert parameter.expected_value == 2
    assert parameter.unit == "秒"

    assert derive_requirement_attributes("并发数 | 不低于100个").parameter_name == "并发数"
    assert derive_requirement_attributes("可用性≥99.9%").expected_value == 99.9


TENDER_PARAGRAPH = "投标人必须提供有效的营业执照。系统响应时间应不高于2秒。"
TENDER_ROWS = [["参数", "要求"], ["并发数", "不低于100个"]]


def _simple_docx(paragraph: str, rows: list[list[str]]) -> bytes:
    row_xml = "".join(
        "<w:tr>"
        + "".join(f"<w:tc><w:p><w:r><w:t>{escape(cell)}</w:t></w:r></w:p></w:tc>" for cell in row)
        + "</w:tr>"
        for row in rows
    )
    document_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>{escape(paragraph)}</w:t></w:r></w:p>
    <w:tbl>{row_xml}</w:tbl>
  </w:body>
</w:document>
""".encode()
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types></Types>")
        archive.writestr("word/document.xml", document_xml)
    return buffer.getvalue()


def _requirement_security_config(
    provider: DeterministicRequirementLLMProvider,
) -> RuntimeSecurityConfig:
    return RuntimeSecurityConfig(
        mode=DeploymentMode.PUBLIC_DEMO,
        providers=(
            ProviderEndpointConfig(
                kind=ProviderKind.LLM,
                name=provider.provider_name,
                endpoint=provider.endpoint,
                deployment_scope=DeploymentScope.PRIVATE,
                data_retention=DataRetention.NONE,
                telemetry_enabled=False,
            ),
        ),
        private_allowlist=NetworkAllowlist(),
        environment={},
    )


def _technical_parameter_service(data_dir: Path) -> TechnicalParameterExtractionService:
    provider = DeterministicTechnicalParameterLLMProvider()
    return TechnicalParameterExtractionService(
        document_repository=DocumentRepository(data_dir / "app.sqlite3"),
        provider_registry=ProviderRegistry(public_llm=provider),
        runtime_security_config=RuntimeSecurityConfig(
            mode=DeploymentMode.PUBLIC_DEMO,
            providers=(
                ProviderEndpointConfig(
                    kind=ProviderKind.LLM,
                    name=provider.provider_name,
                    endpoint=DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT,
                    deployment_scope=DeploymentScope.PRIVATE,
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                ),
            ),
            private_allowlist=NetworkAllowlist(),
            environment={},
        ),
    )


def _scoring_service(data_dir: Path) -> ScoringExtractionService:
    provider = DeterministicScoringLLMProvider()
    return ScoringExtractionService(
        document_repository=DocumentRepository(data_dir / "app.sqlite3"),
        provider_registry=ProviderRegistry(public_llm=provider),
        runtime_security_config=RuntimeSecurityConfig(
            mode=DeploymentMode.PUBLIC_DEMO,
            providers=(
                ProviderEndpointConfig(
                    kind=ProviderKind.LLM,
                    name=provider.provider_name,
                    endpoint=DETERMINISTIC_SCORING_PROVIDER_ENDPOINT,
                    deployment_scope=DeploymentScope.PRIVATE,
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                ),
            ),
            private_allowlist=NetworkAllowlist(),
            environment={},
        ),
    )


def _app(
    data_dir: Path,
    *,
    with_requirement_provider: bool = True,
    with_scoring_provider: bool = False,
    with_technical_parameter_provider: bool = False,
) -> FastAPI:
    provider = DeterministicRequirementLLMProvider() if with_requirement_provider else None
    return create_app(
        data_dir=data_dir,
        ocr_provider=FakeOCRProvider(responses=[]),
        requirement_service=(
            None
            if provider is None
            else build_requirement_extraction_service(
                data_dir=data_dir,
                runtime_security_config=_requirement_security_config(provider),
                requirement_llm_provider=provider,
                model_name=provider.provider_name,
            )
        ),
        technical_parameter_service=(
            _technical_parameter_service(data_dir) if with_technical_parameter_provider else None
        ),
        scoring_service=_scoring_service(data_dir) if with_scoring_provider else None,
    )


def _json(response: Any) -> dict[str, Any]:
    return cast(dict[str, Any], response.json())


def _create_project(client: TestClient, *, name: str) -> str:
    response = client.post(
        "/v1/projects",
        json={"name": name, "data_level": "PUBLIC", "deployment_mode": "PUBLIC_DEMO"},
    )
    assert response.status_code == 200, _json(response)
    return cast(str, _json(response)["project_id"])


def _upload(
    client: TestClient,
    *,
    project_id: str,
    filename: str = "tender.docx",
    paragraph: str = TENDER_PARAGRAPH,
    rows: list[list[str]] | None = None,
) -> str:
    response = client.post(
        f"/v1/projects/{project_id}/documents",
        files={
            "file": (
                filename,
                _simple_docx(paragraph, TENDER_ROWS if rows is None else rows),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert response.status_code == 200, _json(response)
    return cast(str, _json(response)["document"]["document_id"])


def _parse(client: TestClient, *, document_id: str) -> None:
    response = client.post(f"/v1/documents/{document_id}/parse")
    assert response.status_code == 200, _json(response)


def _seed_project(client: TestClient, *, name: str) -> tuple[str, str]:
    project_id = _create_project(client, name=name)
    document_id = _upload(client, project_id=project_id)
    _parse(client, document_id=document_id)
    run = client.post(
        f"/v1/projects/{project_id}/requirement-runs", json={"document_id": document_id}
    )
    assert run.status_code == 200, _json(run)
    return project_id, document_id


def _mandatory_item(
    client: TestClient, *, project_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the matrix item and requirement for the one mandatory clause in the fixture."""
    requirements = _json(client.get(f"/v1/projects/{project_id}/requirements"))["requirements"]
    mandatory = [item for item in requirements if item["mandatory"]]
    assert len(mandatory) == 1, requirements
    requirement = mandatory[0]
    created = client.post(f"/v1/projects/{project_id}/response-matrix")
    assert created.status_code == 200, _json(created)
    items = _json(created)["items"]
    matching = [item for item in items if item["requirement_id"] == requirement["requirement_id"]]
    assert len(matching) == 1
    return matching[0], requirement


def _technical_requirement_item(
    client: TestClient, *, project_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    requirements = _json(client.get(f"/v1/projects/{project_id}/requirements"))["requirements"]
    technical = [
        item
        for item in requirements
        if item["parameter_name"] == "系统响应时间" and item["expected_value"] == 2
    ]
    assert len(technical) == 1, requirements
    requirement = technical[0]
    created = client.post(f"/v1/projects/{project_id}/response-matrix")
    assert created.status_code == 200, _json(created)
    items = _json(created)["items"]
    matching = [item for item in items if item["requirement_id"] == requirement["requirement_id"]]
    assert len(matching) == 1
    return matching[0], requirement


def test_analysis_run_orchestrates_extraction_matrix_and_validation(tmp_path: Path) -> None:
    client = TestClient(
        _app(
            tmp_path / "data",
            with_scoring_provider=True,
            with_technical_parameter_provider=True,
        )
    )
    project_id = _create_project(client, name="Analysis")
    document_id = _upload(
        client,
        project_id=project_id,
        paragraph=f"{TENDER_PARAGRAPH}\n评分项：开放接口能力 20 分，需提供接口清单。",
    )
    _parse(client, document_id=document_id)

    response = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"max_retries": 0},
        headers={"Idempotency-Key": "analysis-success"},
    )

    assert response.status_code == 200, _json(response)
    run = _json(response)["analysis_run"]
    assert run["project_id"] == project_id
    assert run["document_id"] == document_id
    assert run["status"] == "completed"
    assert run["result_json"]["document_count"] == 1
    assert [stage["stage"] for stage in run["stages"]] == [
        "REQUIREMENT_EXTRACTION",
        "SCORING_EXTRACTION",
        "TECHNICAL_PARAMETER_EXTRACTION",
        "RESPONSE_MATRIX_INITIALIZATION",
        "VALIDATION",
    ]
    assert {stage["status"] for stage in run["stages"]} == {"SUCCEEDED"}
    result = run["result_json"]
    assert result["requirement_run_id"]
    assert len(result["scoring_run_ids"]) == 1
    assert result["scoring_item_count"] >= 1
    assert result["canonical_scoring_item_count"] == len(result["canonical_scoring_items"])
    assert result["scoring_summary"]["source_run_count"] == 1
    assert result["scoring_summary"]["source_document_count"] == 1
    assert result["technical_parameter_run_id"]
    assert result["matrix_item_count"] >= 1
    assert result["validation_item_count"] == result["matrix_item_count"]

    requirements = _json(client.get(f"/v1/projects/{project_id}/requirements"))
    parameters = _json(client.get(f"/v1/projects/{project_id}/technical-parameters"))
    matrix = _json(client.get(f"/v1/projects/{project_id}/response-matrix"))
    assert requirements["total"] >= 1
    assert parameters["total"] >= 1
    assert matrix["total"] == result["matrix_item_count"]

    fetched = client.get(f"/v1/analysis-runs/{run['run_id']}?project_id={project_id}")
    assert fetched.status_code == 200, _json(fetched)
    assert _json(fetched)["analysis_run"]["run_id"] == run["run_id"]


def test_analysis_run_defaults_to_parsed_documents_and_deduplicates_matrix(
    tmp_path: Path,
) -> None:
    client = TestClient(
        _app(
            tmp_path / "data",
            with_scoring_provider=True,
            with_technical_parameter_provider=True,
        )
    )
    project_id = _create_project(client, name="Analysis project scope")

    scored_paragraph = f"{TENDER_PARAGRAPH}\n评分项：开放接口能力 20 分，需提供接口清单。"
    primary_document_id = _upload(
        client,
        project_id=project_id,
        filename="primary.docx",
        paragraph=scored_paragraph,
    )
    _parse(client, document_id=primary_document_id)

    duplicate_document_id = _upload(
        client,
        project_id=project_id,
        filename="duplicate.docx",
        paragraph="投标人必须提供有效的营业执照。系统响应时间应 不高于 2 秒。\n"
        "评分项：开放接口能力 20 分，需提供接口清单。",
    )
    _parse(client, document_id=duplicate_document_id)

    unparsed_document_id = _upload(
        client,
        project_id=project_id,
        filename="attachment.docx",
        paragraph="附录：系统响应时间应不高于2秒。",
    )

    response = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"max_retries": 0},
        headers={"Idempotency-Key": "analysis-project-scope"},
    )

    assert response.status_code == 200, _json(response)
    run = _json(response)["analysis_run"]
    assert run["status"] == "completed"
    assert run["result_json"]["document_count"] == 2
    assert run["result_json"]["document_ids"] == sorted(
        [primary_document_id, duplicate_document_id]
    )
    requirements = _json(client.get(f"/v1/projects/{project_id}/requirements"))
    parameters = _json(client.get(f"/v1/projects/{project_id}/technical-parameters"))
    matrix = _json(client.get(f"/v1/projects/{project_id}/response-matrix"))
    assert requirements["total"] > matrix["total"]
    assert parameters["total"] == 1
    result = run["result_json"]
    assert len(result["scoring_run_ids"]) == 2
    assert result["scoring_item_count"] > result["canonical_scoring_item_count"]
    assert result["canonical_scoring_item_count"] == len(result["canonical_scoring_items"])
    assert result["scoring_summary"]["source_run_count"] == 2
    assert result["scoring_summary"]["source_document_count"] == 2
    assert result["scoring_summary"]["total_score"] == sum(
        item["score_value"] for item in result["canonical_scoring_items"]
    )
    assert all(
        sorted(item["source_document_ids"]) == item["source_document_ids"]
        for item in result["canonical_scoring_items"]
    )
    assert matrix["total"] == run["result_json"]["matrix_item_count"]
    assert run["result_json"]["validation_item_count"] == matrix["total"]
    assert unparsed_document_id not in run["result_json"]["document_ids"]


def test_analysis_run_idempotency_replays_and_rejects_conflicts(tmp_path: Path) -> None:
    client = TestClient(
        _app(
            tmp_path / "data",
            with_scoring_provider=True,
            with_technical_parameter_provider=True,
        )
    )
    project_id = _create_project(client, name="Analysis idempotency")
    document_id = _upload(client, project_id=project_id)
    _parse(client, document_id=document_id)

    first = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"max_retries": 0},
        headers={"Idempotency-Key": "analysis-idempotent"},
    )
    second = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"max_retries": 0},
        headers={"Idempotency-Key": "analysis-idempotent", "x-request-id": "different-request"},
    )
    conflict = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"max_retries": 1},
        headers={"Idempotency-Key": "analysis-idempotent"},
    )

    assert first.status_code == 200, _json(first)
    assert second.status_code == 200, _json(second)
    first_run = _json(first)["analysis_run"]
    second_run = _json(second)["analysis_run"]
    assert second_run["run_id"] == first_run["run_id"]
    assert (
        second_run["result_json"]["scoring_run_ids"] == first_run["result_json"]["scoring_run_ids"]
    )
    bundle = cast(Any, client.app).state.bundle
    scoring_runs = bundle.document_repository.list_scoring_runs(project_id=project_id)
    assert len(scoring_runs) == 1
    assert conflict.status_code == 409, _json(conflict)
    assert _json(conflict)["code"] == "IDEMPOTENCY_KEY_CONFLICT"


def test_analysis_run_get_is_project_scoped(tmp_path: Path) -> None:
    client = TestClient(
        _app(
            tmp_path / "data",
            with_scoring_provider=True,
            with_technical_parameter_provider=True,
        )
    )
    owner_project_id = _create_project(client, name="Analysis owner")
    other_project_id = _create_project(client, name="Analysis other")
    document_id = _upload(client, project_id=owner_project_id)
    _parse(client, document_id=document_id)
    created = client.post(
        f"/v1/projects/{owner_project_id}/analysis-runs",
        json={"document_id": document_id, "max_retries": 0},
    )
    assert created.status_code == 200, _json(created)
    run_id = _json(created)["analysis_run"]["run_id"]

    blocked = client.get(f"/v1/analysis-runs/{run_id}?project_id={other_project_id}")

    assert blocked.status_code == 404, _json(blocked)
    assert _json(blocked)["code"] == "ANALYSIS_RUN_NOT_FOUND"


def test_analysis_run_persists_structured_missing_provider_failure(tmp_path: Path) -> None:
    client = TestClient(
        _app(
            tmp_path / "data",
            with_scoring_provider=False,
            with_technical_parameter_provider=True,
        )
    )
    project_id = _create_project(client, name="Analysis missing provider")
    document_id = _upload(client, project_id=project_id)
    _parse(client, document_id=document_id)

    response = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={},
    )

    assert response.status_code == 200, _json(response)
    run = _json(response)["analysis_run"]
    assert run["status"] == "failed"
    assert run["error_code"] == "scoring_service_unavailable"
    stages = {stage["stage"]: stage for stage in run["stages"]}
    assert stages["REQUIREMENT_EXTRACTION"]["status"] == "SUCCEEDED"
    assert stages["SCORING_EXTRACTION"]["status"] == "FAILED"
    assert stages["SCORING_EXTRACTION"]["error_code"] == "scoring_service_unavailable"
    assert stages["TECHNICAL_PARAMETER_EXTRACTION"]["status"] == "SKIPPED"
    assert stages["RESPONSE_MATRIX_INITIALIZATION"]["status"] == "SKIPPED"
    assert stages["VALIDATION"]["status"] == "SKIPPED"
    persisted = json.dumps(run, ensure_ascii=False)
    assert "traceback" not in persisted.lower()
    assert "prompt" not in persisted.lower()
    assert TENDER_PARAGRAPH not in persisted


def test_analysis_run_rejects_unparsed_documents_as_stage_failure(tmp_path: Path) -> None:
    client = TestClient(
        _app(
            tmp_path / "data",
            with_scoring_provider=True,
            with_technical_parameter_provider=True,
        )
    )
    project_id = _create_project(client, name="Analysis unparsed")
    document_id = _upload(client, project_id=project_id)

    response = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"document_id": document_id},
    )

    assert response.status_code == 200, _json(response)
    run = _json(response)["analysis_run"]
    assert run["status"] == "failed"
    assert run["error_code"] == "document_parse_required"
    stages = {stage["stage"]: stage for stage in run["stages"]}
    assert stages["REQUIREMENT_EXTRACTION"]["status"] == "FAILED"
    assert stages["REQUIREMENT_EXTRACTION"]["error_code"] == "document_parse_required"
    assert stages["SCORING_EXTRACTION"]["status"] == "SKIPPED"
    assert stages["TECHNICAL_PARAMETER_EXTRACTION"]["status"] == "SKIPPED"
    assert stages["RESPONSE_MATRIX_INITIALIZATION"]["status"] == "SKIPPED"
    assert stages["VALIDATION"]["status"] == "SKIPPED"


def test_analysis_run_marks_exhausted_recovery_without_running_stages(
    tmp_path: Path,
) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    project_id = "project-recovery"
    document_id = "document-recovery"
    repository.insert_document_if_absent(
        DocumentRecord(
            document_id=document_id,
            project_id=project_id,
            filename="recovery.docx",
            mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            file_type=DocumentFileType.DOCX,
            storage_path="documents/recovery.docx",
            checksum="analysis-recovery-checksum",
            size_bytes=10,
            status=DocumentStatus.PARSED,
            page_count=1,
            parser_name="test-parser",
            parser_version="v1",
        )
    )
    decision = PolicyEngine().build_execution_context(
        project_id=project_id,
        request_id="request-recovery",
        data_level=DataLevel.PUBLIC,
        requested_mode=DeploymentMode.PUBLIC_DEMO,
    )
    assert decision.value is not None
    context = decision.value
    request_fingerprint = _build_request_fingerprint(
        project_id=project_id,
        document_id=document_id,
        selected_document_ids=(document_id,),
        execution_context=context,
        timeout_seconds=1.0,
        max_retries=0,
    )
    stages = [
        AnalysisRunStageRecord(stage=stage, status=AnalysisRunStageStatus.PENDING)
        for stage in (
            AnalysisRunStage.REQUIREMENT_EXTRACTION,
            AnalysisRunStage.SCORING_EXTRACTION,
            AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION,
            AnalysisRunStage.RESPONSE_MATRIX_INITIALIZATION,
            AnalysisRunStage.VALIDATION,
        )
    ]
    repository.insert_analysis_run_if_absent(
        AnalysisRunRecord(
            run_id="analysisrun_recovery",
            project_id=project_id,
            document_id=document_id,
            operation_name=ANALYSIS_RUN_OPERATION,
            idempotency_key="analysis-recovery",
            request_fingerprint=request_fingerprint,
            status=AnalysisRunStatus.PENDING,
            stages=stages,
        )
    )
    assert repository.claim_analysis_run(
        project_id=project_id,
        operation_name=ANALYSIS_RUN_OPERATION,
        idempotency_key="analysis-recovery",
        request_fingerprint=request_fingerprint,
        lease_owner="stale-worker",
        lease_seconds=0,
    )
    service = AnalysisRunService(
        document_repository=repository,
        requirement_service=None,
        scoring_service=None,
        technical_parameter_service=None,
        response_matrix_service=None,
        max_attempts=1,
    )

    recovered = service.run_analysis(
        document_api=_UnusedAnalysisDocumentApi(),
        project_id=project_id,
        document_id=document_id,
        execution_context=context,
        idempotency_key="analysis-recovery",
        timeout_seconds=1.0,
        max_retries=0,
    )

    assert recovered.status is AnalysisRunStatus.FAILED
    assert recovered.error_code == ANALYSIS_RECOVERY_EXHAUSTED_ERROR_CODE
    assert recovered.error_message == ANALYSIS_RECOVERY_EXHAUSTED_MESSAGE
    assert recovered.result_json == {
        "document_ids": [document_id],
        "document_count": 1,
        "requirement_run_id": None,
        "technical_parameter_run_id": None,
        "scoring_run_ids": [],
        "scoring_item_count": None,
        "canonical_scoring_item_count": None,
        "scoring_summary": {
            "source_run_count": 0,
            "source_item_count": 0,
            "canonical_item_count": 0,
            "source_document_count": 0,
            "total_score": 0,
        },
        "canonical_scoring_items": [],
        "matrix_item_count": None,
        "validation_item_count": None,
    }
    assert recovered.stages[0].status is AnalysisRunStageStatus.FAILED
    assert recovered.stages[0].error_code == ANALYSIS_RECOVERY_EXHAUSTED_ERROR_CODE
    assert [stage.status for stage in recovered.stages[1:]] == [
        AnalysisRunStageStatus.SKIPPED,
        AnalysisRunStageStatus.SKIPPED,
        AnalysisRunStageStatus.SKIPPED,
        AnalysisRunStageStatus.SKIPPED,
    ]


class _UnusedAnalysisDocumentApi:
    def extract_requirements(self, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("recovery exhaustion must not run requirement extraction")

    def extract_technical_parameters(self, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("recovery exhaustion must not run technical parameter extraction")

    def extract_scoring(self, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("recovery exhaustion must not run scoring extraction")


def test_analysis_run_recovery_reuses_completed_scoring_children(tmp_path: Path) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    project_id = "project-retry"
    document_id = "document-retry"
    requirement_run_id = "requirementrun_retry"
    scoring_run_id = "scoringrun_retry"
    repository.insert_document_if_absent(
        DocumentRecord(
            document_id=document_id,
            project_id=project_id,
            filename="retry.docx",
            mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            file_type=DocumentFileType.DOCX,
            storage_path="documents/retry.docx",
            checksum="analysis-retry-checksum",
            size_bytes=10,
            status=DocumentStatus.PARSED,
            page_count=1,
            parser_name="test-parser",
            parser_version="v1",
        )
    )
    repository.insert_requirement_run_if_absent(
        RequirementRunRecord(
            run_id=requirement_run_id,
            project_id=project_id,
            document_id=document_id,
            operation_name=REQUIREMENT_EXTRACTION_OPERATION,
            idempotency_key="analysis:analysisrun_retry:REQUIREMENT_EXTRACTION:document-retry",
            request_fingerprint="requirement-fingerprint",
            status=RequirementRunStatus.COMPLETED,
            result_json={"requirements": []},
        )
    )
    repository.insert_scoring_run_if_absent(
        ScoringRunRecord(
            run_id=scoring_run_id,
            project_id=project_id,
            document_id=document_id,
            requirement_run_id=requirement_run_id,
            operation_name=SCORING_EXTRACTION_OPERATION,
            idempotency_key="analysis:analysisrun_retry:SCORING_EXTRACTION:document-retry",
            request_fingerprint="scoring-fingerprint",
            status=ScoringRunStatus.COMPLETED,
            result_json={
                "scoring_run_id": scoring_run_id,
                "requirement_run_id": requirement_run_id,
                "document_id": document_id,
                "status": "ok",
                "items": [
                    {
                        "item_name": "开放接口能力",
                        "category": "uncategorized",
                        "score_value": 20,
                        "status": "valid",
                        "explanation": "评分项：开放接口能力 20 分",
                        "required_evidence": ["referenced tender text"],
                        "source_refs": [
                            {
                                "document_id": document_id,
                                "page_number": 1,
                                "block_id": "block-1",
                                "quote": "评分项：开放接口能力 20 分",
                            }
                        ],
                    }
                ],
                "summary": {"item_count": 1, "total_score": 20},
            },
        )
    )
    decision = PolicyEngine().build_execution_context(
        project_id=project_id,
        request_id="request-retry",
        data_level=DataLevel.PUBLIC,
        requested_mode=DeploymentMode.PUBLIC_DEMO,
    )
    assert decision.value is not None
    context = decision.value
    request_fingerprint = _build_request_fingerprint(
        project_id=project_id,
        document_id=document_id,
        selected_document_ids=(document_id,),
        execution_context=context,
        timeout_seconds=1.0,
        max_retries=0,
    )
    stages = [
        AnalysisRunStageRecord(
            stage=AnalysisRunStage.REQUIREMENT_EXTRACTION,
            status=AnalysisRunStageStatus.SUCCEEDED,
            requirement_run_id=requirement_run_id,
        ),
        AnalysisRunStageRecord(
            stage=AnalysisRunStage.SCORING_EXTRACTION,
            status=AnalysisRunStageStatus.SUCCEEDED,
            scoring_run_ids=[scoring_run_id],
            scoring_item_count=1,
            canonical_scoring_item_count=1,
        ),
        AnalysisRunStageRecord(
            stage=AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION,
            status=AnalysisRunStageStatus.PENDING,
        ),
        AnalysisRunStageRecord(
            stage=AnalysisRunStage.RESPONSE_MATRIX_INITIALIZATION,
            status=AnalysisRunStageStatus.PENDING,
        ),
        AnalysisRunStageRecord(
            stage=AnalysisRunStage.VALIDATION,
            status=AnalysisRunStageStatus.PENDING,
        ),
    ]
    repository.insert_analysis_run_if_absent(
        AnalysisRunRecord(
            run_id="analysisrun_retry",
            project_id=project_id,
            document_id=document_id,
            operation_name=ANALYSIS_RUN_OPERATION,
            idempotency_key="analysis-retry",
            request_fingerprint=request_fingerprint,
            status=AnalysisRunStatus.PENDING,
            stages=stages,
        )
    )
    assert repository.claim_analysis_run(
        project_id=project_id,
        operation_name=ANALYSIS_RUN_OPERATION,
        idempotency_key="analysis-retry",
        request_fingerprint=request_fingerprint,
        lease_owner="stale-worker",
        lease_seconds=0,
    )
    service = AnalysisRunService(
        document_repository=repository,
        requirement_service=None,
        scoring_service=None,
        technical_parameter_service=None,
        response_matrix_service=None,
        max_attempts=2,
    )

    recovered = service.run_analysis(
        document_api=_UnusedAnalysisDocumentApi(),
        project_id=project_id,
        document_id=document_id,
        execution_context=context,
        idempotency_key="analysis-retry",
        timeout_seconds=1.0,
        max_retries=0,
    )

    assert recovered.status is AnalysisRunStatus.FAILED
    assert recovered.error_code == "technical_parameter_service_unavailable"
    assert recovered.result_json is not None
    assert recovered.result_json["scoring_run_ids"] == [scoring_run_id]
    assert recovered.result_json["scoring_item_count"] == 1
    assert recovered.result_json["canonical_scoring_item_count"] == 1
    assert len(repository.list_scoring_runs(project_id=project_id)) == 1


def test_analysis_run_recovers_from_scoring_failure_without_rerunning_requirement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = TestClient(
        _app(
            tmp_path / "data",
            with_scoring_provider=True,
            with_technical_parameter_provider=True,
        )
    )
    project_id = _create_project(client, name="Analysis scoring recovery")
    document_id = _upload(
        client,
        project_id=project_id,
        paragraph=f"{TENDER_PARAGRAPH}\n评分项：开放接口能力 20 分，需提供接口清单。",
    )
    _parse(client, document_id=document_id)

    bundle = cast(Any, client.app).state.bundle
    requirement_service = bundle.requirement_service
    scoring_service = bundle.scoring_service
    assert requirement_service is not None
    assert scoring_service is not None
    requirement_calls = {"count": 0}
    scoring_calls = {"count": 0}
    original_requirement_extract = type(requirement_service).extract_requirements
    original_scoring_extract = type(scoring_service).extract_scoring

    def requirement_wrapper(self: Any, **kwargs: object) -> Any:
        requirement_calls["count"] += 1
        return original_requirement_extract(self, **kwargs)

    def scoring_wrapper(self: Any, **kwargs: object) -> Any:
        scoring_calls["count"] += 1
        if scoring_calls["count"] == 1:
            return {
                "status": "failed",
                "error_code": "forced_scoring_failure",
                "error_message": "forced scoring failure",
            }
        return original_scoring_extract(self, **kwargs)

    monkeypatch.setattr(type(requirement_service), "extract_requirements", requirement_wrapper)
    monkeypatch.setattr(type(scoring_service), "extract_scoring", scoring_wrapper)

    first = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"max_retries": 0},
        headers={"Idempotency-Key": "analysis-scoring-recovery"},
    )
    assert first.status_code == 200, _json(first)
    failed_run = _json(first)["analysis_run"]
    assert failed_run["status"] == "failed"
    stages = {stage["stage"]: stage for stage in failed_run["stages"]}
    assert stages["REQUIREMENT_EXTRACTION"]["status"] == "SUCCEEDED"
    assert stages["SCORING_EXTRACTION"]["status"] == "FAILED"
    assert stages["TECHNICAL_PARAMETER_EXTRACTION"]["status"] == "SKIPPED"
    assert requirement_calls["count"] == 1
    assert scoring_calls["count"] == 1

    second = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"max_retries": 0},
        headers={"Idempotency-Key": "analysis-scoring-recovery"},
    )
    assert second.status_code == 200, _json(second)
    recovered = _json(second)["analysis_run"]
    assert recovered["status"] == "completed"
    assert requirement_calls["count"] == 1
    assert scoring_calls["count"] == 2
    assert (
        recovered["result_json"]["requirement_run_id"]
        == failed_run["result_json"]["requirement_run_id"]
    )
    assert len(bundle.document_repository.list_requirement_runs(project_id=project_id)) == 1
    assert len(bundle.document_repository.list_scoring_runs(project_id=project_id)) == 1


def test_analysis_run_recovers_from_technical_parameter_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = TestClient(
        _app(
            tmp_path / "data",
            with_scoring_provider=True,
            with_technical_parameter_provider=True,
        )
    )
    project_id = _create_project(client, name="Analysis technical recovery")
    document_id = _upload(
        client,
        project_id=project_id,
        paragraph=f"{TENDER_PARAGRAPH}\n评分项：开放接口能力 20 分，需提供接口清单。",
    )
    _parse(client, document_id=document_id)

    bundle = cast(Any, client.app).state.bundle
    requirement_service = bundle.requirement_service
    scoring_service = bundle.scoring_service
    technical_service = bundle.technical_parameter_service
    assert requirement_service is not None
    assert scoring_service is not None
    assert technical_service is not None
    requirement_calls = {"count": 0}
    scoring_calls = {"count": 0}
    technical_calls = {"count": 0}
    original_requirement_extract = type(requirement_service).extract_requirements
    original_scoring_extract = type(scoring_service).extract_scoring
    original_technical_extract = type(technical_service).extract_technical_parameters

    def requirement_wrapper(self: Any, **kwargs: object) -> Any:
        requirement_calls["count"] += 1
        return original_requirement_extract(self, **kwargs)

    def scoring_wrapper(self: Any, **kwargs: object) -> Any:
        scoring_calls["count"] += 1
        return original_scoring_extract(self, **kwargs)

    def technical_wrapper(self: Any, **kwargs: object) -> Any:
        technical_calls["count"] += 1
        if technical_calls["count"] == 1:
            return {
                "status": "failed",
                "error_code": "forced_technical_failure",
                "error_message": "forced technical parameter failure",
            }
        return original_technical_extract(self, **kwargs)

    monkeypatch.setattr(type(requirement_service), "extract_requirements", requirement_wrapper)
    monkeypatch.setattr(type(scoring_service), "extract_scoring", scoring_wrapper)
    monkeypatch.setattr(
        type(technical_service),
        "extract_technical_parameters",
        technical_wrapper,
    )

    first = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"max_retries": 0},
        headers={"Idempotency-Key": "analysis-technical-recovery"},
    )
    assert first.status_code == 200, _json(first)
    failed_run = _json(first)["analysis_run"]
    assert failed_run["status"] == "failed"
    stages = {stage["stage"]: stage for stage in failed_run["stages"]}
    assert stages["REQUIREMENT_EXTRACTION"]["status"] == "SUCCEEDED"
    assert stages["SCORING_EXTRACTION"]["status"] == "SUCCEEDED"
    assert stages["TECHNICAL_PARAMETER_EXTRACTION"]["status"] == "FAILED"
    assert stages["RESPONSE_MATRIX_INITIALIZATION"]["status"] == "SKIPPED"
    assert requirement_calls["count"] == 1
    assert scoring_calls["count"] == 1
    assert technical_calls["count"] == 1

    second = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"max_retries": 0},
        headers={"Idempotency-Key": "analysis-technical-recovery"},
    )
    assert second.status_code == 200, _json(second)
    recovered = _json(second)["analysis_run"]
    assert recovered["status"] == "completed"
    assert requirement_calls["count"] == 1
    assert scoring_calls["count"] == 1
    assert technical_calls["count"] == 2
    assert (
        recovered["result_json"]["requirement_run_id"]
        == failed_run["result_json"]["requirement_run_id"]
    )
    assert recovered["result_json"]["technical_parameter_run_id"]
    assert len(bundle.document_repository.list_requirement_runs(project_id=project_id)) == 1
    assert len(bundle.document_repository.list_scoring_runs(project_id=project_id)) == 1
    assert len(bundle.document_repository.list_technical_parameter_runs(project_id=project_id)) == 1


def test_analysis_run_recovery_preserves_reviewed_matrix_rows(
    tmp_path: Path,
) -> None:
    client = TestClient(
        _app(
            tmp_path / "data",
            with_scoring_provider=True,
            with_technical_parameter_provider=True,
        )
    )
    project_id = _create_project(client, name="Analysis matrix recovery")
    document_id = _upload(
        client,
        project_id=project_id,
        paragraph=f"{TENDER_PARAGRAPH}\n评分项：开放接口能力 20 分，需提供接口清单。",
    )
    _parse(client, document_id=document_id)

    baseline = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"max_retries": 0},
        headers={"Idempotency-Key": "analysis-matrix-baseline"},
    )
    assert baseline.status_code == 200, _json(baseline)
    baseline_run = _json(baseline)["analysis_run"]
    assert baseline_run["status"] == "completed"

    item, requirement = _mandatory_item(client, project_id=project_id)
    evidence = requirement["evidence"][0]
    updated = client.patch(
        f"/v1/response-matrix/{item['matrix_item_id']}?project_id={project_id}",
        json={
            "expected_version": item["version"],
            "response_text": "已提供有效的营业执照副本，见企业资质附件。",
            "evidence": [
                {
                    "document_id": evidence["document_id"],
                    "page_number": evidence["page_number"],
                    "block_id": evidence["block_id"],
                }
            ],
        },
    )
    assert updated.status_code == 200, _json(updated)
    validated = client.post(f"/v1/projects/{project_id}/response-matrix:validate")
    assert validated.status_code == 200, _json(validated)
    validated_item = next(
        entry
        for entry in _json(validated)["items"]
        if entry["matrix_item_id"] == item["matrix_item_id"]
    )
    assert validated_item["validation_status"] == "PASS"

    submitted = client.post(
        f"/v1/response-matrix/{item['matrix_item_id']}:review?project_id={project_id}",
        json={
            "review_status": "NEEDS_REVIEW",
            "expected_version": validated_item["version"],
            "review_comment": "提交复核",
        },
    )
    assert submitted.status_code == 200, _json(submitted)
    submitted_item = _json(submitted)["item"]
    approved = client.post(
        f"/v1/response-matrix/{item['matrix_item_id']}:review?project_id={project_id}",
        json={
            "review_status": "APPROVED",
            "expected_version": submitted_item["version"],
            "review_comment": "证据齐全，通过",
        },
    )
    assert approved.status_code == 200, _json(approved)
    approved_item = _json(approved)["item"]
    assert approved_item["review_status"] == "APPROVED"

    first = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"max_retries": 0},
        headers={
            "Idempotency-Key": "analysis-matrix-recovery",
            "x-request-id": "analysis-matrix-recovery-request",
        },
    )
    assert first.status_code == 200, _json(first)
    failed_run = _json(first)["analysis_run"]
    assert failed_run["status"] == "failed"
    baseline_result = baseline_run["result_json"]
    synthetic_stages = [
        AnalysisRunStageRecord(
            stage=AnalysisRunStage.REQUIREMENT_EXTRACTION,
            status=AnalysisRunStageStatus.SUCCEEDED,
            requirement_run_id=cast(str, baseline_result["requirement_run_id"]),
        ).model_dump(mode="json"),
        AnalysisRunStageRecord(
            stage=AnalysisRunStage.SCORING_EXTRACTION,
            status=AnalysisRunStageStatus.SUCCEEDED,
            scoring_run_ids=cast(list[str], baseline_result["scoring_run_ids"]),
            scoring_item_count=cast(int, baseline_result["scoring_item_count"]),
            canonical_scoring_item_count=cast(int, baseline_result["canonical_scoring_item_count"]),
        ).model_dump(mode="json"),
        AnalysisRunStageRecord(
            stage=AnalysisRunStage.TECHNICAL_PARAMETER_EXTRACTION,
            status=AnalysisRunStageStatus.SUCCEEDED,
            technical_parameter_run_id=cast(str, baseline_result["technical_parameter_run_id"]),
        ).model_dump(mode="json"),
        AnalysisRunStageRecord(
            stage=AnalysisRunStage.RESPONSE_MATRIX_INITIALIZATION,
            status=AnalysisRunStageStatus.FAILED,
            error_code="response_matrix_initialization_failed",
            error_message="forced matrix initialization failure",
        ).model_dump(mode="json"),
        AnalysisRunStageRecord(
            stage=AnalysisRunStage.VALIDATION,
            status=AnalysisRunStageStatus.SKIPPED,
        ).model_dump(mode="json"),
    ]
    synthetic_result = {
        "canonical_scoring_item_count": cast(int, baseline_result["canonical_scoring_item_count"]),
        "canonical_scoring_items": baseline_result["canonical_scoring_items"],
        "document_count": 1,
        "document_ids": [document_id],
        "matrix_item_count": None,
        "requirement_run_id": cast(str, baseline_result["requirement_run_id"]),
        "scoring_item_count": cast(int, baseline_result["scoring_item_count"]),
        "scoring_run_ids": cast(list[str], baseline_result["scoring_run_ids"]),
        "scoring_summary": baseline_result["scoring_summary"],
        "technical_parameter_run_id": cast(str, baseline_result["technical_parameter_run_id"]),
        "validation_item_count": None,
    }
    repository = cast(Any, client.app).state.bundle.document_repository
    with repository._connect() as connection:
        connection.execute(
            """
            UPDATE analysis_runs
            SET stages_json = ?,
                result_json = ?,
                error_code = ?,
                error_message = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE project_id = ?
              AND operation_name = ?
              AND idempotency_key = ?
            """,
            (
                json.dumps(synthetic_stages, ensure_ascii=False, sort_keys=True),
                json.dumps(synthetic_result, ensure_ascii=False, sort_keys=True),
                "response_matrix_initialization_failed",
                "forced matrix initialization failure",
                project_id,
                ANALYSIS_RUN_OPERATION,
                "analysis-matrix-recovery",
            ),
        )

    recovered = client.post(
        f"/v1/projects/{project_id}/analysis-runs",
        json={"max_retries": 0},
        headers={
            "Idempotency-Key": "analysis-matrix-recovery",
            "x-request-id": "analysis-matrix-recovery-request",
        },
    )
    assert recovered.status_code == 200, _json(recovered)
    recovered_run = _json(recovered)["analysis_run"]
    assert recovered_run["status"] == "completed"
    current_item = next(
        entry
        for entry in _json(client.get(f"/v1/projects/{project_id}/response-matrix"))["items"]
        if entry["matrix_item_id"] == item["matrix_item_id"]
    )
    assert current_item["review_status"] == "APPROVED"
    assert current_item["validation_status"] == approved_item["validation_status"]
    assert current_item["version"] == approved_item["version"]
    assert recovered_run["stages"][-2]["status"] == "SUCCEEDED"
    assert recovered_run["stages"][-1]["status"] == "SUCCEEDED"


def test_full_http_chain_from_upload_to_approved_review(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id = _create_project(client, name="Chain")
    document_id = _upload(client, project_id=project_id)
    _parse(client, document_id=document_id)

    run = client.post(
        f"/v1/projects/{project_id}/requirement-runs", json={"document_id": document_id}
    )
    assert run.status_code == 200, _json(run)
    # The model name comes from the assembled provider, not from the request body.
    assert _json(run)["result"]["run_metadata"]["model_name"] == "deterministic-requirement-llm"
    created_run_id = _json(run)["requirement_run"]["run_id"]

    fetched = client.get(f"/v1/requirement-runs/{created_run_id}?project_id={project_id}")
    assert fetched.status_code == 200, _json(fetched)
    assert _json(fetched)["requirement_run"]["status"] == "completed"

    requirements = _json(client.get(f"/v1/projects/{project_id}/requirements"))
    assert requirements["total"] >= 2

    item, requirement = _mandatory_item(client, project_id=project_id)
    assert item["validation_status"] == "DRAFT"
    assert item["rule_results"] == []
    assert item["version"] == 1

    evidence = requirement["evidence"][0]
    updated = client.patch(
        f"/v1/response-matrix/{item['matrix_item_id']}?project_id={project_id}",
        json={
            "expected_version": item["version"],
            "response_text": "已提供有效的营业执照副本，见企业资质附件。",
            "evidence": [
                {
                    "document_id": evidence["document_id"],
                    "page_number": evidence["page_number"],
                    "block_id": evidence["block_id"],
                }
            ],
        },
    )
    assert updated.status_code == 200, _json(updated)
    stored = _json(updated)["item"]
    assert stored["version"] == 2
    # The quote is re-read from the stored block, never taken from the request body.
    assert stored["evidence"][0]["quote"]

    validated = client.post(f"/v1/projects/{project_id}/response-matrix:validate")
    assert validated.status_code == 200, _json(validated)
    validated_item = next(
        entry
        for entry in _json(validated)["items"]
        if entry["matrix_item_id"] == item["matrix_item_id"]
    )
    assert validated_item["validation_status"] == "PASS"
    assert {result["rule_code"] for result in validated_item["rule_results"]} == {
        code.value for code in RuleCode
    }

    validation = client.get(
        f"/v1/response-matrix/{item['matrix_item_id']}/validation?project_id={project_id}"
    )
    assert validation.status_code == 200, _json(validation)
    assert _json(validation)["validation_status"] == "PASS"

    submitted = client.post(
        f"/v1/response-matrix/{item['matrix_item_id']}:review?project_id={project_id}",
        json={
            "review_status": "NEEDS_REVIEW",
            "expected_version": validated_item["version"],
            "review_comment": "提交复核",
        },
    )
    assert submitted.status_code == 200, _json(submitted)
    submitted_item = _json(submitted)["item"]
    assert submitted_item["review_status"] == "NEEDS_REVIEW"
    assert _json(submitted)["review"]["reviewer_id"] == "local-development-user"

    approved = client.post(
        f"/v1/response-matrix/{item['matrix_item_id']}:review?project_id={project_id}",
        json={
            "review_status": "APPROVED",
            "expected_version": submitted_item["version"],
            "review_comment": "证据齐全，通过",
        },
    )
    assert approved.status_code == 200, _json(approved)
    assert _json(approved)["item"]["review_status"] == "APPROVED"

    history = client.get(
        f"/v1/response-matrix/{item['matrix_item_id']}/review-history?project_id={project_id}"
    )
    assert history.status_code == 200, _json(history)
    entries = _json(history)["reviews"]
    assert [(entry["previous_status"], entry["new_status"]) for entry in entries] == [
        ("NEEDS_REVIEW", "APPROVED"),
        ("DRAFT", "NEEDS_REVIEW"),
    ]
    assert all(entry["request_id"] for entry in entries)

    final = client.get(f"/v1/projects/{project_id}/response-matrix?review_status=APPROVED")
    assert final.status_code == 200, _json(final)
    assert [entry["matrix_item_id"] for entry in _json(final)["items"]] == [item["matrix_item_id"]]


def test_repeated_validation_is_idempotent(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id, _ = _seed_project(client, name="Idempotent validation")
    client.post(f"/v1/projects/{project_id}/response-matrix")

    first = _json(client.post(f"/v1/projects/{project_id}/response-matrix:validate"))["items"]
    second = _json(client.post(f"/v1/projects/{project_id}/response-matrix:validate"))["items"]
    assert first == second


def test_technical_parameters_link_to_matrix_and_validate_without_version_drift(
    tmp_path: Path,
) -> None:
    client = TestClient(_app(tmp_path / "data", with_technical_parameter_provider=True))
    project_id, document_id = _seed_project(client, name="Technical matrix")
    run = client.post(
        f"/v1/projects/{project_id}/technical-parameter-runs",
        json={"document_id": document_id, "max_retries": 0},
    )
    assert run.status_code == 200, _json(run)
    assert _json(run)["result"]["parameters"]

    item, requirement = _technical_requirement_item(client, project_id=project_id)
    assert item["technical_parameter_id"]
    evidence = requirement["evidence"][0]
    updated = client.patch(
        f"/v1/response-matrix/{item['matrix_item_id']}?project_id={project_id}",
        json={
            "expected_version": item["version"],
            "response_text": "系统响应时间不高于2秒。",
            "evidence": [
                {
                    "document_id": evidence["document_id"],
                    "page_number": evidence["page_number"],
                    "block_id": evidence["block_id"],
                }
            ],
        },
    )
    assert updated.status_code == 200, _json(updated)

    first = _json(client.post(f"/v1/projects/{project_id}/response-matrix:validate"))["items"]
    first_item = next(entry for entry in first if entry["matrix_item_id"] == item["matrix_item_id"])
    assert first_item["technical_parameter_id"] == item["technical_parameter_id"]
    assert first_item["validation_status"] == "NEEDS_REVIEW"
    assert {
        result["status"]
        for result in first_item["rule_results"]
        if result["rule_code"] == RuleCode.TECHNICAL_PARAMETER_COMPLETE.value
    } == {"NEEDS_REVIEW"}
    first_version = first_item["version"]

    second = _json(client.post(f"/v1/projects/{project_id}/response-matrix:validate"))["items"]
    second_item = next(
        entry for entry in second if entry["matrix_item_id"] == item["matrix_item_id"]
    )
    assert second_item == first_item
    assert second_item["version"] == first_version

    submitted = client.post(
        f"/v1/response-matrix/{item['matrix_item_id']}:review?project_id={project_id}",
        json={"review_status": "NEEDS_REVIEW", "expected_version": first_version},
    )
    assert submitted.status_code == 200, _json(submitted)
    approved = client.post(
        f"/v1/response-matrix/{item['matrix_item_id']}:review?project_id={project_id}",
        json={
            "review_status": "APPROVED",
            "expected_version": _json(submitted)["item"]["version"],
        },
    )
    assert approved.status_code == 409, _json(approved)
    assert _json(approved)["code"] == "REVIEW_NOT_ALLOWED"


def test_review_rejects_an_illegal_transition_and_an_unvalidated_approval(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id, _ = _seed_project(client, name="Transitions")
    item, _ = _mandatory_item(client, project_id=project_id)
    url = f"/v1/response-matrix/{item['matrix_item_id']}:review?project_id={project_id}"

    illegal = client.post(url, json={"review_status": "APPROVED", "expected_version": 1})
    assert illegal.status_code == 409, _json(illegal)
    assert _json(illegal)["code"] == "INVALID_REVIEW_TRANSITION"

    submitted = client.post(url, json={"review_status": "NEEDS_REVIEW", "expected_version": 1})
    assert submitted.status_code == 200, _json(submitted)
    blocked = client.post(url, json={"review_status": "APPROVED", "expected_version": 2})
    assert blocked.status_code == 409, _json(blocked)
    assert _json(blocked)["code"] == "REVIEW_NOT_ALLOWED"


def test_review_rejects_approval_when_validation_needs_review(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id, _ = _seed_project(client, name="Needs review approval")
    item, requirement = _mandatory_item(client, project_id=project_id)
    evidence = requirement["evidence"][0]
    updated = client.patch(
        f"/v1/response-matrix/{item['matrix_item_id']}?project_id={project_id}",
        json={
            "expected_version": item["version"],
            "response_text": "我们完全满足全部招标要求。",
            "evidence": [
                {
                    "document_id": evidence["document_id"],
                    "page_number": evidence["page_number"],
                    "block_id": evidence["block_id"],
                }
            ],
        },
    )
    assert updated.status_code == 200, _json(updated)
    validated = _json(client.post(f"/v1/projects/{project_id}/response-matrix:validate"))
    validated_item = next(
        entry for entry in validated["items"] if entry["matrix_item_id"] == item["matrix_item_id"]
    )
    assert validated_item["validation_status"] == "NEEDS_REVIEW"

    submitted = client.post(
        f"/v1/response-matrix/{item['matrix_item_id']}:review?project_id={project_id}",
        json={"review_status": "NEEDS_REVIEW", "expected_version": validated_item["version"]},
    )
    assert submitted.status_code == 200, _json(submitted)
    approved = client.post(
        f"/v1/response-matrix/{item['matrix_item_id']}:review?project_id={project_id}",
        json={
            "review_status": "APPROVED",
            "expected_version": _json(submitted)["item"]["version"],
        },
    )
    assert approved.status_code == 409, _json(approved)
    assert _json(approved)["code"] == "REVIEW_NOT_ALLOWED"


def test_a_stale_version_loses_the_review_race(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id, _ = _seed_project(client, name="Concurrency")
    item, _ = _mandatory_item(client, project_id=project_id)
    url = f"/v1/response-matrix/{item['matrix_item_id']}:review?project_id={project_id}"

    first = client.post(url, json={"review_status": "NEEDS_REVIEW", "expected_version": 1})
    assert first.status_code == 200, _json(first)

    second = client.post(url, json={"review_status": "REJECTED", "expected_version": 1})
    assert second.status_code == 409, _json(second)
    assert _json(second)["code"] == "RESPONSE_MATRIX_VERSION_CONFLICT"

    history = _json(
        client.get(
            f"/v1/response-matrix/{item['matrix_item_id']}/review-history?project_id={project_id}"
        )
    )
    assert history["total"] == 1


def test_response_edits_cannot_retarget_a_requirement_or_another_project(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id, _ = _seed_project(client, name="Owner")
    other_project_id, _ = _seed_project(client, name="Other")
    item, requirement = _mandatory_item(client, project_id=project_id)
    other_item, other_requirement = _mandatory_item(client, project_id=other_project_id)

    tampered = client.patch(
        f"/v1/response-matrix/{item['matrix_item_id']}?project_id={project_id}",
        json={
            "expected_version": 1,
            "requirement_id": other_requirement["requirement_id"],
            "project_id": other_project_id,
        },
    )
    assert tampered.status_code == 422, _json(tampered)

    foreign_evidence = other_requirement["evidence"][0]
    stolen = client.patch(
        f"/v1/response-matrix/{item['matrix_item_id']}?project_id={project_id}",
        json={
            "expected_version": 1,
            "response_text": "引用了别的项目的原文",
            "evidence": [
                {
                    "document_id": foreign_evidence["document_id"],
                    "page_number": foreign_evidence["page_number"],
                    "block_id": foreign_evidence["block_id"],
                }
            ],
        },
    )
    assert stolen.status_code == 400, _json(stolen)
    assert _json(stolen)["code"] == "EVIDENCE_SOURCE_NOT_FOUND"

    assert requirement["project_id"] == project_id
    assert other_item["project_id"] == other_project_id


def test_deleted_response_evidence_document_invalidates_matrix_item(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id, _ = _seed_project(client, name="Deleted evidence")
    support_response = client.post(
        f"/v1/projects/{project_id}/documents",
        files={
            "file": (
                "support.docx",
                _simple_docx("企业已提供有效的营业执照副本。", []),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert support_response.status_code == 200, _json(support_response)
    support = _json(support_response)["document"]["document_id"]
    _parse(client, document_id=support)
    support_blocks = _json(client.get(f"/v1/documents/{support}/blocks"))["blocks"]
    assert support_blocks
    item, _ = _mandatory_item(client, project_id=project_id)

    updated = client.patch(
        f"/v1/response-matrix/{item['matrix_item_id']}?project_id={project_id}",
        json={
            "expected_version": item["version"],
            "response_text": "已提供有效的营业执照副本，见企业资质附件。",
            "evidence": [
                {
                    "document_id": support,
                    "page_number": support_blocks[0]["page_number"],
                    "block_id": support_blocks[0]["block_id"],
                }
            ],
        },
    )
    assert updated.status_code == 200, _json(updated)
    deleted = client.delete(f"/v1/documents/{support}")
    assert deleted.status_code == 200, _json(deleted)

    validated = _json(client.post(f"/v1/projects/{project_id}/response-matrix:validate"))
    validated_item = next(
        entry for entry in validated["items"] if entry["matrix_item_id"] == item["matrix_item_id"]
    )
    assert validated_item["validation_status"] == "FAIL"
    deleted_source = [
        result
        for result in validated_item["rule_results"]
        if result["rule_code"] == RuleCode.DELETED_SOURCE_INVALID.value
    ]
    assert deleted_source == [
        {
            "rule_code": RuleCode.DELETED_SOURCE_INVALID.value,
            "status": "FAIL",
            "message": "a referenced source document was deleted",
        }
    ]


def test_cross_project_access_is_a_plain_404(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id, _ = _seed_project(client, name="Mine")
    other_project_id, _ = _seed_project(client, name="Theirs")
    item, _ = _mandatory_item(client, project_id=project_id)

    for url in (
        f"/v1/response-matrix/{item['matrix_item_id']}/validation?project_id={other_project_id}",
        f"/v1/response-matrix/{item['matrix_item_id']}/review-history"
        f"?project_id={other_project_id}",
    ):
        response = client.get(url)
        assert response.status_code == 404, (url, _json(response))
        assert _json(response)["code"] == "MATRIX_ITEM_NOT_FOUND"

    review = client.post(
        f"/v1/response-matrix/{item['matrix_item_id']}:review?project_id={other_project_id}",
        json={"review_status": "NEEDS_REVIEW", "expected_version": 1},
    )
    assert review.status_code == 404, _json(review)
    assert _json(review)["code"] == "MATRIX_ITEM_NOT_FOUND"


def test_review_agent_generates_suggestions_and_keeps_review_state_read_only(
    tmp_path: Path,
) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id, _ = _seed_project(client, name="Review agent checklist")
    item, _ = _mandatory_item(client, project_id=project_id)

    response = client.post(
        f"/v1/projects/{project_id}/review-agent-runs",
        json={},
        headers={"Idempotency-Key": "review-agent-checklist"},
    )
    assert response.status_code == 200, _json(response)
    payload = _json(response)
    suggestions = payload["review_suggestions"]
    reason_codes = {suggestion["reason_code"] for suggestion in suggestions}

    assert payload["review_agent_run"]["status"] == "COMPLETED"
    assert payload["total"] == len(suggestions)
    assert ReviewSuggestionReasonCode.MISSING_MANDATORY_RESPONSE_TEXT.value in reason_codes
    assert ReviewSuggestionReasonCode.RESPONSE_MISSING_EVIDENCE.value in reason_codes
    assert {suggestion["suggested_action"] for suggestion in suggestions} <= {
        "NEEDS_REVIEW",
        "REJECTED",
        "HUMAN_REVIEW",
    }

    matrix = _json(client.get(f"/v1/projects/{project_id}/response-matrix"))
    reviewed = next(
        entry for entry in matrix["items"] if entry["matrix_item_id"] == item["matrix_item_id"]
    )
    assert reviewed["review_status"] == "DRAFT"
    assert reviewed["validation_status"] == "DRAFT"

    repeated = client.post(
        f"/v1/projects/{project_id}/review-agent-runs",
        json={},
        headers={"Idempotency-Key": "review-agent-checklist"},
    )
    assert repeated.status_code == 200, _json(repeated)
    assert _json(repeated) == payload

    latest = client.get(f"/v1/projects/{project_id}/review-suggestions")
    assert latest.status_code == 200, _json(latest)
    assert _json(latest)["review_agent_run_id"] == payload["review_agent_run"]["run_id"]
    assert _json(latest)["total"] == payload["total"]


def test_review_agent_detects_deleted_evidence_and_unsupported_commitments(
    tmp_path: Path,
) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id, _ = _seed_project(client, name="Review agent evidence")
    support_response = client.post(
        f"/v1/projects/{project_id}/documents",
        files={
            "file": (
                "support.docx",
                _simple_docx("企业已提供有效的营业执照副本。", []),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert support_response.status_code == 200, _json(support_response)
    support_document_id = _json(support_response)["document"]["document_id"]
    _parse(client, document_id=support_document_id)
    support_blocks = _json(client.get(f"/v1/documents/{support_document_id}/blocks"))["blocks"]
    assert support_blocks

    item, requirement = _mandatory_item(client, project_id=project_id)
    evidence = requirement["evidence"][0]
    updated = client.patch(
        f"/v1/response-matrix/{item['matrix_item_id']}?project_id={project_id}",
        json={
            "expected_version": item["version"],
            "response_text": "我们完全满足全部招标要求，见企业资质附件。",
            "evidence": [
                {
                    "document_id": support_document_id,
                    "page_number": support_blocks[0]["page_number"],
                    "block_id": support_blocks[0]["block_id"],
                }
            ],
        },
    )
    assert updated.status_code == 200, _json(updated)
    deleted = client.delete(f"/v1/documents/{support_document_id}")
    assert deleted.status_code == 200, _json(deleted)

    response = client.post(
        f"/v1/projects/{project_id}/review-agent-runs",
        json={},
        headers={"Idempotency-Key": "review-agent-evidence"},
    )
    assert response.status_code == 200, _json(response)
    suggestions = _json(response)["review_suggestions"]
    reason_codes = {suggestion["reason_code"] for suggestion in suggestions}

    assert ReviewSuggestionReasonCode.DELETED_OR_UNAVAILABLE_EVIDENCE_SOURCE.value in reason_codes
    assert ReviewSuggestionReasonCode.UNSUPPORTED_COMMITMENT_WITHOUT_EVIDENCE.value in reason_codes
    assert {suggestion["suggested_action"] for suggestion in suggestions} >= {
        "REJECTED",
        "HUMAN_REVIEW",
    }

    assert evidence["document_id"] == requirement["evidence"][0]["document_id"]


def test_review_agent_flags_incomplete_technical_parameters_and_cross_project_access(
    tmp_path: Path,
) -> None:
    client = TestClient(_app(tmp_path / "data", with_technical_parameter_provider=True))
    project_id, document_id = _seed_project(client, name="Review agent technical")
    technical_run = client.post(
        f"/v1/projects/{project_id}/technical-parameter-runs",
        json={"document_id": document_id, "max_retries": 0},
    )
    assert technical_run.status_code == 200, _json(technical_run)
    technical_run_payload = _json(technical_run)["technical_parameter_run"]
    assert technical_run_payload is not None

    item, requirement = _technical_requirement_item(client, project_id=project_id)
    evidence = requirement["evidence"][0]
    updated = client.patch(
        f"/v1/response-matrix/{item['matrix_item_id']}?project_id={project_id}",
        json={
            "expected_version": item["version"],
            "response_text": "系统响应时间不高于2秒。",
            "evidence": [
                {
                    "document_id": evidence["document_id"],
                    "page_number": evidence["page_number"],
                    "block_id": evidence["block_id"],
                }
            ],
        },
    )
    assert updated.status_code == 200, _json(updated)

    repo = DocumentRepository(tmp_path / "data" / "app.sqlite3")
    technical_items = repo.list_technical_parameter_items(project_id=project_id)
    assert technical_items
    matching = [
        entry for entry in technical_items if entry.parameter_id == item["technical_parameter_id"]
    ]
    assert len(matching) == 1
    incomplete = matching[0].model_copy(update={"expected_value": None, "needs_review": True})
    repo.replace_technical_parameter_items(
        project_id=project_id,
        technical_parameter_run_id=technical_run_payload["run_id"],
        document_id=document_id,
        items=[
            incomplete if entry.parameter_id == incomplete.parameter_id else entry
            for entry in technical_items
        ],
    )

    response = client.post(
        f"/v1/projects/{project_id}/review-agent-runs",
        json={},
        headers={"Idempotency-Key": "review-agent-technical"},
    )
    assert response.status_code == 200, _json(response)
    suggestions = _json(response)["review_suggestions"]
    reason_codes = {suggestion["reason_code"] for suggestion in suggestions}

    assert ReviewSuggestionReasonCode.INCOMPLETE_TECHNICAL_PARAMETER.value in reason_codes

    other_project_id = _create_project(client, name="Other review agent")
    blocked = client.get(
        f"/v1/review-agent-runs/{_json(response)['review_agent_run']['run_id']}?project_id={other_project_id}"
    )
    assert blocked.status_code == 404, _json(blocked)
    assert _json(blocked)["code"] == "REVIEW_AGENT_RUN_NOT_FOUND"


def test_review_agent_routes_return_structured_errors_and_reject_forbidden_body(
    tmp_path: Path,
) -> None:
    client = TestClient(_app(tmp_path / "data"))
    app = cast(Any, client.app)
    object.__setattr__(app.state.bundle, "review_agent_service", None)
    project_id = _create_project(client, name="Review agent errors")

    response = client.post(f"/v1/projects/{project_id}/review-agent-runs", json={})
    assert response.status_code == 503, _json(response)
    payload = _json(response)
    assert payload["code"] == "REVIEW_AGENT_SERVICE_UNAVAILABLE"
    assert payload["request_id"]
    assert "Traceback" not in payload["message"]

    rejected = client.post(
        f"/v1/projects/{project_id}/review-agent-runs",
        json={"model_name": "not-allowed"},
    )
    assert rejected.status_code == 422, _json(rejected)

    validation_client = TestClient(_app(tmp_path / "validation-data"))
    validation_project_id = _create_project(validation_client, name="Review agent validation")
    blank_idempotency = validation_client.post(
        f"/v1/projects/{validation_project_id}/review-agent-runs",
        json={},
        headers={"Idempotency-Key": "   "},
    )
    assert blank_idempotency.status_code == 400, _json(blank_idempotency)
    assert _json(blank_idempotency)["code"] == "REVIEW_AGENT_REQUEST_INVALID"


def test_requirement_runs_reuse_and_reject_an_idempotency_key(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id = _create_project(client, name="Idempotency")
    document_id = _upload(client, project_id=project_id)
    _parse(client, document_id=document_id)

    headers = {"Idempotency-Key": "requirement-key-1"}
    first = client.post(
        f"/v1/projects/{project_id}/requirement-runs",
        json={"document_id": document_id},
        headers=headers,
    )
    assert first.status_code == 200, _json(first)
    repeated = client.post(
        f"/v1/projects/{project_id}/requirement-runs",
        json={"document_id": document_id},
        headers=headers,
    )
    assert repeated.status_code == 200, _json(repeated)
    assert _json(repeated) == _json(first)

    conflicting = client.post(
        f"/v1/projects/{project_id}/requirement-runs",
        json={"document_id": document_id, "max_retries": 1},
        headers=headers,
    )
    assert conflicting.status_code == 409, _json(conflicting)
    assert _json(conflicting)["code"] == "IDEMPOTENCY_KEY_CONFLICT"


def test_requirement_runs_reject_unparsed_and_deleted_documents(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id = _create_project(client, name="Document states")
    unparsed_id = _upload(client, project_id=project_id, filename="unparsed.docx")

    unparsed = client.post(
        f"/v1/projects/{project_id}/requirement-runs", json={"document_id": unparsed_id}
    )
    assert unparsed.status_code == 400, _json(unparsed)
    assert _json(unparsed)["request_id"]

    deleted = client.delete(f"/v1/documents/{unparsed_id}")
    assert deleted.status_code == 200, _json(deleted)
    missing = client.post(
        f"/v1/projects/{project_id}/requirement-runs", json={"document_id": unparsed_id}
    )
    assert missing.status_code == 404, _json(missing)
    assert _json(missing)["code"] == "DOCUMENT_NOT_FOUND"


def test_deleting_the_source_document_hides_its_requirements_and_matrix(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id, document_id = _seed_project(client, name="Deleted source")
    _mandatory_item(client, project_id=project_id)

    deleted = client.delete(f"/v1/documents/{document_id}")
    assert deleted.status_code == 200, _json(deleted)

    assert _json(client.get(f"/v1/projects/{project_id}/requirements"))["total"] == 0
    assert _json(client.get(f"/v1/projects/{project_id}/response-matrix"))["total"] == 0
    assert _json(client.post(f"/v1/projects/{project_id}/response-matrix:validate"))["total"] == 0


def test_requirement_routes_return_a_structured_503_without_a_provider(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data", with_requirement_provider=False))
    project_id = _create_project(client, name="Unconfigured")
    document_id = _upload(client, project_id=project_id)
    _parse(client, document_id=document_id)

    response = client.post(
        f"/v1/projects/{project_id}/requirement-runs", json={"document_id": document_id}
    )
    assert response.status_code == 503, _json(response)
    payload = _json(response)
    assert payload["code"] == "REQUIREMENT_SERVICE_UNAVAILABLE"
    assert payload["request_id"]
    assert "Traceback" not in payload["message"]


def test_the_request_body_cannot_select_a_model_or_prompt(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path / "data"))
    project_id = _create_project(client, name="Body limits")
    document_id = _upload(client, project_id=project_id)
    _parse(client, document_id=document_id)

    for forbidden in ("model_name", "prompt_version", "data_level", "deployment_mode"):
        response = client.post(
            f"/v1/projects/{project_id}/requirement-runs",
            json={"document_id": document_id, forbidden: "anything"},
        )
        assert response.status_code == 422, (forbidden, _json(response))
