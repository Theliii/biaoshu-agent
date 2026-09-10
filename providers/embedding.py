"""Embedding providers.

The local hash provider is a current-environment fallback for tests and local demos. The
HTTP provider implements the deployment contract for real embedding backends while keeping
provider responses behind the repo-defined protocol.
"""

from __future__ import annotations

import hashlib
import json
import math
import urllib.error
import urllib.request
from dataclasses import dataclass
from math import isfinite
from typing import Any, cast
from urllib.parse import urlparse

from .interfaces import EmbeddingRequest, EmbeddingResponse, ProviderError, ProviderTimeoutError


@dataclass(frozen=True, slots=True)
class LocalHashEmbeddingProvider:
    model_name: str = "local-hash-embedding-v1"
    endpoint: str = "local://embedding"
    dimensions: int = 32

    def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        vectors = tuple(
            _embed_text(text, dimensions=self.dimensions) for text in request.input_texts
        )
        return EmbeddingResponse(
            model_name=self.model_name,
            vectors=vectors,
            input_tokens=sum(len(text.split()) for text in request.input_texts),
        )


@dataclass(frozen=True, slots=True)
class HttpEmbeddingProviderConfig:
    """Configuration for the repo-defined remote embedding HTTP contract."""

    endpoint: str
    model_name: str
    tenant_id: str
    auth_token: str
    vendor_key: str
    timeout_seconds: float
    dimensions: int
    provider_name: str | None = None

    def __post_init__(self) -> None:
        endpoint = self.endpoint.strip().rstrip("/")
        model_name = self.model_name.strip()
        tenant_id = self.tenant_id.strip()
        auth_token = self.auth_token.strip()
        vendor_key = self.vendor_key.strip()
        provider_name = (self.provider_name or model_name).strip()
        if not endpoint:
            raise ValueError("embedding endpoint configuration is required")
        if not model_name:
            raise ValueError("embedding model name configuration is required")
        if not tenant_id:
            raise ValueError("embedding tenant configuration is required")
        if not auth_token:
            raise ValueError("embedding auth token configuration is required")
        if not vendor_key:
            raise ValueError("embedding vendor key configuration is required")
        if not provider_name:
            raise ValueError("embedding provider name configuration is required")
        if not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("embedding timeout configuration must be positive and finite")
        if self.dimensions <= 0:
            raise ValueError("embedding dimensions configuration must be positive")
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("embedding endpoint scheme must be http or https")
        if not parsed.netloc:
            raise ValueError("embedding endpoint must include a host")
        object.__setattr__(self, "endpoint", endpoint)
        object.__setattr__(self, "model_name", model_name)
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "auth_token", auth_token)
        object.__setattr__(self, "vendor_key", vendor_key)
        object.__setattr__(self, "provider_name", provider_name)


@dataclass(frozen=True, slots=True)
class HttpEmbeddingProvider:
    """Remote embedding adapter for the stable HTTP contract used by deployment."""

    config: HttpEmbeddingProviderConfig

    @property
    def model_name(self) -> str:
        return self.config.model_name

    @property
    def provider_name(self) -> str:
        provider_name = self.config.provider_name
        if provider_name is None:
            return self.config.model_name
        return provider_name

    @property
    def endpoint(self) -> str:
        return self.config.endpoint

    def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        body = self._build_request_body(request=request)
        response_payload = self._post_json(body=body)
        return self._parse_response(response_payload, input_count=len(request.input_texts))

    def _build_request_body(self, *, request: EmbeddingRequest) -> bytes:
        payload = {
            "operation": "embed",
            "model_name": self.config.model_name,
            "tenant_id": self.config.tenant_id,
            "input_texts": list(request.input_texts),
            "dimensions": self.config.dimensions,
            "execution_context": {
                "project_id": request.execution_context.project_id,
                "request_id": request.execution_context.request_id,
                "mode": request.execution_context.mode.value,
                "data_level": request.execution_context.data_level.value,
            },
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")

    def _post_json(self, *, body: bytes) -> dict[str, Any]:
        request = urllib.request.Request(
            self.config.endpoint,
            data=body,
            method="POST",
            headers=self._request_headers(),
        )
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout_seconds) as response:
                raw = response.read()
                status = getattr(response, "status", 200)
        except urllib.error.HTTPError as exc:
            if exc.code == 504:
                raise ProviderTimeoutError("embedding provider request timed out") from exc
            raise ProviderError("embedding provider request failed") from exc
        except TimeoutError as exc:
            raise ProviderTimeoutError("embedding provider request timed out") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise ProviderTimeoutError("embedding provider request timed out") from exc
            raise ProviderError("embedding provider network request failed") from exc
        if status < 200 or status >= 300:
            raise ProviderError("embedding provider request failed")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderError("embedding provider returned invalid json") from exc
        if not isinstance(payload, dict):
            raise ProviderError("embedding provider returned invalid response")
        return cast(dict[str, Any], payload)

    def _request_headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.config.auth_token}",
            "X-Bid-Agent-Tenant-ID": self.config.tenant_id,
            "X-Bid-Agent-Vendor-Key": self.config.vendor_key,
            "X-Bid-Agent-Provider": "embedding",
            "X-Bid-Agent-Model": self.config.model_name,
        }

    def _parse_response(self, payload: dict[str, Any], *, input_count: int) -> EmbeddingResponse:
        vectors_value = payload.get("vectors")
        if not isinstance(vectors_value, list):
            raise ProviderError("embedding provider returned invalid vectors")
        vectors = tuple(_coerce_vector(vector) for vector in vectors_value)
        if len(vectors) != input_count:
            raise ProviderError("embedding provider returned an invalid vector count")
        if any(len(vector) != self.config.dimensions for vector in vectors):
            raise ProviderError("embedding provider returned an invalid vector dimension")
        model_name = _coerce_str(payload.get("model_name")) or self.config.model_name
        return EmbeddingResponse(
            model_name=model_name,
            vectors=vectors,
            input_tokens=_coerce_non_negative_int(payload.get("input_tokens")),
            latency_ms=_coerce_non_negative_int(payload.get("latency_ms")),
        )


def _coerce_vector(value: object) -> tuple[float, ...]:
    if not isinstance(value, list):
        raise ProviderError("embedding provider returned invalid vectors")
    vector: list[float] = []
    for item in value:
        if isinstance(item, bool):
            raise ProviderError("embedding provider returned invalid vector values")
        if not isinstance(item, int | float):
            raise ProviderError("embedding provider returned invalid vector values")
        number = float(item)
        if not math.isfinite(number):
            raise ProviderError("embedding provider returned invalid vector values")
        vector.append(number)
    return tuple(vector)


def _coerce_str(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    return ""


def _coerce_non_negative_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int) and value >= 0:
        return value
    return 0


def _embed_text(text: str, *, dimensions: int) -> tuple[float, ...]:
    if dimensions <= 0:
        raise ValueError("dimensions must be positive")
    vector = [0.0] * dimensions
    for token in _embedding_tokens(text):
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % dimensions
        sign = 1.0 if digest[4] % 2 == 0 else -1.0
        vector[index] += sign
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        return tuple(0.0 for _ in vector)
    return tuple(value / norm for value in vector)


def _embedding_tokens(text: str) -> tuple[str, ...]:
    normalized = text.strip().lower()
    if not normalized:
        return ()
    tokens: list[str] = []
    current = []
    for char in normalized:
        if char.isascii() and char.isalnum():
            current.append(char)
            continue
        if current:
            tokens.append("".join(current))
            current.clear()
        if not char.isspace():
            tokens.append(char)
    if current:
        tokens.append("".join(current))
    tokens.extend(
        normalized[index : index + 2]
        for index in range(len(normalized) - 1)
        if not normalized[index].isspace() and not normalized[index + 1].isspace()
    )
    return tuple(tokens)
