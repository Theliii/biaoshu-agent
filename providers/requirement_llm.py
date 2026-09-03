"""Deterministic, offline requirement extraction provider used for local runs.

The provider never leaves the process. Its only input is the ``<document_blocks>``
section that ``RequirementAgent`` already put in the prompt, and every emitted
requirement quotes a literal slice of the block it came from, so
``agents.requirements_parser`` validates real source references instead of invented
ones. Output is reproducible: no clock, randomness or network is involved. Items are
always marked ``needs_review`` because a regex can locate an obligation but cannot judge
one.
"""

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

from agents.requirements import RequirementOutputEnvelope

from .interfaces import LLMRequest, LLMResponse, ProviderError, ProviderTimeoutError

DETERMINISTIC_REQUIREMENT_PROVIDER_NAME = "deterministic-requirement-llm"
DETERMINISTIC_REQUIREMENT_PROVIDER_ENDPOINT = "local://deterministic-requirement-llm"

_CONFIDENCE = 0.4
_MAX_ITEMS = 100
_MAX_QUOTE_LENGTH = 400
_MIN_QUOTE_LENGTH = 4
_SEGMENT_SPLIT_PATTERN = re.compile(r"[。；;\n]")

_METADATA_PATTERN = re.compile(r"^(?P<key>[a-z_]+)=(?P<value>.*)$")
_BLOCK_CONTENT_OPEN = "<block_content>"
_BLOCK_CONTENT_CLOSE = "</block_content>"
_TABLE_CONTENT_OPEN = "<table_reference_content>"
_TABLE_CONTENT_CLOSE = "</table_reference_content>"

# A segment only becomes a requirement when it carries an obligation marker. Anything
# else is prose and is skipped rather than guessed at.
_REQUIREMENT_MARKERS: tuple[str, ...] = (
    "必须",
    "应当",
    "应",
    "须",
    "不得",
    "禁止",
    "提供",
    "具备",
    "满足",
    "要求",
    "不低于",
    "不高于",
    "不少于",
    "不超过",
    "≥",
    "≤",
)

# Ordered most specific first: the first group whose keyword appears decides the type.
_TYPE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("scoring", ("评分", "得分", "分值", "计分")),
    ("qualification", ("资质", "资格", "营业执照", "业绩", "认证", "授权", "许可")),
    ("commercial", ("报价", "价格", "付款", "商务", "费用", "税率")),
    ("delivery", ("交付", "交货", "工期", "到货", "实施周期", "上线")),
    ("service", ("服务", "售后", "培训", "运维", "质保", "维保")),
    ("compliance", ("保密", "合规", "法律", "廉洁", "信用", "廉政")),
    ("technical", ("技术", "参数", "性能", "配置", "响应时间", "并发", "≥", "≤")),
)
_DEFAULT_TYPE = "other"


@dataclass(frozen=True, slots=True)
class _SourceSegment:
    document_id: str
    page_number: int
    block_id: str
    text: str


@dataclass(frozen=True, slots=True)
class DeterministicRequirementLLMProvider:
    """Rule-based stand-in for a requirement extraction LLM."""

    provider_name: str = DETERMINISTIC_REQUIREMENT_PROVIDER_NAME
    endpoint: str = DETERMINISTIC_REQUIREMENT_PROVIDER_ENDPOINT

    def generate(self, request: LLMRequest) -> LLMResponse:
        requirements: list[dict[str, object]] = []
        seen: set[tuple[str, str, str]] = set()
        for segment in _parse_source_segments(request.user_prompt):
            for quote in _requirement_quotes(segment):
                key = (segment.document_id, segment.block_id, quote)
                if key in seen:
                    continue
                seen.add(key)
                requirements.append(_requirement_item(segment=segment, quote=quote))
                if len(requirements) >= _MAX_ITEMS:
                    break
            if len(requirements) >= _MAX_ITEMS:
                break
        content = json.dumps({"requirements": requirements}, ensure_ascii=False, sort_keys=True)
        return LLMResponse(content=content, model_name=request.model_name)


@dataclass(frozen=True, slots=True)
class HttpRequirementLLMProviderConfig:
    """Configuration for the repo-defined remote requirement HTTP contract."""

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
            raise ValueError("requirement endpoint configuration is required")
        if not model_name:
            raise ValueError("requirement model name configuration is required")
        if not tenant_id:
            raise ValueError("requirement tenant configuration is required")
        if not auth_token:
            raise ValueError("requirement auth token configuration is required")
        if not vendor_key:
            raise ValueError("requirement vendor key configuration is required")
        if not provider_name:
            raise ValueError("requirement provider name configuration is required")
        if not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("requirement timeout configuration must be positive and finite")
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("requirement endpoint scheme must be http or https")
        if not parsed.netloc:
            raise ValueError("requirement endpoint must include a host")
        object.__setattr__(self, "endpoint", endpoint)
        object.__setattr__(self, "model_name", model_name)
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "auth_token", auth_token)
        object.__setattr__(self, "vendor_key", vendor_key)
        object.__setattr__(self, "provider_name", provider_name)


@dataclass(frozen=True, slots=True)
class HttpRequirementLLMProvider:
    """Remote requirement extraction LLM adapter for the stable HTTP contract."""

    config: HttpRequirementLLMProviderConfig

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
            "operation": "extract_requirements",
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
                raise ProviderTimeoutError("requirement provider request timed out") from exc
            raise ProviderError("requirement provider request failed") from exc
        except TimeoutError as exc:
            raise ProviderTimeoutError("requirement provider request timed out") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise ProviderTimeoutError("requirement provider request timed out") from exc
            raise ProviderError("requirement provider network request failed") from exc
        if status < 200 or status >= 300:
            raise ProviderError("requirement provider request failed")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderError("requirement provider returned invalid json") from exc
        if not isinstance(payload, dict):
            raise ProviderError("requirement provider returned invalid response")
        return cast(dict[str, Any], payload)

    def _request_headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.config.auth_token}",
            "X-Bid-Agent-Tenant-ID": self.config.tenant_id,
            "X-Bid-Agent-Vendor-Key": self.config.vendor_key,
            "X-Bid-Agent-Provider": "requirement",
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
            raise ProviderError("requirement provider returned invalid response")
        try:
            envelope = RequirementOutputEnvelope.model_validate(content_payload)
        except ValidationError as exc:
            raise ProviderError("requirement provider returned invalid requirement schema") from exc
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
            raise ProviderError("requirement provider returned invalid requirement json") from exc
        if not isinstance(parsed, dict):
            raise ProviderError("requirement provider returned invalid requirement schema")
        return cast(dict[str, Any], parsed)


def build_requirement_llm_provider_from_environment(
    *,
    prefix: str = "BID_AGENT_REQUIREMENT_",
    environment: Mapping[str, str] | None = None,
) -> DeterministicRequirementLLMProvider | None:
    """Return the configured requirement provider, or None when extraction is disabled.

    Returning None keeps the structured 503 for unconfigured requirement extraction
    instead of silently substituting a stand-in provider.
    """

    env = os.environ if environment is None else environment
    kind = env.get(f"{prefix}PROVIDER_KIND", "").strip().lower().replace("-", "_")
    if kind in {"", "none", "disabled"}:
        return None
    if kind in {"fake", "local", "heuristic", "local_heuristic"}:
        return DeterministicRequirementLLMProvider()
    if kind in {"http", "vendor"}:
        raise RuntimeError(
            "requirement provider kind requires an HTTP LLM adapter that this deployment "
            "does not implement"
        )
    raise RuntimeError(
        "requirement provider kind must be fake, local, heuristic, none, disabled, http, or vendor"
    )


def _parse_source_segments(prompt: str) -> list[_SourceSegment]:
    segments: list[_SourceSegment] = []
    metadata: dict[str, str] = {}
    for line in prompt.splitlines():
        stripped = line.strip()
        if stripped in {"<block_metadata>", "<table_reference_metadata>"}:
            metadata = {}
            continue
        metadata_match = _METADATA_PATTERN.match(stripped)
        if metadata_match is not None:
            metadata[metadata_match.group("key")] = metadata_match.group("value")
            continue
        if stripped in {_BLOCK_CONTENT_OPEN, _TABLE_CONTENT_OPEN, _BLOCK_CONTENT_CLOSE}:
            continue
        if stripped == _TABLE_CONTENT_CLOSE:
            continue
        segment = _segment_from(metadata=metadata, content_line=stripped)
        if segment is not None:
            segments.append(segment)
    return segments


def _segment_from(*, metadata: Mapping[str, str], content_line: str) -> _SourceSegment | None:
    if not content_line.startswith('"'):
        return None
    document_id = metadata.get("document_id", "").strip()
    block_id = metadata.get("block_id", "").strip()
    page_no = metadata.get("page_no", "").strip()
    if not document_id or not block_id or not page_no.isdigit():
        return None
    try:
        text = json.loads(content_line)
    except json.JSONDecodeError:
        return None
    if not isinstance(text, str) or not text.strip():
        return None
    return _SourceSegment(
        document_id=document_id,
        page_number=int(page_no),
        block_id=block_id,
        text=text,
    )


def _requirement_quotes(segment: _SourceSegment) -> list[str]:
    quotes: list[str] = []
    for raw in _SEGMENT_SPLIT_PATTERN.split(segment.text):
        quote = raw.strip()
        if len(quote) < _MIN_QUOTE_LENGTH or len(quote) > _MAX_QUOTE_LENGTH:
            continue
        if not any(marker in quote for marker in _REQUIREMENT_MARKERS):
            continue
        quotes.append(quote)
    return quotes


def _requirement_item(*, segment: _SourceSegment, quote: str) -> dict[str, object]:
    return {
        "requirement_text": quote,
        "requirement_type": _requirement_type(quote),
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


def _requirement_type(quote: str) -> str:
    for requirement_type, keywords in _TYPE_KEYWORDS:
        if any(keyword in quote for keyword in keywords):
            return requirement_type
    return _DEFAULT_TYPE


def _coerce_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _coerce_non_negative_int(value: object) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ProviderError("requirement provider returned invalid response")
    if isinstance(value, int) and value >= 0:
        return value
    raise ProviderError("requirement provider returned invalid response")


__all__ = [
    "DETERMINISTIC_REQUIREMENT_PROVIDER_ENDPOINT",
    "DETERMINISTIC_REQUIREMENT_PROVIDER_NAME",
    "DeterministicRequirementLLMProvider",
    "HttpRequirementLLMProvider",
    "HttpRequirementLLMProviderConfig",
    "build_requirement_llm_provider_from_environment",
]
