"""Deterministic, offline scoring LLM provider used by PUBLIC_DEMO deployments."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

from .interfaces import LLMRequest, LLMResponse

DETERMINISTIC_SCORING_PROVIDER_NAME = "deterministic-scoring-llm"
DETERMINISTIC_SCORING_PROVIDER_ENDPOINT = "local://deterministic-scoring-llm"

_CATEGORY = "uncategorized"
_REQUIRED_EVIDENCE = "referenced tender text"
_CONFIDENCE = 0.5
_MAX_ITEM_NAME_LENGTH = 80
_MAX_ITEMS = 50
_NAME_TRIM_CHARS = " \t,，.。;；、|-—（）()"

# The scoring prompt prints each source block as
# `[<document_id>|page=<n>|block=<id>|type=<block_type>]` followed by its text, and each
# table reference with `|table=<name>` instead of `|type=`.
_BLOCK_HEADER_PATTERN = re.compile(
    r"^\[(?P<document_id>[^|\]]+)\|page=(?P<page_number>\d+)\|block=(?P<block_id>[^|\]]+)"
    r"\|(?:type|table)=(?P<label>[^\]]*)\]$"
)
_SECTION_MARKERS = frozenset({"TEXT_BLOCKS:", "TABLE_REFERENCES:"})
_SCORE_PATTERN = re.compile(r"(?P<score>\d{1,4})\s*分")


@dataclass(frozen=True, slots=True)
class _SourceBlock:
    document_id: str
    page_number: int
    block_id: str
    text: str


@dataclass(frozen=True, slots=True)
class DeterministicScoringLLMProvider:
    """Rule-based stand-in for a scoring LLM.

    The call never leaves the process: the only input is the `TEXT_BLOCKS` /
    `TABLE_REFERENCES` sections that `ScoringAgent` already put in the prompt, and every
    emitted item quotes the exact line it was derived from. `ScoringAgent` therefore
    validates real evidence instead of invented references, and the output is
    reproducible because no clock, randomness or network is involved. Items are always
    marked `needs_review`: a regex can locate a score but cannot judge a scoring rule.
    """

    provider_name: str = DETERMINISTIC_SCORING_PROVIDER_NAME
    endpoint: str = DETERMINISTIC_SCORING_PROVIDER_ENDPOINT

    def generate(self, request: LLMRequest) -> LLMResponse:
        items: list[dict[str, object]] = []
        for block in _parse_source_blocks(request.user_prompt):
            for item in _score_items_from_block(block):
                if len(items) >= _MAX_ITEMS:
                    break
                items.append(item)
            if len(items) >= _MAX_ITEMS:
                break
        content = json.dumps({"items": items}, ensure_ascii=False, sort_keys=True)
        return LLMResponse(content=content, model_name=request.model_name)


def build_scoring_llm_provider_from_environment(
    *,
    prefix: str = "BID_AGENT_SCORING_",
    environment: Mapping[str, str] | None = None,
) -> DeterministicScoringLLMProvider | None:
    """Return the configured scoring LLM provider, or None when scoring is disabled.

    Returning None keeps the existing structured 503 for unconfigured scoring instead of
    silently substituting a stand-in provider.
    """

    env = os.environ if environment is None else environment
    kind = env.get(f"{prefix}PROVIDER_KIND", "").strip().lower().replace("-", "_")
    if kind in {"", "none", "disabled"}:
        return None
    if kind in {"fake", "local", "heuristic", "local_heuristic"}:
        return DeterministicScoringLLMProvider()
    if kind in {"http", "vendor"}:
        raise RuntimeError(
            "scoring provider kind requires an HTTP LLM adapter that this deployment "
            "does not implement"
        )
    raise RuntimeError(
        "scoring provider kind must be fake, local, heuristic, none, disabled, http, or vendor"
    )


def _parse_source_blocks(prompt: str) -> list[_SourceBlock]:
    blocks: dict[tuple[str, int, str], _SourceBlock] = {}
    order: list[tuple[str, int, str]] = []
    current_key: tuple[str, int, str] | None = None
    current_lines: list[str] = []

    def flush() -> None:
        nonlocal current_key, current_lines
        if current_key is not None:
            text = "\n".join(current_lines).strip()
            if text and current_key not in blocks:
                blocks[current_key] = _SourceBlock(
                    document_id=current_key[0],
                    page_number=current_key[1],
                    block_id=current_key[2],
                    text=text,
                )
                order.append(current_key)
        current_key = None
        current_lines = []

    for line in prompt.splitlines():
        stripped = line.strip()
        header = _BLOCK_HEADER_PATTERN.match(stripped)
        if header is not None:
            flush()
            current_key = (
                header.group("document_id"),
                int(header.group("page_number")),
                header.group("block_id"),
            )
            continue
        if stripped in _SECTION_MARKERS:
            flush()
            continue
        if current_key is not None:
            current_lines.append(line)
    flush()
    return [blocks[key] for key in order]


def _score_items_from_block(block: _SourceBlock) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for line in block.text.splitlines():
        quote = line.strip()
        if not quote:
            continue
        match = _SCORE_PATTERN.search(quote)
        if match is None:
            continue
        items.append(
            {
                "item_name": _item_name(quote, match),
                "category": _CATEGORY,
                "max_score": int(match.group("score")),
                "scoring_rule": quote,
                "required_evidence": [_REQUIRED_EVIDENCE],
                "source_refs": [
                    {
                        "document_id": block.document_id,
                        "page_number": block.page_number,
                        "block_id": block.block_id,
                        "quote": quote,
                    }
                ],
                "confidence": _CONFIDENCE,
                "needs_review": True,
            }
        )
    return items


def _item_name(quote: str, score_match: re.Match[str]) -> str:
    # The label of a scoring line is what precedes its score, after any leading
    # "评分项：" style prefix. Lines that start with the score fall back to the remainder.
    head = quote[: score_match.start()]
    tail = quote[score_match.end() :]
    candidate = re.split(r"[：:]", head)[-1].strip(_NAME_TRIM_CHARS)
    if not candidate:
        candidate = re.split(r"[：:]", tail)[-1].strip(_NAME_TRIM_CHARS)
    if not candidate:
        candidate = quote
    if len(candidate) > _MAX_ITEM_NAME_LENGTH:
        candidate = candidate[:_MAX_ITEM_NAME_LENGTH].strip()
    return candidate


__all__ = [
    "DETERMINISTIC_SCORING_PROVIDER_ENDPOINT",
    "DETERMINISTIC_SCORING_PROVIDER_NAME",
    "DeterministicScoringLLMProvider",
    "build_scoring_llm_provider_from_environment",
]
