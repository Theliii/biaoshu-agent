"""Pure JSON parser and validator for requirement extraction outputs."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from .requirements import (
    RequirementItem,
    RequirementOutputItem,
    RequirementValidationIssue,
)
from .schemas import DocumentBlock, SourceRef, TableReference


class RequirementParseErrorCode(StrEnum):
    INVALID_JSON = "INVALID_JSON"
    INVALID_SCHEMA = "INVALID_SCHEMA"
    INVALID_SOURCE_REF = "INVALID_SOURCE_REF"
    EMPTY_REQUIREMENT = "EMPTY_REQUIREMENT"
    DUPLICATE_REQUIREMENT = "DUPLICATE_REQUIREMENT"
    NO_VALID_REQUIREMENTS = "NO_VALID_REQUIREMENTS"


@dataclass(frozen=True, slots=True)
class RequirementParseResult:
    requirements: tuple[RequirementItem, ...]
    validation_issues: tuple[RequirementValidationIssue, ...]


class RequirementParseError(RuntimeError):
    code: RequirementParseErrorCode
    validation_issues: tuple[RequirementValidationIssue, ...]

    def __init__(
        self,
        code: RequirementParseErrorCode,
        message: str,
        *,
        validation_issues: tuple[RequirementValidationIssue, ...] = (),
    ) -> None:
        super().__init__(message)
        self.code = code
        self.validation_issues = validation_issues


class _RequirementOutputRoot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requirements: list[dict[str, Any]]


def parse_requirement_output(
    content: str,
    *,
    document_id: str,
    blocks: tuple[DocumentBlock, ...],
    table_references: tuple[TableReference, ...] = (),
) -> RequirementParseResult:
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        raise RequirementParseError(
            RequirementParseErrorCode.INVALID_JSON,
            "requirement response is not valid JSON",
        ) from exc

    try:
        root = _RequirementOutputRoot.model_validate(parsed)
    except ValidationError as exc:
        raise RequirementParseError(
            RequirementParseErrorCode.INVALID_SCHEMA,
            "requirement response schema validation failed",
        ) from exc

    source_index = _build_source_index(blocks=blocks, table_references=table_references)
    valid_items: list[RequirementItem] = []
    validation_issues: list[RequirementValidationIssue] = []
    seen_ids: set[str] = set()

    for index, raw_item in enumerate(root.requirements):
        parsed_item, issue = _parse_requirement_item(raw_item, index=index)
        if issue is not None:
            validation_issues.append(issue)
            continue
        assert parsed_item is not None

        normalized_text = _normalize_requirement_text(parsed_item.requirement_text)
        source_ref_issue = _validate_source_refs(
            parsed_item.source_refs,
            document_id=document_id,
            source_index=source_index,
            item_index=index,
        )
        if source_ref_issue is not None:
            validation_issues.append(source_ref_issue)
            continue

        requirement_id = _build_requirement_id(
            document_id=document_id,
            requirement_text=normalized_text,
            source_refs=parsed_item.source_refs,
        )
        if requirement_id in seen_ids:
            validation_issues.append(
                RequirementValidationIssue(
                    code=RequirementParseErrorCode.DUPLICATE_REQUIREMENT.value,
                    message="duplicate requirement item skipped",
                    item_index=index,
                    source_ref=None,
                    retryable=False,
                )
            )
            continue

        seen_ids.add(requirement_id)
        valid_items.append(
            RequirementItem(
                requirement_id=requirement_id,
                requirement_text=normalized_text,
                requirement_type=parsed_item.requirement_type,
                source_refs=parsed_item.source_refs,
                confidence=parsed_item.confidence,
                needs_review=parsed_item.needs_review,
                validation_errors=(),
            )
        )

    if not valid_items:
        raise RequirementParseError(
            RequirementParseErrorCode.NO_VALID_REQUIREMENTS,
            "no valid requirements were parsed",
            validation_issues=tuple(validation_issues),
        )

    return RequirementParseResult(
        requirements=tuple(valid_items),
        validation_issues=tuple(validation_issues),
    )


def _parse_requirement_item(
    raw_item: dict[str, Any],
    *,
    index: int,
) -> tuple[RequirementOutputItem | None, RequirementValidationIssue | None]:
    try:
        item = RequirementOutputItem.model_validate(raw_item)
    except ValidationError as exc:
        code = _classification_for_item_error(exc)
        return (
            None,
            RequirementValidationIssue(
                code=code.value,
                message=_validation_message(code),
                item_index=index,
                source_ref=None,
                retryable=False,
            ),
        )
    return item, None


def _classification_for_item_error(exc: ValidationError) -> RequirementParseErrorCode:
    for error in exc.errors():
        loc = tuple(error.get("loc", ()))
        message = str(error.get("msg", ""))
        if loc == ("requirement_text",) and "must not be empty" in message:
            return RequirementParseErrorCode.EMPTY_REQUIREMENT
    return RequirementParseErrorCode.INVALID_SCHEMA


def _validation_message(code: RequirementParseErrorCode) -> str:
    messages = {
        RequirementParseErrorCode.INVALID_SCHEMA: "requirement item schema validation failed",
        RequirementParseErrorCode.EMPTY_REQUIREMENT: "requirement_text must not be empty",
        RequirementParseErrorCode.INVALID_SOURCE_REF: "source_ref does not match supplied blocks",
        RequirementParseErrorCode.DUPLICATE_REQUIREMENT: "duplicate requirement item skipped",
        RequirementParseErrorCode.NO_VALID_REQUIREMENTS: "no valid requirements were parsed",
        RequirementParseErrorCode.INVALID_JSON: "requirement response is not valid JSON",
    }
    return messages[code]


def _validate_source_refs(
    source_refs: tuple[SourceRef, ...],
    *,
    document_id: str,
    source_index: dict[tuple[str, int, str], str],
    item_index: int,
) -> RequirementValidationIssue | None:
    for source_ref in source_refs:
        if source_ref.document_id != document_id:
            return RequirementValidationIssue(
                code=RequirementParseErrorCode.INVALID_SOURCE_REF.value,
                message="source_ref does not match supplied blocks",
                item_index=item_index,
                source_ref=None,
                retryable=False,
            )
        key = (source_ref.document_id, source_ref.page_number, source_ref.block_id)
        source_text = source_index.get(key)
        if source_text is None or source_ref.quote not in source_text:
            return RequirementValidationIssue(
                code=RequirementParseErrorCode.INVALID_SOURCE_REF.value,
                message="source_ref does not match supplied blocks",
                item_index=item_index,
                source_ref=None,
                retryable=False,
            )
    return None


def _build_source_index(
    *,
    blocks: tuple[DocumentBlock, ...],
    table_references: tuple[TableReference, ...],
) -> dict[tuple[str, int, str], str]:
    source_index = {
        (block.document_id, block.page_number, block.block_id): block.text
        for block in blocks
    }
    source_index.update(
        {
            (
                table_reference.document_id,
                table_reference.page_number,
                table_reference.block_id,
            ): table_reference.quote
            for table_reference in table_references
        }
    )
    return source_index


def _normalize_requirement_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip())


def _build_requirement_id(
    *,
    document_id: str,
    requirement_text: str,
    source_refs: tuple[SourceRef, ...],
) -> str:
    payload = {
        "document_id": document_id,
        "requirement_text": requirement_text,
        "source_refs": sorted(_canonical_source_ref(source_ref) for source_ref in source_refs),
    }
    payload_json = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    return f"req-{digest}"


def _canonical_source_ref(source_ref: SourceRef) -> str:
    return "|".join(
        [
            source_ref.document_id,
            str(source_ref.page_number),
            source_ref.block_id,
            source_ref.quote,
        ]
    )
