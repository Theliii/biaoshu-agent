"""Deterministic, offline technical-parameter extraction provider."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

from .interfaces import LLMRequest, LLMResponse

DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_NAME = "deterministic-technical-parameter-llm"
DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT = (
    "local://deterministic-technical-parameter-llm"
)

_CONFIDENCE = 0.45
_MAX_ITEMS = 100
_MAX_QUOTE_LENGTH = 500
_SEGMENT_SPLIT_PATTERN = re.compile(r"[。；;\n]")
_BLOCK_HEADER_PATTERN = re.compile(
    r"^\[(?P<document_id>[^|\]]+)\|page=(?P<page_number>\d+)\|block=(?P<block_id>[^|\]]+)"
)
_TABLE_HEADER_PATTERN = re.compile(
    r"^\[(?P<document_id>[^|\]]+)\|page=(?P<page_number>\d+)\|block=(?P<block_id>[^|\]]+)"
)
_PARAMETER_PATTERN = re.compile(
    r"(?P<name>[\u4e00-\u9fffA-Za-z0-9_（）()/-]{2,30}?)"
    r"(?:指标|参数|配置|性能|容量|带宽|内存|存储|并发|延迟|响应时间|吞吐量|功耗|精度|分辨率)?"
    r"(?P<operator>不低于|不小于|不少于|不高于|不大于|不超过|至少|最多|>=|<=|≥|≤|>|<|=)"
    r"\s*(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>[A-Za-z%/\u4e00-\u9fff]+)?"
)


@dataclass(frozen=True, slots=True)
class _SourceSegment:
    document_id: str
    page_number: int
    block_id: str
    text: str


@dataclass(frozen=True, slots=True)
class DeterministicTechnicalParameterLLMProvider:
    """Rule-based stand-in for a technical parameter extraction LLM."""

    provider_name: str = DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_NAME
    endpoint: str = DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT

    def generate(self, request: LLMRequest) -> LLMResponse:
        parameters: list[dict[str, object]] = []
        seen: set[tuple[str, str, str]] = set()
        for segment in _parse_source_segments(request.user_prompt):
            for quote in _parameter_quotes(segment.text):
                match = _PARAMETER_PATTERN.search(quote)
                if match is None:
                    continue
                key = (segment.document_id, segment.block_id, quote)
                if key in seen:
                    continue
                seen.add(key)
                parameters.append(_parameter_item(segment=segment, quote=quote, match=match))
                if len(parameters) >= _MAX_ITEMS:
                    break
            if len(parameters) >= _MAX_ITEMS:
                break
        return LLMResponse(
            content=json.dumps({"parameters": parameters}, ensure_ascii=False, sort_keys=True),
            model_name=request.model_name,
        )


def build_technical_parameter_llm_provider_from_environment(
    *,
    prefix: str = "BID_AGENT_TECHNICAL_PARAMETER_",
    environment: Mapping[str, str] | None = None,
) -> DeterministicTechnicalParameterLLMProvider | None:
    env = os.environ if environment is None else environment
    kind = env.get(f"{prefix}PROVIDER_KIND", "").strip().lower().replace("-", "_")
    if kind in {"", "none", "disabled"}:
        return None
    if kind in {"fake", "local", "heuristic", "local_heuristic"}:
        return DeterministicTechnicalParameterLLMProvider()
    if kind in {"http", "vendor"}:
        raise RuntimeError(
            "technical parameter provider kind requires an HTTP LLM adapter that this deployment "
            "does not implement"
        )
    raise RuntimeError(
        "technical parameter provider kind must be fake, local, heuristic, none, disabled, "
        "http, or vendor"
    )


def _parse_source_segments(prompt: str) -> list[_SourceSegment]:
    segments: list[_SourceSegment] = []
    current: dict[str, str] | None = None
    content: list[str] = []
    for line in prompt.splitlines():
        stripped = line.strip()
        header = _BLOCK_HEADER_PATTERN.match(stripped) or _TABLE_HEADER_PATTERN.match(stripped)
        if header is not None:
            if current is not None and content:
                segments.append(_segment_from(current=current, text="\n".join(content)))
            current = header.groupdict()
            content = []
            continue
        if current is None or line.strip() in {"TEXT_BLOCKS:", "TABLE_REFERENCES:"}:
            continue
        content.append(line)
    if current is not None and content:
        segments.append(_segment_from(current=current, text="\n".join(content)))
    return segments


def _segment_from(*, current: Mapping[str, str], text: str) -> _SourceSegment:
    return _SourceSegment(
        document_id=current["document_id"],
        page_number=int(current["page_number"]),
        block_id=current["block_id"],
        text=text.strip(),
    )


def _parameter_quotes(text: str) -> list[str]:
    quotes: list[str] = []
    for raw in _SEGMENT_SPLIT_PATTERN.split(text):
        quote = raw.strip()
        if not quote or len(quote) > _MAX_QUOTE_LENGTH:
            continue
        if _PARAMETER_PATTERN.search(quote) is None:
            continue
        quotes.append(quote)
    return quotes


def _parameter_item(
    *,
    segment: _SourceSegment,
    quote: str,
    match: re.Match[str],
) -> dict[str, object]:
    operator = _normalize_operator(match.group("operator"))
    expected_value = _numeric_or_text(match.group("value"))
    unit = match.group("unit")
    name = _clean_name(match.group("name"))
    normalized = f"{name} {operator} {expected_value}{unit or ''}"
    return {
        "name": name,
        "expected_value": expected_value,
        "operator": operator,
        "unit": unit,
        "category": _category_for(quote),
        "normalized_text": normalized,
        "source_refs": [
            {
                "document_id": segment.document_id,
                "page_number": segment.page_number,
                "block_id": segment.block_id,
                "quote": quote,
            }
        ],
        "confidence": _CONFIDENCE,
        "needs_review": True,
    }


def _clean_name(value: str) -> str:
    return value.strip(" ：:，,。；;")


def _normalize_operator(value: str) -> str:
    mapping = {
        "不低于": ">=",
        "不小于": ">=",
        "不少于": ">=",
        "至少": ">=",
        "≥": ">=",
        "不高于": "<=",
        "不大于": "<=",
        "不超过": "<=",
        "最多": "<=",
        "≤": "<=",
    }
    return mapping.get(value, value)


def _numeric_or_text(value: str) -> float | int | str:
    if "." in value:
        return float(value)
    return int(value)


def _category_for(quote: str) -> str:
    if any(keyword in quote for keyword in ("响应", "延迟", "吞吐", "并发", "带宽")):
        return "performance"
    if any(keyword in quote for keyword in ("内存", "存储", "容量", "CPU", "硬盘")):
        return "capacity"
    return "technical"


__all__ = [
    "DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT",
    "DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_NAME",
    "DeterministicTechnicalParameterLLMProvider",
    "build_technical_parameter_llm_provider_from_environment",
]
