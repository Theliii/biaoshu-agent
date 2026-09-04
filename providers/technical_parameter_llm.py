"""Deterministic, offline technical-parameter extraction provider."""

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

from agents.technical_parameters import TechnicalParameterOutputEnvelope

from .interfaces import LLMRequest, LLMResponse, ProviderError, ProviderTimeoutError

DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_NAME = "deterministic-technical-parameter-llm"
DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT = (
    "local://deterministic-technical-parameter-llm"
)

_CONFIDENCE = 0.45
_MAX_ITEMS = 100
_MAX_QUOTE_LENGTH = 500
_SEGMENT_SPLIT_PATTERN = re.compile(r"[。；;\n]")
_ALLOWED_OPERATORS = frozenset({">=", "<=", ">", "<", "="})
_ALLOWED_CATEGORIES = frozenset({"technical", "performance", "capacity"})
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


@dataclass(frozen=True, slots=True)
class HttpTechnicalParameterLLMProviderConfig:
    """Configuration for the repo-defined remote technical parameter HTTP contract."""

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
            raise ValueError("technical parameter endpoint configuration is required")
        if not model_name:
            raise ValueError("technical parameter model name configuration is required")
        if not tenant_id:
            raise ValueError("technical parameter tenant configuration is required")
        if not auth_token:
            raise ValueError("technical parameter auth token configuration is required")
        if not vendor_key:
            raise ValueError("technical parameter vendor key configuration is required")
        if not provider_name:
            raise ValueError("technical parameter provider name configuration is required")
        if not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError(
                "technical parameter timeout configuration must be positive and finite"
            )
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("technical parameter endpoint scheme must be http or https")
        if not parsed.netloc:
            raise ValueError("technical parameter endpoint must include a host")
        object.__setattr__(self, "endpoint", endpoint)
        object.__setattr__(self, "model_name", model_name)
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "auth_token", auth_token)
        object.__setattr__(self, "vendor_key", vendor_key)
        object.__setattr__(self, "provider_name", provider_name)


@dataclass(frozen=True, slots=True)
class HttpTechnicalParameterLLMProvider:
    """Remote technical parameter extraction LLM adapter for the stable HTTP contract."""

    config: HttpTechnicalParameterLLMProviderConfig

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
            "operation": "extract_technical_parameters",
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
                raise ProviderTimeoutError(
                    "technical parameter provider request timed out"
                ) from exc
            raise ProviderError("technical parameter provider request failed") from exc
        except TimeoutError as exc:
            raise ProviderTimeoutError("technical parameter provider request timed out") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise ProviderTimeoutError(
                    "technical parameter provider request timed out"
                ) from exc
            raise ProviderError("technical parameter provider network request failed") from exc
        if status < 200 or status >= 300:
            raise ProviderError("technical parameter provider request failed")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderError("technical parameter provider returned invalid json") from exc
        if not isinstance(payload, dict):
            raise ProviderError("technical parameter provider returned invalid response")
        return cast(dict[str, Any], payload)

    def _request_headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.config.auth_token}",
            "X-Bid-Agent-Tenant-ID": self.config.tenant_id,
            "X-Bid-Agent-Vendor-Key": self.config.vendor_key,
            "X-Bid-Agent-Provider": "technical_parameter",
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
            raise ProviderError("technical parameter provider returned invalid response")
        try:
            envelope = TechnicalParameterOutputEnvelope.model_validate(content_payload)
        except ValidationError as exc:
            raise ProviderError(
                "technical parameter provider returned invalid technical parameter schema"
            ) from exc
        self._validate_envelope(envelope)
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
            raise ProviderError(
                "technical parameter provider returned invalid technical parameter json"
            ) from exc
        if not isinstance(parsed, dict):
            raise ProviderError(
                "technical parameter provider returned invalid technical parameter schema"
            )
        return cast(dict[str, Any], parsed)

    def _validate_envelope(self, envelope: TechnicalParameterOutputEnvelope) -> None:
        for index, item in enumerate(envelope.parameters):
            if item.operator is not None and item.operator not in _ALLOWED_OPERATORS:
                raise ProviderError(
                    f"technical parameter provider returned invalid operator at parameters[{index}]"
                )
            if item.category is not None and item.category not in _ALLOWED_CATEGORIES:
                raise ProviderError(
                    f"technical parameter provider returned invalid category at parameters[{index}]"
                )


def build_technical_parameter_llm_provider_from_environment(
    *,
    prefix: str = "BID_AGENT_TECHNICAL_",
    environment: Mapping[str, str] | None = None,
) -> DeterministicTechnicalParameterLLMProvider | None:
    env = os.environ if environment is None else environment
    kind = _provider_kind_from_environment(env, prefix=prefix)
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


def _coerce_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _coerce_non_negative_int(value: object) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ProviderError("technical parameter provider returned invalid response")
    if isinstance(value, int) and value >= 0:
        return value
    raise ProviderError("technical parameter provider returned invalid response")


def _provider_kind_from_environment(environment: Mapping[str, str], *, prefix: str) -> str:
    raw_kind = environment.get(f"{prefix}PROVIDER_KIND", "").strip()
    if raw_kind:
        return raw_kind.lower().replace("-", "_")
    if prefix == "BID_AGENT_TECHNICAL_":
        legacy_kind = environment.get("BID_AGENT_TECHNICAL_PARAMETER_PROVIDER_KIND", "").strip()
        if legacy_kind:
            return legacy_kind.lower().replace("-", "_")
    return ""


__all__ = [
    "DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT",
    "DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_NAME",
    "DeterministicTechnicalParameterLLMProvider",
    "HttpTechnicalParameterLLMProvider",
    "HttpTechnicalParameterLLMProviderConfig",
    "build_technical_parameter_llm_provider_from_environment",
]
