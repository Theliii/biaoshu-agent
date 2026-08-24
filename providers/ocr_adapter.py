"""HTTP OCR provider adapter implementations."""

from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from math import isfinite
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

from domain import ExecutionContext
from domain.document import (
    BoundingBox,
    DocumentFileType,
    OcrPageText,
    OcrRecognitionResult,
    ParsedDocumentBlock,
)

from .fake import FakeOCRProvider
from .interfaces import OCRProvider, ProviderError, ProviderTimeoutError


class OCRProviderErrorCode(StrEnum):
    NETWORK_FAILURE = "NETWORK_FAILURE"
    AUTHENTICATION_FAILED = "AUTHENTICATION_FAILED"
    RATE_LIMITED = "RATE_LIMITED"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    INVALID_RESPONSE = "INVALID_RESPONSE"
    EMPTY_RESULT = "EMPTY_RESULT"
    INVALID_PAGE_NUMBER = "INVALID_PAGE_NUMBER"
    DUPLICATE_BLOCK_ID = "DUPLICATE_BLOCK_ID"
    INVALID_CONFIDENCE = "INVALID_CONFIDENCE"


class OCRProviderError(ProviderError):
    def __init__(
        self,
        error_code: OCRProviderErrorCode,
        message: str,
        *,
        retryable: bool,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.retryable = retryable
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class OCRRecognitionRequest:
    document_id: str
    file_path: Path
    file_type: DocumentFileType


@dataclass(frozen=True, slots=True)
class OCRProviderConfig:
    endpoint: str
    provider_name: str
    provider_version: str
    model_name: str
    timeout_seconds: float = 30.0
    api_key: str | None = None
    region: str | None = None
    request_path: str = "/v1/ocr/recognize"
    allow_http: bool = False

    def __post_init__(self) -> None:
        endpoint = self.endpoint.strip()
        provider_name = self.provider_name.strip()
        provider_version = self.provider_version.strip()
        model_name = self.model_name.strip()
        request_path = self.request_path.strip() or "/v1/ocr/recognize"
        if not endpoint:
            raise ValueError("ocr endpoint configuration is required")
        if not provider_name:
            raise ValueError("ocr provider name configuration is required")
        if not provider_version:
            raise ValueError("ocr provider version configuration is required")
        if not model_name:
            raise ValueError("ocr model name configuration is required")
        if not isfinite(self.timeout_seconds):
            raise ValueError("ocr timeout configuration must be finite")
        if self.timeout_seconds <= 0:
            raise ValueError("ocr timeout configuration must be positive")
        if self.timeout_seconds > 60:
            raise ValueError("ocr timeout configuration exceeds the maximum allowed value")
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("ocr endpoint scheme must be http or https")
        if parsed.scheme == "http" and not self.allow_http:
            raise ValueError("ocr endpoint must use https unless allow_http is enabled")
        if not parsed.netloc:
            raise ValueError("ocr endpoint must include a host")
        object.__setattr__(self, "endpoint", endpoint.rstrip("/"))
        object.__setattr__(self, "provider_name", provider_name)
        object.__setattr__(self, "provider_version", provider_version)
        object.__setattr__(self, "model_name", model_name)
        object.__setattr__(self, "request_path", request_path)

    @classmethod
    def from_environment(
        cls,
        *,
        prefix: str = "BID_AGENT_OCR_",
        environment: Mapping[str, str] | None = None,
    ) -> OCRProviderConfig:
        env = os.environ if environment is None else environment
        endpoint = env.get(f"{prefix}ENDPOINT", "").strip()
        provider_name = env.get(f"{prefix}PROVIDER_NAME", "").strip()
        provider_version = env.get(f"{prefix}PROVIDER_VERSION", "").strip()
        model_name = env.get(f"{prefix}MODEL_NAME", "").strip()
        timeout_raw = env.get(f"{prefix}TIMEOUT_SECONDS", "").strip()
        request_path = env.get(f"{prefix}REQUEST_PATH", "/v1/ocr/recognize").strip()
        region = env.get(f"{prefix}REGION", "").strip() or None
        api_key = env.get(f"{prefix}API_KEY", "").strip() or None
        allow_http = _is_truthy(env.get(f"{prefix}ALLOW_HTTP"))
        if not endpoint:
            raise RuntimeError("ocr endpoint configuration is required")
        if not provider_name:
            raise RuntimeError("ocr provider name configuration is required")
        if not provider_version:
            raise RuntimeError("ocr provider version configuration is required")
        if not model_name:
            raise RuntimeError("ocr model name configuration is required")
        if not timeout_raw:
            raise RuntimeError("ocr timeout configuration is required")
        try:
            timeout_seconds = float(timeout_raw)
        except ValueError as exc:
            raise RuntimeError("ocr timeout configuration must be numeric") from exc
        return cls(
            endpoint=endpoint,
            provider_name=provider_name,
            provider_version=provider_version,
            model_name=model_name,
            timeout_seconds=timeout_seconds,
            api_key=api_key,
            region=region,
            request_path=request_path or "/v1/ocr/recognize",
            allow_http=allow_http,
        )


@dataclass(slots=True)
class HttpOCRProviderAdapter:
    config: OCRProviderConfig
    requests: list[tuple[OCRRecognitionRequest, ExecutionContext]] = field(default_factory=list)

    @property
    def provider_name(self) -> str:
        return self.config.provider_name

    @property
    def provider_version(self) -> str:
        return self.config.provider_version

    @property
    def endpoint(self) -> str:
        return self.config.endpoint

    def recognize(
        self,
        *,
        request: Any,
        execution_context: ExecutionContext,
    ) -> OcrRecognitionResult:
        normalized_request = self._normalize_request(request)
        self.requests.append((normalized_request, execution_context))
        body = self._build_request_body(
            normalized_request=normalized_request,
            execution_context=execution_context,
        )
        response_payload = self._post_json(body)
        return self._parse_response(
            response_payload,
            document_id=normalized_request.document_id,
        )

    def _normalize_request(self, request: Any) -> OCRRecognitionRequest:
        if isinstance(request, OCRRecognitionRequest):
            return request
        if isinstance(request, dict):
            document_id = request.get("document_id")
            file_path = request.get("file_path")
            file_type = request.get("file_type")
        else:
            document_id = getattr(request, "document_id", None)
            file_path = getattr(request, "file_path", None)
            file_type = getattr(request, "file_type", None)
        if not isinstance(document_id, str) or not document_id.strip():
            raise OCRProviderError(
                OCRProviderErrorCode.INVALID_RESPONSE,
                "ocr request document_id is required",
                retryable=False,
            )
        if not isinstance(file_path, Path):
            raise OCRProviderError(
                OCRProviderErrorCode.INVALID_RESPONSE,
                "ocr request file_path is required",
                retryable=False,
            )
        if not isinstance(file_type, DocumentFileType):
            raise OCRProviderError(
                OCRProviderErrorCode.INVALID_RESPONSE,
                "ocr request file_type is required",
                retryable=False,
            )
        return OCRRecognitionRequest(
            document_id=document_id.strip(),
            file_path=file_path,
            file_type=file_type,
        )

    def _build_request_body(
        self,
        *,
        normalized_request: OCRRecognitionRequest,
        execution_context: ExecutionContext,
    ) -> bytes:
        payload = {
            "document_id": normalized_request.document_id,
            "model_name": self.config.model_name,
            "region": self.config.region,
            "file_type": normalized_request.file_type.value,
            "content_base64": base64.b64encode(normalized_request.file_path.read_bytes()).decode(
                "ascii"
            ),
            "execution_context": {
                "project_id": execution_context.project_id,
                "request_id": execution_context.request_id,
                "mode": execution_context.mode.value,
                "data_level": execution_context.data_level.value,
            },
        }
        return json.dumps(payload, ensure_ascii=True).encode("utf-8")

    def _post_json(self, body: bytes) -> dict[str, Any]:
        request = urllib.request.Request(
            self._request_url(),
            data=body,
            method="POST",
            headers=self._request_headers(),
        )
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout_seconds) as response:
                raw = response.read()
                status = getattr(response, "status", 200)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
            return self._raise_http_error(status=status, raw_body=raw)
        except TimeoutError as exc:
            raise ProviderTimeoutError("ocr provider request timed out") from exc
        except urllib.error.URLError as exc:
            raise OCRProviderError(
                OCRProviderErrorCode.NETWORK_FAILURE,
                "ocr provider network request failed",
                retryable=True,
            ) from exc
        if status < 200 or status >= 300:
            return self._raise_http_error(status=status, raw_body=raw)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OCRProviderError(
                OCRProviderErrorCode.INVALID_RESPONSE,
                "ocr provider returned invalid json",
                retryable=False,
            ) from exc
        if not isinstance(payload, dict):
            raise OCRProviderError(
                OCRProviderErrorCode.INVALID_RESPONSE,
                "ocr provider response must be a json object",
                retryable=False,
            )
        return cast(dict[str, Any], payload)

    def _raise_http_error(self, *, status: int, raw_body: bytes) -> dict[str, Any]:
        message = "ocr provider request failed"
        if status in {401, 403}:
            raise OCRProviderError(
                OCRProviderErrorCode.AUTHENTICATION_FAILED,
                message,
                retryable=False,
                status_code=status,
            )
        if status == 429:
            raise OCRProviderError(
                OCRProviderErrorCode.RATE_LIMITED,
                message,
                retryable=True,
                status_code=status,
            )
        if 500 <= status <= 599:
            retryable = status in {500, 502, 503, 504}
            raise OCRProviderError(
                OCRProviderErrorCode.SERVICE_UNAVAILABLE,
                message,
                retryable=retryable,
                status_code=status,
            )
        if raw_body:
            raise OCRProviderError(
                OCRProviderErrorCode.INVALID_RESPONSE,
                "ocr provider returned an invalid response",
                retryable=False,
                status_code=status,
            )
        raise OCRProviderError(
            OCRProviderErrorCode.INVALID_RESPONSE,
            "ocr provider returned an empty response",
            retryable=False,
            status_code=status,
        )

    def _request_url(self) -> str:
        endpoint = self.config.endpoint.rstrip("/")
        request_path = self.config.request_path.strip()
        if not request_path.startswith("/"):
            request_path = f"/{request_path}"
        if endpoint.endswith(request_path):
            return endpoint
        return f"{endpoint}{request_path}"

    def _request_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-OCR-Model": self.config.model_name,
        }
        if self.config.region is not None:
            headers["X-OCR-Region"] = self.config.region
        if self.config.api_key is not None:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        return headers

    def _parse_response(self, payload: dict[str, Any], *, document_id: str) -> OcrRecognitionResult:
        provider_name = _coerce_str(payload.get("provider_name")) or self.config.provider_name
        provider_version = (
            _coerce_str(payload.get("provider_version")) or self.config.provider_version
        )
        request_id = _coerce_str(payload.get("request_id"))
        page_count = _coerce_int(payload.get("page_count"))
        pages_payload = payload.get("pages")
        if not isinstance(pages_payload, list) or not pages_payload:
            raise OCRProviderError(
                OCRProviderErrorCode.EMPTY_RESULT,
                "ocr provider returned no pages",
                retryable=False,
            )
        pages: list[OcrPageText] = []
        blocks: list[ParsedDocumentBlock] = []
        seen_block_ids: set[str] = set()
        for page_payload in pages_payload:
            page = self._parse_page(
                page_payload,
                document_id=document_id,
                provider_name=provider_name,
                provider_version=provider_version,
                page_count=page_count,
                seen_block_ids=seen_block_ids,
                blocks=blocks,
            )
            pages.append(page)
        if not blocks:
            raise OCRProviderError(
                OCRProviderErrorCode.EMPTY_RESULT,
                "ocr provider returned no text blocks",
                retryable=False,
            )
        return OcrRecognitionResult(
            document_id=document_id,
            pages=pages,
            blocks=blocks,
            provider_name=provider_name,
            provider_version=provider_version,
            request_id=request_id,
        )

    def _parse_page(
        self,
        page_payload: Any,
        *,
        document_id: str,
        provider_name: str,
        provider_version: str,
        page_count: int | None,
        seen_block_ids: set[str],
        blocks: list[ParsedDocumentBlock],
    ) -> OcrPageText:
        if not isinstance(page_payload, dict):
            raise OCRProviderError(
                OCRProviderErrorCode.INVALID_RESPONSE,
                "ocr provider page must be a json object",
                retryable=False,
            )
        page_number = _coerce_int(page_payload.get("page_number"))
        if page_number is None or page_number < 1:
            raise OCRProviderError(
                OCRProviderErrorCode.INVALID_PAGE_NUMBER,
                "ocr provider page_number is invalid",
                retryable=False,
            )
        if page_count is not None and page_number > page_count:
            raise OCRProviderError(
                OCRProviderErrorCode.INVALID_PAGE_NUMBER,
                "ocr provider page_number exceeds page_count",
                retryable=False,
            )
        text = _coerce_str(page_payload.get("text")) or ""
        page_blocks = page_payload.get("blocks")
        block_items: list[dict[str, Any]]
        if page_blocks is None:
            block_items = []
        elif isinstance(page_blocks, list):
            block_items = [block for block in page_blocks if isinstance(block, dict)]
        else:
            raise OCRProviderError(
                OCRProviderErrorCode.INVALID_RESPONSE,
                "ocr provider page blocks must be a list",
                retryable=False,
            )
        if not block_items:
            block_items = _derive_blocks_from_text(text)
        page_text_parts: list[str] = []
        for line_index, block_payload in enumerate(block_items):
            block = self._parse_block(
                block_payload,
                document_id=document_id,
                page_number=page_number,
                provider_name=provider_name,
                provider_version=provider_version,
                line_index=line_index,
                seen_block_ids=seen_block_ids,
            )
            blocks.append(block)
            page_text_parts.append(block.text)
        normalized_text = text.strip() or "\n".join(page_text_parts).strip()
        if not normalized_text:
            raise OCRProviderError(
                OCRProviderErrorCode.EMPTY_RESULT,
                "ocr provider page text is empty",
                retryable=False,
            )
        return OcrPageText(page_number=page_number, text=normalized_text)

    def _parse_block(
        self,
        block_payload: dict[str, Any],
        *,
        document_id: str,
        page_number: int,
        provider_name: str,
        provider_version: str,
        line_index: int,
        seen_block_ids: set[str],
    ) -> ParsedDocumentBlock:
        block_id = _coerce_str(block_payload.get("block_id"))
        if not block_id:
            block_id = f"ocr_{document_id}_{page_number}_{line_index}"
        if block_id in seen_block_ids:
            raise OCRProviderError(
                OCRProviderErrorCode.DUPLICATE_BLOCK_ID,
                "ocr provider block ids must be unique",
                retryable=False,
            )
        seen_block_ids.add(block_id)
        text = _coerce_str(block_payload.get("text"))
        if text is None or not text.strip():
            raise OCRProviderError(
                OCRProviderErrorCode.INVALID_RESPONSE,
                "ocr provider block text is required",
                retryable=False,
            )
        confidence_raw = block_payload.get("confidence")
        confidence = _coerce_float(confidence_raw)
        if confidence is not None and not 0.0 <= confidence <= 1.0:
            raise OCRProviderError(
                OCRProviderErrorCode.INVALID_CONFIDENCE,
                "ocr provider confidence must be between 0 and 1",
                retryable=False,
            )
        bounding_box = _parse_bounding_box(block_payload.get("bounding_box"))
        metadata: dict[str, Any] = {
            "source": "ocr",
            "provider": self.config.provider_name,
            "page_number": page_number,
            "line_index": line_index,
        }
        if confidence is not None:
            metadata["confidence"] = confidence
        return ParsedDocumentBlock(
            document_id=document_id,
            page_number=page_number,
            block_id=block_id,
            block_type="ocr_text",
            text=text,
            bounding_box=bounding_box,
            parser_name=provider_name,
            parser_version=provider_version,
            metadata=metadata,
        )


def build_ocr_provider_from_environment(
    *,
    prefix: str = "BID_AGENT_OCR_",
    environment: Mapping[str, str] | None = None,
) -> OCRProvider:
    env = os.environ if environment is None else environment
    kind = env.get(f"{prefix}PROVIDER_KIND", "").strip().lower()
    if kind == "fake":
        return FakeOCRProvider(responses=[])
    if kind in {"http", "vendor"}:
        config = OCRProviderConfig.from_environment(prefix=prefix, environment=env)
        return HttpOCRProviderAdapter(config=config)
    raise RuntimeError("ocr provider kind must be explicitly configured as http or fake")


def _derive_blocks_from_text(text: str) -> list[dict[str, Any]]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines and text.strip():
        lines = [text.strip()]
    return [
        {
            "block_id": f"derived-{index}",
            "text": line,
        }
        for index, line in enumerate(lines)
    ]


def _parse_bounding_box(payload: Any) -> BoundingBox | None:
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise OCRProviderError(
            OCRProviderErrorCode.INVALID_RESPONSE,
            "ocr provider bounding_box must be a json object",
            retryable=False,
        )
    try:
        return BoundingBox(
            x0=float(payload["x0"]),
            y0=float(payload["y0"]),
            x1=float(payload["x1"]),
            y1=float(payload["y1"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise OCRProviderError(
            OCRProviderErrorCode.INVALID_RESPONSE,
            "ocr provider bounding_box is invalid",
            retryable=False,
        ) from exc


def _coerce_str(value: Any) -> str | None:
    if isinstance(value, str):
        normalized = value.strip()
        return normalized or None
    return None


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _is_truthy(value: str | None) -> bool:
    return value is not None and value.strip().lower() in {"1", "true", "yes", "on", "enabled"}
