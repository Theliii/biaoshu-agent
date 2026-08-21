from __future__ import annotations

import base64
import json
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest

from api import DocumentApi
from application import (
    DataRetention,
    DeploymentScope,
    DocumentParsingService,
    DocumentServiceConfig,
    DocumentServiceError,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
)
from domain import (
    DataLevel,
    DeploymentMode,
    ExecutionContext,
    ExportApprovalPolicy,
    NetworkEgressPolicy,
    ProviderKind,
    RetentionPolicy,
    TracingPolicy,
)
from domain.document import (
    DocumentFileType,
    OcrPageText,
    OcrRecognitionResult,
    OcrTaskStatus,
    ParsedDocumentBlock,
    ParseErrorType,
    ParseTaskStatus,
)
from infrastructure import DocumentRepository
from providers import (
    FakeOCRProvider,
    HttpOCRProviderAdapter,
    OCRProviderConfig,
    OCRProviderError,
    OCRProviderErrorCode,
    OCRRecognitionRequest,
    ProviderTimeoutError,
)
from providers.document_parser import LocalDocumentParserProvider


@contextmanager
def _serve_json_response(
    *,
    status: int,
    body: object,
    delay_seconds: float = 0.0,
) -> Iterator[tuple[str, dict[str, Any]]]:
    state: dict[str, Any] = {"headers": None, "body": None}

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if delay_seconds > 0:
                time.sleep(delay_seconds)
            content_length = int(self.headers.get("Content-Length", "0"))
            state["headers"] = self.headers
            state["body"] = self.rfile.read(content_length)
            payload = (
                json.dumps(body).encode("utf-8")
                if isinstance(body, (dict, list))
                else cast(bytes, body)
            )
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A003
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield (f"http://127.0.0.1:{server.server_address[1]}", state)
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def _scanned_pdf() -> bytes:
    return b"".join(
        [
            b"%PDF-1.4\n",
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
            b"3 0 obj << /Type /Page /Parent 2 0 R >> endobj\n",
            b"trailer << /Root 1 0 R >>\n%%EOF\n",
        ]
    )


def _ocr_input_file(tmp_path: Path) -> Path:
    path = tmp_path / "scan.pdf"
    path.write_bytes(_scanned_pdf())
    return path


def _ocr_result(
    *,
    document_id: str,
    task_id: str,
    provider_name: str = "fake-ocr",
    provider_version: str = "test-only",
    page_text: str = "Detected OCR text",
) -> OcrRecognitionResult:
    return OcrRecognitionResult(
        document_id=document_id,
        pages=[OcrPageText(page_number=1, text=page_text)],
        blocks=[
            ParsedDocumentBlock(
                document_id=document_id,
                page_number=1,
                block_id=f"ocr_{document_id}_1_0",
                block_type="ocr_text",
                text=page_text,
                bounding_box=None,
                parser_name=provider_name,
                parser_version=provider_version,
                metadata={
                    "source": "ocr",
                    "ocr_task_id": task_id,
                    "page_number": 1,
                    "line_index": 0,
                },
            )
        ],
        provider_name=provider_name,
        provider_version=provider_version,
    )


def _context(*, allow_ocr: bool = True) -> ExecutionContext:
    allowed = (
        (ProviderKind.DOCUMENT_PARSER, ProviderKind.OCR)
        if allow_ocr
        else (ProviderKind.DOCUMENT_PARSER,)
    )
    return ExecutionContext(
        project_id="project-public",
        request_id="request-ocr",
        mode=DeploymentMode.PUBLIC_DEMO,
        data_level=DataLevel.PUBLIC,
        allowed_providers=allowed,
        network_egress_policy=NetworkEgressPolicy.PUBLIC_AND_INTERNAL,
        tracing_policy=TracingPolicy.PUBLIC_ALLOWED,
        export_approval_policy=ExportApprovalPolicy.OPTIONAL,
        retention_policy=RetentionPolicy(7),
    )


def _api(
    tmp_path: Path,
    *,
    ocr_provider: object,
    service_config_overrides: dict[str, Any] | None = None,
) -> DocumentApi:
    config_kwargs: dict[str, Any] = {
        "storage_root": tmp_path / "documents",
        "temp_root": tmp_path / "tmp",
        "ocr_provider_name": getattr(ocr_provider, "provider_name", "fake-ocr"),
        "ocr_provider_version": getattr(ocr_provider, "provider_version", "test-only"),
        "ocr_retry_backoff_seconds": 0.0,
        "ocr_retry_backoff_max_seconds": 0.0,
    }
    if service_config_overrides is not None:
        config_kwargs.update(service_config_overrides)
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    service = DocumentParsingService(
        repository=repository,
        parser_provider=LocalDocumentParserProvider(),
        ocr_provider=cast(Any, ocr_provider),
        runtime_security_config=RuntimeSecurityConfig(
            mode=DeploymentMode.PUBLIC_DEMO,
            providers=(
                ProviderEndpointConfig(
                    kind=ProviderKind.DOCUMENT_PARSER,
                    name="local-parser",
                    endpoint="local://document-parser",
                    deployment_scope=DeploymentScope.PRIVATE,
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                ),
                ProviderEndpointConfig(
                    kind=ProviderKind.OCR,
                    name="fake-ocr",
                    endpoint="local://fake-ocr",
                    deployment_scope=DeploymentScope.PRIVATE,
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                ),
            ),
            private_allowlist=NetworkAllowlist(),
            environment={},
        ),
        config=DocumentServiceConfig(**config_kwargs),
        policy_engine=None,
    )
    return DocumentApi(service=service)


def _prepare_ocr_task(
    api: DocumentApi, *, context: ExecutionContext, suffix: str
) -> tuple[str, str]:
    document = api.upload_document(
        project_id=context.project_id,
        filename=f"{suffix}.pdf",
        mime_type="application/pdf",
        content=_scanned_pdf(),
        idempotency_key=f"upload-{suffix}",
        execution_context=context,
    )
    parse_task = api.create_parse_task(
        project_id=context.project_id,
        document_id=document.document_id,
        idempotency_key=f"parse-{suffix}",
        execution_context=context,
    )
    failed_parse = api.run_parse_task(
        project_id=context.project_id,
        task_id=parse_task.task_id,
        execution_context=context,
    )
    assert failed_parse.status is ParseTaskStatus.FAILED
    assert failed_parse.error_type is ParseErrorType.OCR_REQUIRED
    ocr_task = api.create_ocr_task(
        project_id=context.project_id,
        document_id=document.document_id,
        idempotency_key=f"ocr-{suffix}",
        execution_context=context,
    )
    assert ocr_task.status is OcrTaskStatus.PENDING
    return document.document_id, ocr_task.task_id


def test_http_ocr_adapter_converts_response_and_records_request(tmp_path: Path) -> None:
    response_body = {
        "request_id": "ocr-request-001",
        "provider_name": "vendor-ocr",
        "provider_version": "2026.08",
        "page_count": 2,
        "pages": [
            {
                "page_number": 1,
                "text": "First page line",
                "blocks": [
                    {
                        "block_id": "page-1-block-1",
                        "text": "First page line",
                        "confidence": 0.98,
                        "bounding_box": {"x0": 1, "y0": 2, "x1": 3, "y1": 4},
                    }
                ],
            },
            {
                "page_number": 2,
                "text": "Second page line",
                "blocks": [
                    {"block_id": "page-2-block-1", "text": "Second page line", "confidence": 0.91}
                ],
            },
        ],
    }
    with _serve_json_response(status=200, body=response_body) as (endpoint, state):
        provider = HttpOCRProviderAdapter(
            config=OCRProviderConfig(
                endpoint=endpoint,
                provider_name="vendor-ocr",
                provider_version="2026.08",
                model_name="ocr-model",
                timeout_seconds=5.0,
                api_key="secret-value",
                region="cn-north-1",
                request_path="/recognize",
                allow_http=True,
            ),
        )
        scan_path = _ocr_input_file(tmp_path)
        result = provider.recognize(
            request=OCRRecognitionRequest(
                document_id="doc-123",
                file_path=scan_path,
                file_type=DocumentFileType.PDF,
            ),
            execution_context=_context(),
        )

    assert result == OcrRecognitionResult(
        document_id="doc-123",
        pages=[
            OcrPageText(page_number=1, text="First page line"),
            OcrPageText(page_number=2, text="Second page line"),
        ],
        blocks=result.blocks,
        provider_name="vendor-ocr",
        provider_version="2026.08",
        request_id="ocr-request-001",
    )
    assert [block.block_id for block in result.blocks] == ["page-1-block-1", "page-2-block-1"]
    assert result.blocks[0].metadata["confidence"] == 0.98
    assert state["headers"] is not None
    headers = cast(dict[str, str], dict(state["headers"].items()))
    assert headers["Authorization"] == "Bearer secret-value"
    payload = json.loads(cast(bytes, state["body"]).decode("utf-8"))
    assert payload["document_id"] == "doc-123"
    assert base64.b64decode(payload["content_base64"])


@pytest.mark.parametrize(
    ("status", "body", "error_code", "retryable"),
    [
        (401, {"message": "denied"}, OCRProviderErrorCode.AUTHENTICATION_FAILED, False),
        (403, {"message": "denied"}, OCRProviderErrorCode.AUTHENTICATION_FAILED, False),
        (429, {"message": "slow down"}, OCRProviderErrorCode.RATE_LIMITED, True),
        (500, {"message": "boom"}, OCRProviderErrorCode.SERVICE_UNAVAILABLE, True),
        (501, {"message": "not implemented"}, OCRProviderErrorCode.SERVICE_UNAVAILABLE, False),
    ],
)
def test_http_ocr_adapter_maps_http_errors(
    tmp_path: Path,
    status: int,
    body: object,
    error_code: OCRProviderErrorCode,
    retryable: bool,
) -> None:
    with _serve_json_response(status=status, body=body) as (endpoint, _state):
        provider = HttpOCRProviderAdapter(
            config=OCRProviderConfig(
                endpoint=endpoint,
                provider_name="vendor-ocr",
                provider_version="2026.08",
                model_name="ocr-model",
                timeout_seconds=5.0,
                allow_http=True,
            ),
        )
        scan_path = _ocr_input_file(tmp_path)
        with pytest.raises(OCRProviderError) as excinfo:
            provider.recognize(
                request=OCRRecognitionRequest(
                    document_id="doc-123",
                    file_path=scan_path,
                    file_type=DocumentFileType.PDF,
                ),
                execution_context=_context(),
            )

    assert excinfo.value.error_code is error_code
    assert excinfo.value.retryable is retryable
    assert "secret-value" not in str(excinfo.value)
    if isinstance(body, dict) and "message" in body:
        assert body["message"] not in str(excinfo.value)


def test_http_ocr_adapter_rejects_invalid_response_shape(tmp_path: Path) -> None:
    with _serve_json_response(
        status=200,
        body={"pages": [{"page_number": 3, "text": "", "blocks": []}]},
    ) as (endpoint, _state):
        provider = HttpOCRProviderAdapter(
            config=OCRProviderConfig(
                endpoint=endpoint,
                provider_name="vendor-ocr",
                provider_version="2026.08",
                model_name="ocr-model",
                timeout_seconds=5.0,
                allow_http=True,
            ),
        )
        scan_path = _ocr_input_file(tmp_path)
        with pytest.raises(OCRProviderError) as excinfo:
            provider.recognize(
                request=OCRRecognitionRequest(
                    document_id="doc-123",
                    file_path=scan_path,
                    file_type=DocumentFileType.PDF,
                ),
                execution_context=_context(),
            )

    assert excinfo.value.error_code is OCRProviderErrorCode.EMPTY_RESULT


def test_http_ocr_adapter_timeout_is_retryable(tmp_path: Path) -> None:
    with _serve_json_response(status=200, body={"pages": []}, delay_seconds=0.2) as (
        endpoint,
        _state,
    ):
        provider = HttpOCRProviderAdapter(
            config=OCRProviderConfig(
                endpoint=endpoint,
                provider_name="vendor-ocr",
                provider_version="2026.08",
                model_name="ocr-model",
                timeout_seconds=0.01,
                allow_http=True,
            ),
        )
        scan_path = _ocr_input_file(tmp_path)
        with pytest.raises(ProviderTimeoutError):
            provider.recognize(
                request=OCRRecognitionRequest(
                    document_id="doc-123",
                    file_path=scan_path,
                    file_type=DocumentFileType.PDF,
                ),
                execution_context=_context(),
            )


def test_provider_failure_marks_task_failed_and_writes_no_partial_blocks(tmp_path: Path) -> None:
    provider = FakeOCRProvider(
        responses=[
            OCRProviderError(OCRProviderErrorCode.SERVICE_UNAVAILABLE, "down", retryable=True),
            OCRProviderError(
                OCRProviderErrorCode.SERVICE_UNAVAILABLE, "down again", retryable=True
            ),
        ]
    )
    api = _api(
        tmp_path,
        ocr_provider=provider,
        service_config_overrides={
            "max_ocr_attempts": 2,
            "ocr_retry_attempts": 1,
        },
    )
    context = _context()
    _document_id, task_id = _prepare_ocr_task(api, context=context, suffix="provider-failure")

    running = api.start_ocr_task(
        project_id=context.project_id,
        task_id=task_id,
        execution_context=context,
    )
    assert running.status is OcrTaskStatus.RUNNING
    failed = api.run_ocr_task(
        project_id=context.project_id,
        task_id=task_id,
        execution_context=context,
    )
    assert failed.status is OcrTaskStatus.FAILED
    assert failed.error_code == OCRProviderErrorCode.SERVICE_UNAVAILABLE
    assert failed.retryable is True
    assert len(provider.requests) == 2
    assert (
        api.service.repository.list_blocks(
            project_id=context.project_id,
            document_id=_document_id,
        )
        == []
    )


def test_retryable_provider_errors_are_retried_until_success(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider_name = "fake-ocr"
    provider_version = "test-only"
    provider = FakeOCRProvider(
        responses=[], provider_name=provider_name, provider_version=provider_version
    )
    api = _api(
        tmp_path,
        ocr_provider=provider,
        service_config_overrides={
            "max_ocr_attempts": 4,
            "ocr_retry_attempts": 3,
        },
    )
    context = _context()
    caplog.set_level(logging.INFO, logger="application.document_service")
    document_id, task_id = _prepare_ocr_task(api, context=context, suffix="retry-success")
    provider.responses.extend(
        [
            ProviderTimeoutError("timed out"),
            OCRProviderError(
                OCRProviderErrorCode.RATE_LIMITED,
                "slow down",
                retryable=True,
            ),
            OCRProviderError(
                OCRProviderErrorCode.SERVICE_UNAVAILABLE,
                "service unavailable",
                retryable=True,
            ),
            cast(
                Any,
                _ocr_result(
                    document_id=document_id,
                    task_id=task_id,
                    provider_name=provider_name,
                    provider_version=provider_version,
                ),
            ),
        ]
    )

    api.start_ocr_task(
        project_id=context.project_id,
        task_id=task_id,
        execution_context=context,
    )
    succeeded = api.run_ocr_task(
        project_id=context.project_id,
        task_id=task_id,
        execution_context=context,
    )

    assert succeeded.status is OcrTaskStatus.SUCCEEDED
    assert len(provider.requests) == 4
    assert api.service.repository.list_blocks(
        project_id=context.project_id,
        document_id=document_id,
    )

    records = [
        cast(Any, record)
        for record in caplog.records
        if getattr(record, "task_id", None) == task_id
    ]
    assert [record.result for record in records] == [
        "retrying",
        "retrying",
        "retrying",
        "succeeded",
    ]
    for record in records:
        assert record.project_id == context.project_id
        assert record.provider == provider_name
        assert record.attempt in {1, 2, 3, 4}
        assert record.duration_ms >= 0
        assert "timed out" not in record.getMessage()
        assert "slow down" not in record.getMessage()
        assert "service unavailable" not in record.getMessage()
        assert "scan.pdf" not in record.getMessage()
        assert "secret-value" not in str(record.__dict__)


def test_retryable_network_failure_is_retried_until_success(
    tmp_path: Path,
) -> None:
    provider_name = "fake-ocr"
    provider = FakeOCRProvider(responses=[], provider_name=provider_name)
    api = _api(
        tmp_path,
        ocr_provider=provider,
        service_config_overrides={
            "max_ocr_attempts": 2,
            "ocr_retry_attempts": 1,
        },
    )
    context = _context()
    document_id, task_id = _prepare_ocr_task(api, context=context, suffix="network-retry")
    provider.responses.extend(
        [
            OCRProviderError(
                OCRProviderErrorCode.NETWORK_FAILURE,
                "network down",
                retryable=True,
            ),
            cast(
                Any,
                _ocr_result(
                    document_id=document_id,
                    task_id=task_id,
                    provider_name=provider_name,
                ),
            ),
        ]
    )

    api.start_ocr_task(
        project_id=context.project_id,
        task_id=task_id,
        execution_context=context,
    )
    succeeded = api.run_ocr_task(
        project_id=context.project_id,
        task_id=task_id,
        execution_context=context,
    )

    assert succeeded.status is OcrTaskStatus.SUCCEEDED
    assert len(provider.requests) == 2
    assert api.service.repository.list_blocks(
        project_id=context.project_id,
        document_id=document_id,
    )


@pytest.mark.parametrize(
    ("error", "expected_error_code"),
    [
        (
            OCRProviderError(
                OCRProviderErrorCode.AUTHENTICATION_FAILED,
                "denied",
                retryable=False,
            ),
            OCRProviderErrorCode.AUTHENTICATION_FAILED,
        ),
        (
            OCRProviderError(
                OCRProviderErrorCode.INVALID_RESPONSE,
                "bad response",
                retryable=False,
            ),
            OCRProviderErrorCode.INVALID_RESPONSE,
        ),
    ],
)
def test_non_retryable_provider_errors_do_not_retry(
    tmp_path: Path,
    error: Exception,
    expected_error_code: OCRProviderErrorCode,
) -> None:
    provider = FakeOCRProvider(responses=[error])
    api = _api(tmp_path, ocr_provider=provider)
    context = _context()
    document_id, task_id = _prepare_ocr_task(api, context=context, suffix="non-retry")

    api.start_ocr_task(
        project_id=context.project_id,
        task_id=task_id,
        execution_context=context,
    )
    failed = api.run_ocr_task(
        project_id=context.project_id,
        task_id=task_id,
        execution_context=context,
    )

    assert failed.status is OcrTaskStatus.FAILED
    assert failed.error_code == expected_error_code
    assert len(provider.requests) == 1
    assert (
        api.service.repository.list_blocks(
            project_id=context.project_id,
            document_id=document_id,
        )
        == []
    )


def test_config_validation_rejects_invalid_retry_and_timeout_ranges() -> None:
    with pytest.raises(ValueError):
        OCRProviderConfig(
            endpoint="ftp://ocr.example.internal",
            provider_name="vendor-ocr",
            provider_version="2026.08",
            model_name="ocr-model",
            timeout_seconds=5.0,
        )
    with pytest.raises(ValueError):
        OCRProviderConfig(
            endpoint="http://ocr.example.internal",
            provider_name="vendor-ocr",
            provider_version="2026.08",
            model_name="ocr-model",
            timeout_seconds=5.0,
        )
    with pytest.raises(ValueError):
        OCRProviderConfig(
            endpoint="http://ocr.example.internal",
            provider_name="vendor-ocr",
            provider_version="2026.08",
            model_name="ocr-model",
            timeout_seconds=61.0,
            allow_http=True,
        )
    with pytest.raises(ValueError):
        DocumentServiceConfig(
            storage_root=Path("/tmp/storage"),
            temp_root=Path("/tmp/tmp"),
            ocr_retry_attempts=-1,
        )
    with pytest.raises(ValueError):
        DocumentServiceConfig(
            storage_root=Path("/tmp/storage"),
            temp_root=Path("/tmp/tmp"),
            ocr_retry_backoff_seconds=1.0,
            ocr_retry_backoff_max_seconds=0.5,
        )


def test_invalid_provider_result_marks_task_failed(tmp_path: Path) -> None:
    provider = FakeOCRProvider(responses=[cast(Any, {"pages": []})])
    api = _api(tmp_path, ocr_provider=provider)
    context = _context()
    _document_id, task_id = _prepare_ocr_task(api, context=context, suffix="invalid-result")

    api.start_ocr_task(
        project_id=context.project_id,
        task_id=task_id,
        execution_context=context,
    )
    failed = api.run_ocr_task(
        project_id=context.project_id,
        task_id=task_id,
        execution_context=context,
    )

    assert failed.status is OcrTaskStatus.FAILED
    assert failed.error_code == ParseErrorType.VALIDATION_ERROR.value
    assert (
        api.service.repository.list_blocks(
            project_id=context.project_id,
            document_id=_document_id,
        )
        == []
    )


def test_policy_rejection_does_not_call_external_provider(tmp_path: Path) -> None:
    provider = FakeOCRProvider(responses=[])
    api = _api(tmp_path, ocr_provider=provider)
    context = _context()
    document = api.upload_document(
        project_id=context.project_id,
        filename="scan.pdf",
        mime_type="application/pdf",
        content=_scanned_pdf(),
        idempotency_key="upload-policy",
        execution_context=context,
    )
    parse_task = api.create_parse_task(
        project_id=context.project_id,
        document_id=document.document_id,
        idempotency_key="parse-policy",
        execution_context=context,
    )
    api.run_parse_task(
        project_id=context.project_id,
        task_id=parse_task.task_id,
        execution_context=context,
    )
    ocr_task = api.create_ocr_task(
        project_id=context.project_id,
        document_id=document.document_id,
        idempotency_key="ocr-policy",
        execution_context=context,
    )

    restricted_context = _context(allow_ocr=False)
    with pytest.raises(DocumentServiceError):
        api.run_ocr_task(
            project_id=context.project_id,
            task_id=ocr_task.task_id,
            execution_context=restricted_context,
        )
    assert provider.requests == []
