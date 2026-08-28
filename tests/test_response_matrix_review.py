"""Deterministic rule validation and human review for the response matrix."""

from __future__ import annotations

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
    DataRetention,
    DeploymentScope,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
)
from domain import (
    DeploymentMode,
    EvidenceReference,
    InvalidReviewTransitionError,
    MatrixResponseStatus,
    ProviderKind,
    RequirementItemRecord,
    RequirementReviewStatus,
    ResponseMatrixItem,
    RuleCode,
    RuleEvaluationContext,
    RuleResult,
    RuleStatus,
    aggregate_rule_status,
    derive_requirement_attributes,
    evaluate_response_rules,
    validate_review_transition,
)
from providers import DeterministicRequirementLLMProvider, FakeOCRProvider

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
            {"parameter_name": "响应时间", "expected_value": 2, "unit": "秒"},
            {"response_text": ""},
            RuleStatus.FAIL,
        ),
        (
            {"parameter_name": "响应时间", "expected_value": 2, "unit": "秒"},
            {"response_text": "我们满足该项要求"},
            RuleStatus.NEEDS_REVIEW,
        ),
        (
            {"parameter_name": "响应时间", "expected_value": 2, "unit": "秒"},
            {"response_text": "平均响应时间为2秒"},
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
    )
    assert result.status is expected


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


def _app(data_dir: Path, *, with_requirement_provider: bool = True) -> FastAPI:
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


def _upload(client: TestClient, *, project_id: str, filename: str = "tender.docx") -> str:
    response = client.post(
        f"/v1/projects/{project_id}/documents",
        files={
            "file": (
                filename,
                _simple_docx(TENDER_PARAGRAPH, TENDER_ROWS),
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
