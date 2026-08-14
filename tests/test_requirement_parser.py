from __future__ import annotations

import json

import pytest

from agents import (
    DocumentBlock,
    RequirementParseError,
    RequirementParseErrorCode,
    RequirementParseResult,
    RequirementType,
    SourceRef,
    parse_requirement_output,
)


@pytest.fixture()
def blocks() -> tuple[DocumentBlock, ...]:
    return (
        DocumentBlock(
            document_id="doc-001",
            page_number=1,
            block_id="block-001",
            text="投标人应提供三年质保，并承担相关服务。",
        ),
        DocumentBlock(
            document_id="doc-001",
            page_number=2,
            block_id="block-002",
            text="交付周期不得超过 30 天。",
        ),
        DocumentBlock(
            document_id="doc-002",
            page_number=1,
            block_id="block-101",
            text="其他文档内容。",
        ),
    )


def _source_ref(
    *,
    document_id: str = "doc-001",
    page_number: int = 1,
    block_id: str = "block-001",
    quote: str = "投标人应提供三年质保",
) -> dict[str, object]:
    return SourceRef(
        document_id=document_id,
        page_number=page_number,
        block_id=block_id,
        quote=quote,
    ).model_dump(mode="json")


def _payload(items: list[dict[str, object]], **extra: object) -> str:
    payload: dict[str, object] = {"requirements": items}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def _valid_item(
    *,
    requirement_text: str = "投标人应提供三年质保",
    source_refs: list[dict[str, object]] | None = None,
    requirement_type: RequirementType = RequirementType.service,
    confidence: float = 0.83,
    needs_review: bool = False,
) -> dict[str, object]:
    return {
        "requirement_text": requirement_text,
        "requirement_type": requirement_type.value,
        "source_refs": source_refs or [_source_ref()],
        "confidence": confidence,
        "needs_review": needs_review,
    }


def test_parse_requirement_output_rejects_invalid_json(
    blocks: tuple[DocumentBlock, ...],
) -> None:
    with pytest.raises(RequirementParseError) as exc_info:
        parse_requirement_output(
            "{not valid json",
            document_id="doc-001",
            blocks=blocks,
        )

    assert exc_info.value.code is RequirementParseErrorCode.INVALID_JSON
    assert "not valid json" not in str(exc_info.value)


def test_parse_requirement_output_rejects_invalid_schema(
    blocks: tuple[DocumentBlock, ...],
) -> None:
    with pytest.raises(RequirementParseError) as exc_info:
        parse_requirement_output(
            _payload([_valid_item()], extra_field="x"),
            document_id="doc-001",
            blocks=blocks,
        )

    assert exc_info.value.code is RequirementParseErrorCode.INVALID_SCHEMA


def test_parse_requirement_output_rejects_requirement_id_field(
    blocks: tuple[DocumentBlock, ...],
) -> None:
    payload = _payload(
        [
            {
                **_valid_item(),
                "requirement_id": "req-001",
            }
        ]
    )

    with pytest.raises(RequirementParseError) as exc_info:
        parse_requirement_output(
            payload,
            document_id="doc-001",
            blocks=blocks,
        )

    assert exc_info.value.code is RequirementParseErrorCode.NO_VALID_REQUIREMENTS
    assert (
        exc_info.value.validation_issues[0].code
        == RequirementParseErrorCode.INVALID_SCHEMA.value
    )


def test_parse_requirement_output_rejects_missing_source_ref(
    blocks: tuple[DocumentBlock, ...],
) -> None:
    payload = _payload(
        [
            _valid_item(
                source_refs=[
                    _source_ref(page_number=9, block_id="block-999", quote="不存在"),
                ]
            )
        ]
    )

    with pytest.raises(RequirementParseError) as exc_info:
        parse_requirement_output(
            payload,
            document_id="doc-001",
            blocks=blocks,
        )

    assert exc_info.value.code is RequirementParseErrorCode.NO_VALID_REQUIREMENTS
    assert (
        exc_info.value.validation_issues[0].code
        == RequirementParseErrorCode.INVALID_SOURCE_REF.value
    )


def test_parse_requirement_output_rejects_cross_document_source_ref(
    blocks: tuple[DocumentBlock, ...],
) -> None:
    payload = _payload(
        [
            _valid_item(
                source_refs=[
                    _source_ref(
                        document_id="doc-002",
                        page_number=1,
                        block_id="block-101",
                        quote="其他文档内容",
                    ),
                ]
            )
        ]
    )

    with pytest.raises(RequirementParseError) as exc_info:
        parse_requirement_output(
            payload,
            document_id="doc-001",
            blocks=blocks,
        )

    assert exc_info.value.code is RequirementParseErrorCode.NO_VALID_REQUIREMENTS
    assert (
        exc_info.value.validation_issues[0].code
        == RequirementParseErrorCode.INVALID_SOURCE_REF.value
    )


def test_parse_requirement_output_keeps_valid_items_when_one_item_is_invalid(
    blocks: tuple[DocumentBlock, ...],
) -> None:
    payload = _payload(
        [
            _valid_item(),
            _valid_item(
                requirement_text="交付周期不得超过 30 天",
                source_refs=[
                    _source_ref(
                        page_number=2,
                        block_id="block-002",
                        quote="交付周期不得超过 30 天",
                    ),
                ],
            ),
            _valid_item(
                requirement_text="无效项",
                source_refs=[
                    _source_ref(page_number=9, block_id="block-999", quote="无效"),
                ],
            ),
        ]
    )

    result = parse_requirement_output(
        payload,
        document_id="doc-001",
        blocks=blocks,
    )

    assert len(result.requirements) == 2
    assert result.requirements[0].requirement_text == "投标人应提供三年质保"
    assert result.validation_issues[0].code == RequirementParseErrorCode.INVALID_SOURCE_REF.value


def test_parse_requirement_output_raises_when_no_valid_items(
    blocks: tuple[DocumentBlock, ...],
) -> None:
    payload = _payload(
        [
            _valid_item(
                requirement_text="   ",
            ),
            _valid_item(
                requirement_text="无效项",
                source_refs=[
                    _source_ref(page_number=9, block_id="block-999", quote="无效"),
                ],
            ),
        ]
    )

    with pytest.raises(RequirementParseError) as exc_info:
        parse_requirement_output(
            payload,
            document_id="doc-001",
            blocks=blocks,
        )

    assert exc_info.value.code is RequirementParseErrorCode.NO_VALID_REQUIREMENTS
    assert len(exc_info.value.validation_issues) == 2


def test_parse_requirement_output_dedupes_identical_requirements(
    blocks: tuple[DocumentBlock, ...],
) -> None:
    payload = _payload(
        [
            _valid_item(requirement_text="投标人应提供   三年质保"),
            _valid_item(requirement_text="投标人应提供 三年质保"),
        ]
    )

    result = parse_requirement_output(
        payload,
        document_id="doc-001",
        blocks=blocks,
    )

    assert len(result.requirements) == 1
    assert result.validation_issues[0].code == RequirementParseErrorCode.DUPLICATE_REQUIREMENT.value


def test_parse_requirement_output_normalizes_whitespace_into_requirement_id(
    blocks: tuple[DocumentBlock, ...],
) -> None:
    payload_a = _payload([_valid_item(requirement_text="投标人应提供   三年质保")])
    payload_b = _payload([_valid_item(requirement_text="投标人应提供 三年质保")])

    result_a = parse_requirement_output(
        payload_a,
        document_id="doc-001",
        blocks=blocks,
    )
    result_b = parse_requirement_output(
        payload_b,
        document_id="doc-001",
        blocks=blocks,
    )

    assert result_a.requirements[0].requirement_text == "投标人应提供 三年质保"
    assert result_a.requirements[0].requirement_id == result_b.requirements[0].requirement_id


def test_parse_requirement_output_is_stable_for_same_input(
    blocks: tuple[DocumentBlock, ...],
) -> None:
    payload = _payload([_valid_item()])

    result_a = parse_requirement_output(
        payload,
        document_id="doc-001",
        blocks=blocks,
    )
    result_b = parse_requirement_output(
        payload,
        document_id="doc-001",
        blocks=blocks,
    )

    assert result_a.requirements[0].requirement_id == result_b.requirements[0].requirement_id


def test_parse_requirement_output_changes_requirement_id_when_source_changes(
    blocks: tuple[DocumentBlock, ...],
) -> None:
    payload_a = _payload([_valid_item()])
    payload_b = _payload(
        [
            _valid_item(
                source_refs=[
                    _source_ref(
                        page_number=2,
                        block_id="block-002",
                        quote="交付周期不得超过 30 天",
                    ),
                ]
            )
        ]
    )

    result_a = parse_requirement_output(
        payload_a,
        document_id="doc-001",
        blocks=blocks,
    )
    result_b = parse_requirement_output(
        payload_b,
        document_id="doc-001",
        blocks=blocks,
    )

    assert result_a.requirements[0].requirement_id != result_b.requirements[0].requirement_id


def test_parse_requirement_output_does_not_leak_raw_response_in_issues(
    blocks: tuple[DocumentBlock, ...],
) -> None:
    raw_marker = "TOP_SECRET_RAW_RESPONSE_MARKER"
    payload = _payload(
        [
            _valid_item(
                requirement_text="无效项",
                source_refs=[
                    _source_ref(page_number=9, block_id="block-999", quote=raw_marker),
                ],
            ),
            _valid_item(
                requirement_text="投标人应提供三年质保",
            ),
        ]
    )

    result = parse_requirement_output(
        payload,
        document_id="doc-001",
        blocks=blocks,
    )

    assert all(raw_marker not in issue.message for issue in result.validation_issues)


def test_requirement_parse_result_is_immutable(blocks: tuple[DocumentBlock, ...]) -> None:
    payload = _payload([_valid_item()])
    result = parse_requirement_output(
        payload,
        document_id="doc-001",
        blocks=blocks,
    )

    assert isinstance(result, RequirementParseResult)
    assert isinstance(result.requirements, tuple)
    with pytest.raises(AttributeError):
        result.__setattr__("requirements", ())
