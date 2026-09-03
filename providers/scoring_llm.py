"""Deterministic, offline scoring LLM provider used by PUBLIC_DEMO deployments."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from typing import Any, cast
from urllib.parse import urlparse

from pydantic import ValidationError

from agents.schemas import ScoringOutputEnvelope

from .interfaces import LLMRequest, LLMResponse, ProviderError, ProviderTimeoutError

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


@dataclass(frozen=True, slots=True)
class HttpScoringLLMProviderConfig:
    """Configuration for the repo-defined remote scoring HTTP contract."""

    endpoint: str
    model_name: str
    tenant_id: str
    auth_token: str
    vendor_key: str
    timeout_seconds: float
    provider_name: str | None = None

    def __post_init__(self) -> None:
        endpoint = self.endpoint.strip().rstrip("/")
        model_name = self.model_name.strip()
        tenant_id = self.tenant_id.strip()
        auth_token = self.auth_token.strip()
        vendor_key = self.vendor_key.strip()
        provider_name = (self.provider_name or model_name).strip()
        if not endpoint:
            raise ValueError("scoring endpoint configuration is required")
        if not model_name:
            raise ValueError("scoring model name configuration is required")
        if not tenant_id:
            raise ValueError("scoring tenant configuration is required")
        if not auth_token:
            raise ValueError("scoring auth token configuration is required")
        if not vendor_key:
            raise ValueError("scoring vendor key configuration is required")
        if not provider_name:
            raise ValueError("scoring provider name configuration is required")
        if not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("scoring timeout configuration must be positive and finite")
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("scoring endpoint scheme must be http or https")
        if not parsed.netloc:
            raise ValueError("scoring endpoint must include a host")
        object.__setattr__(self, "endpoint", endpoint)
        object.__setattr__(self, "model_name", model_name)
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "auth_token", auth_token)
        object.__setattr__(self, "vendor_key", vendor_key)
        object.__setattr__(self, "provider_name", provider_name)


@dataclass(frozen=True, slots=True)
class HttpScoringLLMProvider:
    """Remote scoring LLM adapter for the stable HTTP contract used by deployment."""

    config: HttpScoringLLMProviderConfig

    @property
    def provider_name(self) -> str:
        provider_name = self.config.provider_name
        if provider_name is None:
            return self.config.model_name
        return provider_name

    @property
    def endpoint(self) -> str:
        return self.config.endpoint

    def generate(self, request: LLMRequest) -> LLMResponse:
        timeout_seconds = min(self.config.timeout_seconds, request.timeout_seconds)
        body = self._build_request_body(request=request, timeout_seconds=timeout_seconds)
        response_payload = self._post_json(body=body, timeout_seconds=timeout_seconds)
        return self._parse_response(response_payload, request_model_name=request.model_name)

    def _build_request_body(self, *, request: LLMRequest, timeout_seconds: float) -> bytes:
        payload = {
            "operation": "extract_scoring",
            "model_name": self.config.model_name,
            "tenant_id": self.config.tenant_id,
            "prompt_version": request.prompt_version,
            "system_prompt": request.system_prompt,
            "user_prompt": request.user_prompt,
            "response_schema_name": request.response_schema_name,
            "response_schema_json": request.response_schema_json or request.response_schema,
            "temperature": request.temperature,
            "timeout_seconds": timeout_seconds,
            "max_output_tokens": request.max_output_tokens,
            "execution_context": {
                "project_id": request.execution_context.project_id,
                "request_id": request.execution_context.request_id,
                "mode": request.execution_context.mode.value,
                "data_level": request.execution_context.data_level.value,
            },
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")

    def _post_json(self, *, body: bytes, timeout_seconds: float) -> dict[str, Any]:
        request = urllib.request.Request(
            self.config.endpoint,
            data=body,
            method="POST",
            headers=self._request_headers(),
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                raw = response.read()
                status = getattr(response, "status", 200)
        except urllib.error.HTTPError as exc:
            status = exc.code
            if status == 504:
                raise ProviderTimeoutError("scoring provider request timed out") from exc
            raise ProviderError("scoring provider request failed") from exc
        except TimeoutError as exc:
            raise ProviderTimeoutError("scoring provider request timed out") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise ProviderTimeoutError("scoring provider request timed out") from exc
            raise ProviderError("scoring provider network request failed") from exc
        if status < 200 or status >= 300:
            raise ProviderError("scoring provider request failed")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderError("scoring provider returned invalid json") from exc
        if not isinstance(payload, dict):
            raise ProviderError("scoring provider returned invalid response")
        return cast(dict[str, Any], payload)

    def _request_headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.config.auth_token}",
            "X-Bid-Agent-Tenant-ID": self.config.tenant_id,
            "X-Bid-Agent-Vendor-Key": self.config.vendor_key,
            "X-Bid-Agent-Provider": "scoring",
            "X-Bid-Agent-Model": self.config.model_name,
        }

    def _parse_response(
        self,
        payload: dict[str, Any],
        *,
        request_model_name: str,
    ) -> LLMResponse:
        content_value = payload.get("content")
        if isinstance(content_value, str):
            content_payload = self._parse_content_json(content_value)
        elif isinstance(content_value, dict):
            content_payload = cast(dict[str, Any], content_value)
        else:
            raise ProviderError("scoring provider returned invalid response")
        try:
            envelope = ScoringOutputEnvelope.model_validate(content_payload)
        except ValidationError as exc:
            raise ProviderError("scoring provider returned invalid scoring schema") from exc
        model_name = _coerce_str(payload.get("model_name")) or request_model_name
        content = json.dumps(
            envelope.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
        )
        return LLMResponse(
            content=content,
            model_name=model_name,
            prompt_tokens=_coerce_non_negative_int(payload.get("prompt_tokens")),
            completion_tokens=_coerce_non_negative_int(payload.get("completion_tokens")),
            total_tokens=_coerce_non_negative_int(payload.get("total_tokens")),
            latency_ms=_coerce_non_negative_int(payload.get("latency_ms")),
        )

    def _parse_content_json(self, content: str) -> dict[str, Any]:
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ProviderError("scoring provider returned invalid scoring json") from exc
        if not isinstance(parsed, dict):
            raise ProviderError("scoring provider returned invalid scoring schema")
        return cast(dict[str, Any], parsed)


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


def _coerce_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _coerce_non_negative_int(value: object) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ProviderError("scoring provider returned invalid response")
    if isinstance(value, int) and value >= 0:
        return value
    raise ProviderError("scoring provider returned invalid response")


__all__ = [
    "DETERMINISTIC_SCORING_PROVIDER_ENDPOINT",
    "DETERMINISTIC_SCORING_PROVIDER_NAME",
    "DeterministicScoringLLMProvider",
    "HttpScoringLLMProvider",
    "HttpScoringLLMProviderConfig",
    "build_scoring_llm_provider_from_environment",
]
