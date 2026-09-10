from __future__ import annotations

import json
import sqlite3
import threading
import zlib
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import Any, TypedDict, cast
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from agents import TableReference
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
    SecurityErrorCode,
    validate_startup_security,
)
from domain import (
    DataLevel,
    DeploymentMode,
    ExecutionContext,
    ExportApprovalPolicy,
    NetworkEgressPolicy,
    ProviderKind,
    RetentionPolicy,
    RetrievalCandidate,
    RetrievalMethod,
    RetrievalQuery,
    RetrievalResult,
    TracingPolicy,
)
from domain.document import (
    DocumentFileType,
    DocumentRecord,
    DocumentStatus,
    OcrPageText,
    OcrTaskStatus,
    ParsedDocumentBlock,
    ParseDocumentRequest,
    ParseDocumentResult,
    ParsedTable,
    ParsedTableCell,
    ParseErrorType,
    ParseTaskStatus,
    RequirementRunRecord,
    RequirementRunStatus,
)
from infrastructure import SCHEMA_VERSION, DocumentRepository, migrate_database
from providers import FakeOCRProvider, FakeOCRResponse, ProviderError, ProviderRegistry
from providers.document_parser import DocumentParserError, LocalDocumentParserProvider
from providers.fake_parser import FakeParserProvider


def _context(mode: DeploymentMode = DeploymentMode.PUBLIC_DEMO) -> ExecutionContext:
    return ExecutionContext(
        project_id="project-public",
        request_id="request-001",
        mode=mode,
        data_level=DataLevel.PUBLIC if mode is DeploymentMode.PUBLIC_DEMO else DataLevel.INTERNAL,
        allowed_providers=(ProviderKind.DOCUMENT_PARSER, ProviderKind.OCR),
        network_egress_policy=(
            NetworkEgressPolicy.PUBLIC_AND_INTERNAL
            if mode is DeploymentMode.PUBLIC_DEMO
            else NetworkEgressPolicy.INTERNAL_ONLY
        ),
        tracing_policy=(
            TracingPolicy.PUBLIC_ALLOWED
            if mode is DeploymentMode.PUBLIC_DEMO
            else TracingPolicy.INTERNAL_ONLY
        ),
        export_approval_policy=(
            ExportApprovalPolicy.OPTIONAL
            if mode is DeploymentMode.PUBLIC_DEMO
            else ExportApprovalPolicy.REQUIRED
        ),
        retention_policy=RetentionPolicy(7),
    )


def _runtime_config(mode: DeploymentMode = DeploymentMode.PUBLIC_DEMO) -> RuntimeSecurityConfig:
    parser_provider = ProviderEndpointConfig(
        kind=ProviderKind.DOCUMENT_PARSER,
        name="local-parser",
        endpoint="local://document-parser",
        deployment_scope=DeploymentScope.PRIVATE,
        data_retention=DataRetention.NONE,
        telemetry_enabled=False,
    )
    ocr_provider = ProviderEndpointConfig(
        kind=ProviderKind.OCR,
        name="fake-ocr",
        endpoint="local://fake-ocr",
        deployment_scope=DeploymentScope.PRIVATE,
        data_retention=DataRetention.NONE,
        telemetry_enabled=False,
    )
    return RuntimeSecurityConfig(
        mode=mode,
        providers=(parser_provider, ocr_provider),
        private_allowlist=NetworkAllowlist(),
        environment={},
    )


def _api(tmp_path: Path, parser: LocalDocumentParserProvider | FakeParserProvider) -> DocumentApi:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    service = DocumentParsingService(
        repository=repository,
        parser_provider=parser,
        runtime_security_config=_runtime_config(),
        config=DocumentServiceConfig(
            storage_root=tmp_path / "storage",
            temp_root=tmp_path / "tmp",
            max_file_size_bytes=1024 * 1024,
        ),
    )
    return DocumentApi(service=service)


class RecordingHybridRetrievalService:
    def __init__(self, result: RetrievalResult) -> None:
        self.result = result
        self.requests: list[tuple[RetrievalQuery, ExecutionContext]] = []

    def search(
        self,
        *,
        query: RetrievalQuery,
        execution_context: ExecutionContext,
    ) -> RetrievalResult:
        self.requests.append((query, execution_context))
        return self.result


class RequirementExtractionRequest(TypedDict):
    project_id: str
    document_id: str
    execution_context: ExecutionContext
    source_blocks: tuple[ParsedDocumentBlock, ...]
    model_name: str
    prompt_version: str
    section_ids: tuple[str, ...] | None
    source_table_references: tuple[TableReference, ...]
    idempotency_key: str | None
    timeout_seconds: float
    max_retries: int
    max_output_tokens: int


class RecordingRequirementService:
    model_name = "model-a"
    prompt_version = "v1"

    def __init__(self) -> None:
        self.requests: list[RequirementExtractionRequest] = []

    def extract_requirements(
        self,
        *,
        project_id: str,
        document_id: str,
        execution_context: ExecutionContext,
        source_blocks: Sequence[ParsedDocumentBlock],
        model_name: str | None = None,
        prompt_version: str | None = None,
        section_ids: Sequence[str] | None = None,
        source_table_references: Sequence[TableReference] | None = None,
        idempotency_key: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        max_output_tokens: int = 4096,
    ) -> dict[str, object]:
        request: RequirementExtractionRequest = {
            "project_id": project_id,
            "document_id": document_id,
            "execution_context": execution_context,
            "source_blocks": tuple(source_blocks),
            "model_name": model_name or self.model_name,
            "prompt_version": prompt_version or self.prompt_version,
            "section_ids": tuple(section_ids) if section_ids is not None else None,
            "source_table_references": tuple(source_table_references or ()),
            "idempotency_key": idempotency_key,
            "timeout_seconds": timeout_seconds,
            "max_retries": max_retries,
            "max_output_tokens": max_output_tokens,
        }
        self.requests.append(request)
        return {
            "requirements": [],
            "validation_issues": [],
            "status": "completed",
            "error_code": None,
            "run_metadata": {
                "model_name": model_name,
                "prompt_version": prompt_version,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "latency_ms": 0,
            },
        }


def _seed_requirement_run(
    repository: DocumentRepository,
    *,
    project_id: str,
    document_id: str,
    run_id: str,
    idempotency_key: str,
    status: RequirementRunStatus,
    result_json: dict[str, object] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> RequirementRunRecord:
    return repository.insert_requirement_run_if_absent(
        RequirementRunRecord(
            run_id=run_id,
            project_id=project_id,
            document_id=document_id,
            operation_name="extract_requirements",
            idempotency_key=idempotency_key,
            request_fingerprint=f"fingerprint-{run_id}",
            status=status,
            result_json=result_json,
            error_code=error_code,
            error_message=error_message,
        )
    )


def _set_requirement_run_timestamps(
    repository: DocumentRepository,
    *,
    run_id: str,
    created_at: str,
    updated_at: str,
) -> None:
    with sqlite3.connect(repository.db_path) as connection:
        connection.execute(
            """
            UPDATE requirement_runs
            SET created_at = ?, updated_at = ?
            WHERE run_id = ?
            """,
            (created_at, updated_at, run_id),
        )


def _simple_pdf(text: str) -> bytes:
    return _multi_page_pdf([text])


def _multi_page_pdf(page_texts: list[str]) -> bytes:
    kids = " ".join(f"{3 + index * 2} 0 R" for index in range(len(page_texts))).encode()
    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids ["
        + kids
        + b"] /Count "
        + str(len(page_texts)).encode()
        + b" >> endobj\n",
    ]
    for index, text in enumerate(page_texts):
        page_object_id = 3 + index * 2
        content_object_id = page_object_id + 1
        stream = _pdf_text_stream(text)
        compressed = zlib.compress(stream)
        objects.extend(
            [
                f"{page_object_id} 0 obj << /Type /Page /Parent 2 0 R "
                f"/Contents {content_object_id} 0 R >> endobj\n".encode(),
                f"{content_object_id} 0 obj << /Length {len(compressed)} "
                "/Filter /FlateDecode >> stream\n".encode(),
                compressed,
                b"\nendstream endobj\n",
            ]
        )
    return b"".join([b"%PDF-1.4\n", *objects, b"trailer << /Root 1 0 R >>\n%%EOF\n"])


def _mixed_text_and_scan_pdf() -> bytes:
    return (
        _multi_page_pdf(["Text layer page"]) + b"4 0 obj << /Type /Page /Parent 2 0 R >> endobj\n"
    )


def _pdf_text_stream(text: str) -> bytes:
    parts = ["BT /F1 12 Tf 72 720 Td"]
    for index, line in enumerate(text.splitlines()):
        if index:
            parts.append("0 -16 Td")
        escaped = line.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
        parts.append(f"({escaped}) Tj")
    parts.append("ET")
    return " ".join(parts).encode()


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


def _image_only_pdf() -> bytes:
    return b"".join(
        [
            b"%PDF-1.4\n",
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
            b"3 0 obj << /Type /Page /Parent 2 0 R /Resources << "
            b"/XObject << /Im1 4 0 R >> >> >> endobj\n",
            b"4 0 obj << /Type /XObject /Subtype /Image /Width 1 "
            b"/Height 1 /Length 1 >> stream\nx\nendstream endobj\n",
            b"trailer << /Root 1 0 R >>\n%%EOF\n",
        ]
    )


def _simple_docx(paragraph: str, rows: list[list[str]]) -> bytes:
    row_xml = "".join(
        "<w:tr>"
        + "".join(f"<w:tc><w:p><w:r><w:t>{escape(cell)}</w:t></w:r></w:p></w:tc>" for cell in row)
        + "</w:tr>"
        for row in rows
    )
    document_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>{escape(paragraph)}</w:t></w:r></w:p>
    <w:tbl>{row_xml}</w:tbl>
  </w:body>
</w:document>
""".encode()
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types></Types>")
        archive.writestr("word/document.xml", document_xml)
    return buffer.getvalue()


def _empty_docx() -> bytes:
    document_xml = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
  </w:body>
</w:document>
"""
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types></Types>")
        archive.writestr("word/document.xml", document_xml)
    return buffer.getvalue()


def _docx_with_member(filename: str, content: bytes) -> bytes:
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types></Types>")
        archive.writestr("word/document.xml", b'<w:document xmlns:w="x"><w:body /></w:document>')
        archive.writestr(filename, content)
    return buffer.getvalue()


def _docx_with_member_count(count: int) -> bytes:
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types></Types>")
        archive.writestr("word/document.xml", b'<w:document xmlns:w="x"><w:body /></w:document>')
        for index in range(count):
            archive.writestr(f"word/media/{index}.txt", b"x")
    return buffer.getvalue()


def _parse_with_provider(tmp_path: Path, content: bytes, file_type: DocumentFileType) -> Any:
    file_path = tmp_path / f"sample.{file_type.value}"
    file_path.write_bytes(content)
    return LocalDocumentParserProvider().parse(
        request=ParseDocumentRequest(
            document_id="doc-parser-sample",
            file_path=file_path,
            file_type=file_type,
        ),
        execution_context=_context(),
    )


def test_parseable_pdf_upload_task_parse_query_and_delete(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()

    document = api.upload_document(
        project_id="project-public",
        filename="synthetic.pdf",
        mime_type="application/pdf",
        content=_simple_pdf("Synthetic tender scoring clause 10 points"),
        idempotency_key="upload-1",
        execution_context=context,
    )
    task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-1",
        execution_context=context,
    )
    completed = api.run_parse_task(
        project_id="project-public",
        task_id=task.task_id,
        execution_context=context,
    )
    view = api.get_parsed_document(project_id="project-public", document_id=document.document_id)

    assert completed.status is ParseTaskStatus.SUCCEEDED
    assert view.document.page_count == 1
    assert len(view.blocks) == 1
    assert view.blocks[0].text == "Synthetic tender scoring clause 10 points"
    assert view.blocks[0].parser_name == "local-stdlib-document-parser"
    assert view.blocks[0].bounding_box is None
    assert (
        api.delete_document(project_id="project-public", document_id=document.document_id) is True
    )
    assert not Path(document.storage_path).exists()
    assert (
        api.service.repository.list_blocks(
            project_id="project-public",
            document_id=document.document_id,
        )
        == []
    )


def test_parser_compatibility_matrix_for_pdf_and_docx_samples(tmp_path: Path) -> None:
    text_pdf = _parse_with_provider(
        tmp_path,
        _simple_pdf("Normal PDF text layer"),
        DocumentFileType.PDF,
    )
    assert text_pdf.page_count == 1
    assert len(text_pdf.blocks) == 1
    assert text_pdf.blocks[0].text == "Normal PDF text layer"
    assert text_pdf.tables == []

    multi_page_pdf = _parse_with_provider(
        tmp_path,
        _multi_page_pdf(["First page text", "Second page text"]),
        DocumentFileType.PDF,
    )
    assert multi_page_pdf.page_count == 2
    assert [block.text for block in multi_page_pdf.blocks] == [
        "First page text",
        "Second page text",
    ]
    assert [block.page_number for block in multi_page_pdf.blocks] == [1, 2]

    docx = _parse_with_provider(
        tmp_path,
        _simple_docx("Heading and paragraph", [["Item", "Score"], ["Security", "5"]]),
        DocumentFileType.DOCX,
    )
    assert docx.page_count == 1
    assert [block.block_type for block in docx.blocks] == ["text", "table"]
    assert docx.blocks[0].text == "Heading and paragraph"
    assert docx.tables[0].rows == [["Item", "Score"], ["Security", "5"]]


@pytest.mark.parametrize(
    ("content", "expected_error", "retryable"),
    [
        (_scanned_pdf(), ParseErrorType.OCR_REQUIRED, True),
        (_image_only_pdf(), ParseErrorType.OCR_REQUIRED, True),
        (_mixed_text_and_scan_pdf(), ParseErrorType.OCR_REQUIRED, True),
        (_simple_pdf("DO-NOT-LEAK-PDF-BODY")[:-8], ParseErrorType.PARSER_ERROR, False),
    ],
)
def test_parser_compatibility_matrix_for_pdf_failures(
    tmp_path: Path,
    content: bytes,
    expected_error: ParseErrorType,
    retryable: bool,
) -> None:
    file_path = tmp_path / "failure.pdf"
    file_path.write_bytes(content)

    with pytest.raises(DocumentParserError) as exc_info:
        LocalDocumentParserProvider().parse(
            request=ParseDocumentRequest(
                document_id="doc-pdf-failure",
                file_path=file_path,
                file_type=DocumentFileType.PDF,
            ),
            execution_context=_context(),
        )

    assert exc_info.value.error_type is expected_error
    assert exc_info.value.retryable is retryable
    assert str(tmp_path) not in str(exc_info.value)
    assert "DO-NOT-LEAK-PDF-BODY" not in str(exc_info.value)


@pytest.mark.parametrize(
    ("content", "expected_error"),
    [
        (_empty_docx(), ParseErrorType.NO_TEXT_EXTRACTED),
        (b"PKtruncated", ParseErrorType.PARSER_ERROR),
        (_docx_with_member("../evil.txt", b"x"), ParseErrorType.PARSER_ERROR),
        (_docx_with_member_count(260), ParseErrorType.PARSER_ERROR),
        (
            _docx_with_member("word/media/bomb.txt", b"x" * (2 * 1024 * 1024)),
            ParseErrorType.PARSER_ERROR,
        ),
    ],
)
def test_parser_compatibility_matrix_for_docx_failures(
    tmp_path: Path,
    content: bytes,
    expected_error: ParseErrorType,
) -> None:
    file_path = tmp_path / "failure.docx"
    file_path.write_bytes(content)

    with pytest.raises(DocumentParserError) as exc_info:
        LocalDocumentParserProvider().parse(
            request=ParseDocumentRequest(
                document_id="doc-docx-failure",
                file_path=file_path,
                file_type=DocumentFileType.DOCX,
            ),
            execution_context=_context(),
        )

    assert exc_info.value.error_type is expected_error
    assert exc_info.value.retryable is False
    assert str(tmp_path) not in str(exc_info.value)


def test_extract_requirements_uses_parsed_document_blocks_and_tables(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    requirement_service = RecordingRequirementService()
    api = DocumentApi(service=api.service, requirement_service=requirement_service)
    context = _context()

    document = api.upload_document(
        project_id="project-public",
        filename="synthetic.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        content=_simple_docx(
            "Synthetic tender requirement clause",
            [["Item", "Score"], ["Security", "5"]],
        ),
        idempotency_key="upload-requirement",
        execution_context=context,
    )
    task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-requirement",
        execution_context=context,
    )
    api.run_parse_task(
        project_id="project-public",
        task_id=task.task_id,
        execution_context=context,
    )

    delta = api.extract_requirements(
        project_id="project-public",
        document_id=document.document_id,
        execution_context=context,
        model_name="model-a",
        prompt_version="v1",
    )

    assert delta["status"] == "completed"
    assert requirement_service.requests[0]["project_id"] == "project-public"
    assert requirement_service.requests[0]["document_id"] == document.document_id
    assert len(requirement_service.requests[0]["source_blocks"]) == 2
    assert (
        requirement_service.requests[0]["source_blocks"][0].text
        == "Synthetic tender requirement clause"
    )
    assert requirement_service.requests[0]["source_blocks"][1].block_type == "table"
    assert len(requirement_service.requests[0]["source_table_references"]) == 1
    assert (
        requirement_service.requests[0]["source_table_references"][0].document_id
        == document.document_id
    )
    assert requirement_service.requests[0]["source_table_references"][0].page_number == 1
    assert requirement_service.requests[0]["source_table_references"][0].block_id == "p1-t1"
    assert (
        requirement_service.requests[0]["source_table_references"][0].quote
        == "Item | Score\nSecurity | 5"
    )
    assert requirement_service.requests[0]["section_ids"] is None


def test_extract_requirements_rejects_project_context_mismatch(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()
    mismatched_context = replace(context, project_id="project-other")

    with pytest.raises(ValueError, match="execution_context.project_id must match project_id"):
        api.extract_requirements(
            project_id="project-public",
            document_id="document-001",
            execution_context=mismatched_context,
            model_name="model-a",
            prompt_version="v1",
        )


def test_get_requirement_run_returns_success_payload(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    repository = api.service.repository
    document = DocumentRecord(
        document_id="doc-001",
        project_id="project-public",
        filename="synthetic.pdf",
        mime_type="application/pdf",
        file_type=DocumentFileType.PDF,
        storage_path=str(tmp_path / "synthetic.pdf"),
        checksum="checksum-doc-001",
        size_bytes=1,
        status=DocumentStatus.UPLOADED,
    )
    repository.insert_document_if_absent(document)
    result_json: dict[str, object] = {
        "requirements": [],
        "validation_issues": [],
        "status": RequirementRunStatus.COMPLETED.value,
        "error_code": None,
        "error_message": None,
        "run_metadata": {"model_name": "model-a", "prompt_version": "v1"},
    }
    _seed_requirement_run(
        repository,
        project_id="project-public",
        document_id=document.document_id,
        run_id="reqrun-a",
        idempotency_key="req-a",
        status=RequirementRunStatus.COMPLETED,
        result_json=result_json,
    )

    view = api.get_requirement_run(project_id="project-public", run_id="reqrun-a")

    assert view.run_id == "reqrun-a"
    assert view.document_id == document.document_id
    assert view.status is RequirementRunStatus.COMPLETED
    assert view.error_code is None
    assert view.error_message is None
    assert view.result_json == result_json
    assert set(view.model_dump(mode="json")) == {
        "run_id",
        "project_id",
        "document_id",
        "status",
        "error_code",
        "error_message",
        "created_at",
        "updated_at",
        "result_json",
    }


def test_get_requirement_run_returns_failed_payload(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    repository = api.service.repository
    document = DocumentRecord(
        document_id="doc-001",
        project_id="project-public",
        filename="synthetic.pdf",
        mime_type="application/pdf",
        file_type=DocumentFileType.PDF,
        storage_path=str(tmp_path / "synthetic.pdf"),
        checksum="checksum-doc-001",
        size_bytes=1,
        status=DocumentStatus.UPLOADED,
    )
    repository.insert_document_if_absent(document)
    failed_payload: dict[str, object] = {
        "requirements": [],
        "validation_issues": [],
        "status": RequirementRunStatus.FAILED.value,
        "error_code": "provider_timeout",
        "error_message": "Requirement extraction timed out.",
        "run_metadata": {"model_name": "model-a", "prompt_version": "v1"},
    }
    _seed_requirement_run(
        repository,
        project_id="project-public",
        document_id=document.document_id,
        run_id="reqrun-failed",
        idempotency_key="req-failed",
        status=RequirementRunStatus.FAILED,
        result_json=failed_payload,
        error_code="provider_timeout",
        error_message="Requirement extraction timed out.",
    )

    view = api.get_requirement_run(project_id="project-public", run_id="reqrun-failed")
    dumped = view.model_dump(mode="json")

    assert view.status is RequirementRunStatus.FAILED
    assert view.error_code == "provider_timeout"
    assert view.error_message == "Requirement extraction timed out."
    assert view.result_json == failed_payload
    assert dumped["result_json"] == failed_payload
    forbidden_fields = {"prompt", "raw_response", "traceback", "runtime"}
    assert forbidden_fields.isdisjoint(dumped)
    assert forbidden_fields.isdisjoint(cast(dict[str, object], dumped["result_json"]))


@pytest.mark.parametrize("status", [RequirementRunStatus.PENDING, RequirementRunStatus.RUNNING])
def test_get_requirement_run_returns_in_progress_state(
    tmp_path: Path,
    status: RequirementRunStatus,
) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    repository = api.service.repository
    document = DocumentRecord(
        document_id="doc-001",
        project_id="project-public",
        filename="synthetic.pdf",
        mime_type="application/pdf",
        file_type=DocumentFileType.PDF,
        storage_path=str(tmp_path / "synthetic.pdf"),
        checksum="checksum-doc-001",
        size_bytes=1,
        status=DocumentStatus.UPLOADED,
    )
    repository.insert_document_if_absent(document)
    _seed_requirement_run(
        repository,
        project_id="project-public",
        document_id=document.document_id,
        run_id=f"reqrun-{status.value}",
        idempotency_key=f"req-{status.value}",
        status=status,
        result_json=None,
    )

    view = api.get_requirement_run(
        project_id="project-public",
        run_id=f"reqrun-{status.value}",
    )

    assert view.status is status
    assert view.result_json is None
    assert view.error_code is None
    assert view.error_message is None


def test_get_requirement_run_rejects_missing_run_id(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    repository = api.service.repository
    repository.insert_document_if_absent(
        DocumentRecord(
            document_id="doc-001",
            project_id="project-public",
            filename="synthetic.pdf",
            mime_type="application/pdf",
            file_type=DocumentFileType.PDF,
            storage_path=str(tmp_path / "synthetic.pdf"),
            checksum="checksum-doc-001",
            size_bytes=1,
            status=DocumentStatus.UPLOADED,
        )
    )

    with pytest.raises(DocumentServiceError, match="requirement run was not found"):
        api.get_requirement_run(project_id="project-public", run_id="missing-run")


def test_get_latest_requirement_run_returns_latest_record(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    repository = api.service.repository
    document = DocumentRecord(
        document_id="doc-001",
        project_id="project-public",
        filename="synthetic.pdf",
        mime_type="application/pdf",
        file_type=DocumentFileType.PDF,
        storage_path=str(tmp_path / "synthetic.pdf"),
        checksum="checksum-doc-001",
        size_bytes=1,
        status=DocumentStatus.UPLOADED,
    )
    repository.insert_document_if_absent(document)
    older_result_json: dict[str, object] = {
        "requirements": [],
        "validation_issues": [],
        "status": RequirementRunStatus.COMPLETED.value,
        "error_code": None,
        "error_message": None,
        "run_metadata": {"model_name": "older", "prompt_version": "v1"},
    }
    newer_result_json: dict[str, object] = {
        "requirements": [],
        "validation_issues": [],
        "status": RequirementRunStatus.COMPLETED.value,
        "error_code": None,
        "error_message": None,
        "run_metadata": {"model_name": "newer", "prompt_version": "v1"},
    }
    _seed_requirement_run(
        repository,
        project_id="project-public",
        document_id=document.document_id,
        run_id="reqrun-z",
        idempotency_key="req-a",
        status=RequirementRunStatus.COMPLETED,
        result_json=older_result_json,
    )
    _seed_requirement_run(
        repository,
        project_id="project-public",
        document_id=document.document_id,
        run_id="reqrun-a",
        idempotency_key="req-b",
        status=RequirementRunStatus.COMPLETED,
        result_json=newer_result_json,
    )
    _set_requirement_run_timestamps(
        repository,
        run_id="reqrun-z",
        created_at="2026-01-01 00:00:00",
        updated_at="2026-01-01 00:00:00",
    )
    _set_requirement_run_timestamps(
        repository,
        run_id="reqrun-a",
        created_at="2026-01-01 00:00:00",
        updated_at="2026-01-01 00:00:00",
    )

    view = api.get_latest_requirement_run(
        project_id="project-public",
        document_id=document.document_id,
    )

    assert view.run_id == "reqrun-a"
    assert view.result_json is not None
    assert cast(dict[str, Any], view.result_json)["run_metadata"]["model_name"] == "newer"


def test_requirement_run_migration_backfills_created_sequence(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE documents (
                document_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                file_type TEXT NOT NULL,
                storage_path TEXT NOT NULL,
                checksum TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                status TEXT NOT NULL,
                page_count INTEGER NOT NULL DEFAULT 0,
                parser_name TEXT,
                parser_version TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE requirement_runs (
                run_id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
                project_id TEXT NOT NULL,
                operation_name TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL,
                status TEXT NOT NULL,
                result_json TEXT,
                error_code TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(project_id, operation_name, idempotency_key)
            );
            """
        )
        connection.execute(
            """
            INSERT INTO documents(
                document_id,
                project_id,
                filename,
                mime_type,
                file_type,
                storage_path,
                checksum,
                size_bytes,
                status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "doc-001",
                "project-public",
                "synthetic.pdf",
                "application/pdf",
                DocumentFileType.PDF.value,
                str(tmp_path / "synthetic.pdf"),
                "checksum-doc-001",
                1,
                DocumentStatus.UPLOADED.value,
            ),
        )
        connection.execute(
            """
            INSERT INTO requirement_runs(
                run_id,
                document_id,
                project_id,
                operation_name,
                idempotency_key,
                request_fingerprint,
                status,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "reqrun-z",
                "doc-001",
                "project-public",
                "extract_requirements",
                "req-a",
                "fingerprint-a",
                RequirementRunStatus.COMPLETED.value,
                "2026-01-01 00:00:00",
            ),
        )
        connection.execute(
            """
            INSERT INTO requirement_runs(
                run_id,
                document_id,
                project_id,
                operation_name,
                idempotency_key,
                request_fingerprint,
                status,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "reqrun-a",
                "doc-001",
                "project-public",
                "extract_requirements",
                "req-b",
                "fingerprint-b",
                RequirementRunStatus.COMPLETED.value,
                "2026-01-01 00:00:00",
            ),
        )

    repository = DocumentRepository(db_path)

    with sqlite3.connect(db_path) as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(requirement_runs)").fetchall()
        }
        sequences = connection.execute(
            """
            SELECT run_id, created_sequence
            FROM requirement_runs
            ORDER BY created_sequence
            """
        ).fetchall()
    latest = repository.get_latest_requirement_run(
        project_id="project-public",
        document_id="doc-001",
    )

    assert "created_sequence" in columns
    assert sequences == [("reqrun-z", 1), ("reqrun-a", 2)]
    assert latest is not None
    assert latest.run_id == "reqrun-a"


def test_get_latest_requirement_run_rejects_missing_or_deleted_document(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    repository = api.service.repository
    document = DocumentRecord(
        document_id="doc-001",
        project_id="project-public",
        filename="synthetic.pdf",
        mime_type="application/pdf",
        file_type=DocumentFileType.PDF,
        storage_path=str(tmp_path / "synthetic.pdf"),
        checksum="checksum-doc-001",
        size_bytes=1,
        status=DocumentStatus.UPLOADED,
    )
    repository.insert_document_if_absent(document)
    api.delete_document(project_id="project-public", document_id=document.document_id)

    with pytest.raises(DocumentServiceError, match="document was not found"):
        api.get_latest_requirement_run(
            project_id="project-public",
            document_id=document.document_id,
        )


def test_requirement_run_queries_do_not_call_provider(tmp_path: Path) -> None:
    class RecordingParserProvider:
        def __init__(self) -> None:
            self.calls = 0

        def parse(self, *args: object, **kwargs: object) -> object:
            self.calls += 1
            raise AssertionError("parse should not be called")

    parser_provider = RecordingParserProvider()
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    service = DocumentParsingService(
        repository=repository,
        parser_provider=parser_provider,  # type: ignore[arg-type]
        runtime_security_config=_runtime_config(),
        config=DocumentServiceConfig(
            storage_root=tmp_path / "storage",
            temp_root=tmp_path / "tmp",
            max_file_size_bytes=1024 * 1024,
        ),
    )
    api = DocumentApi(service=service)
    repository.insert_document_if_absent(
        DocumentRecord(
            document_id="doc-001",
            project_id="project-public",
            filename="synthetic.pdf",
            mime_type="application/pdf",
            file_type=DocumentFileType.PDF,
            storage_path=str(tmp_path / "synthetic.pdf"),
            checksum="checksum-doc-001",
            size_bytes=1,
            status=DocumentStatus.UPLOADED,
        )
    )
    provider_result_json: dict[str, object] = {
        "requirements": [],
        "validation_issues": [],
        "status": RequirementRunStatus.COMPLETED.value,
        "error_code": None,
        "error_message": None,
        "run_metadata": {"model_name": "model-a", "prompt_version": "v1"},
    }
    _seed_requirement_run(
        repository,
        project_id="project-public",
        document_id="doc-001",
        run_id="reqrun-a",
        idempotency_key="req-a",
        status=RequirementRunStatus.COMPLETED,
        result_json=provider_result_json,
    )

    api.get_requirement_run(project_id="project-public", run_id="reqrun-a")
    api.get_latest_requirement_run(project_id="project-public", document_id="doc-001")

    assert parser_provider.calls == 0


class RequirementExecutionKwargs(TypedDict, total=False):
    timeout_seconds: float
    max_retries: int
    max_output_tokens: int


@pytest.mark.parametrize(
    ("kwargs", "expected_message"),
    [
        ({"timeout_seconds": 0}, "timeout_seconds must be positive"),
        ({"timeout_seconds": 61}, "timeout_seconds must be less than or equal to 60.0"),
        ({"max_retries": -1}, "max_retries must be non-negative"),
        ({"max_retries": 4}, "max_retries must be less than or equal to 3"),
        ({"max_output_tokens": 0}, "max_output_tokens must be positive"),
        (
            {"max_output_tokens": 4097},
            "max_output_tokens must be less than or equal to 4096",
        ),
    ],
)
def test_extract_requirements_validates_execution_parameters(
    tmp_path: Path,
    kwargs: RequirementExecutionKwargs,
    expected_message: str,
) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()

    with pytest.raises(ValueError, match=expected_message):
        api.extract_requirements(
            project_id="project-public",
            document_id="document-001",
            execution_context=context,
            model_name="model-a",
            prompt_version="v1",
            **kwargs,
        )


def test_parseable_docx_extracts_text_and_structured_table(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()

    document = api.upload_document(
        project_id="project-public",
        filename="synthetic.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        content=_simple_docx("Qualification requirements", [["Item", "Score"], ["Security", "5"]]),
        idempotency_key="upload-docx",
        execution_context=context,
    )
    task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-docx",
        execution_context=context,
    )
    completed = api.run_parse_task(
        project_id="project-public",
        task_id=task.task_id,
        execution_context=context,
    )
    view = api.get_parsed_document(project_id="project-public", document_id=document.document_id)

    assert completed.status is ParseTaskStatus.SUCCEEDED
    assert [block.block_type for block in view.blocks] == ["text", "table"]
    assert view.tables[0].rows == [["Item", "Score"], ["Security", "5"]]
    assert view.tables[0].cells[3].row_index == 1
    assert view.tables[0].cells[3].column_index == 1
    assert view.tables[0].cells[3].text == "5"


def test_synthetic_tender_post_parse_quality_checks(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()
    expected = json.loads(
        Path("demo_data/expected/manual_parse_check.json").read_text(encoding="utf-8")
    )
    deadline_text = expected["expected_facts"][0]["text"]
    content = _multi_page_pdf(
        [
            "合成标书页眉\n第一章 项目概况\n合成标书页脚",
            "合成标书页眉\n投标人应提供项目实施方案，内容包括需求分析、系统设计，\n合成标书页脚",
            "合成标书页眉\n开发计划、测试计划和上线保障。\n评审项|分值|说明;技术方案|30|按完整性评分;服务保障|20|按响应能力评分\n合成标书页脚",
            f"合成标书页眉\n{deadline_text}\n合成标书页脚",
        ]
    )
    document = api.upload_document(
        project_id="project-public",
        filename="demo-tender-001.pdf",
        mime_type="application/pdf",
        content=content,
        idempotency_key="upload-demo-tender-001",
        execution_context=context,
    )
    task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-demo-tender-001",
        execution_context=context,
    )

    completed = api.run_parse_task(
        project_id="project-public",
        task_id=task.task_id,
        execution_context=context,
    )
    view = api.get_parsed_document(project_id="project-public", document_id=document.document_id)
    block_texts = [block.text for block in view.blocks]

    assert expected["document_id"] == "demo-tender-001"
    assert completed.status is ParseTaskStatus.SUCCEEDED
    assert view.document.page_count == 4
    assert {block.page_number for block in view.blocks} == {1, 2, 3, 4}
    assert "合成标书页眉" not in block_texts
    assert "合成标书页脚" not in block_texts
    cross_page_text = (
        "投标人应提供项目实施方案，内容包括需求分析、系统设计，开发计划、测试计划和上线保障。"
    )
    assert cross_page_text in block_texts
    assert view.tables[0].page_number == 3
    assert view.tables[0].rows == [
        ["评审项", "分值", "说明"],
        ["技术方案", "30", "按完整性评分"],
        ["服务保障", "20", "按响应能力评分"],
    ]
    assert view.tables[0].cells[4].row_index == 1
    assert view.tables[0].cells[4].column_index == 1
    assert view.tables[0].cells[4].text == "30"

    deadline_block = next(block for block in view.blocks if block.text == deadline_text)
    assert deadline_block.page_number == expected["expected_facts"][0]["page_number"]
    quoted = api.get_parsed_block(
        project_id="project-public",
        document_id=document.document_id,
        page_number=deadline_block.page_number,
        block_id=deadline_block.block_id,
    )
    assert quoted.text == deadline_text

    before = [(block.page_number, block.block_id, block.text) for block in view.blocks]
    rerun = api.run_parse_task(
        project_id="project-public",
        task_id=task.task_id,
        execution_context=context,
    )
    after_view = api.get_parsed_document(
        project_id="project-public", document_id=document.document_id
    )
    after = [(block.page_number, block.block_id, block.text) for block in after_view.blocks]

    assert rerun.status is ParseTaskStatus.SUCCEEDED
    assert after == before


def test_scanned_pdf_records_retryable_no_text_failure(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()
    document = api.upload_document(
        project_id="project-public",
        filename="scan.pdf",
        mime_type="application/pdf",
        content=_scanned_pdf(),
        idempotency_key="upload-scan",
        execution_context=context,
    )
    task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-scan",
        execution_context=context,
    )

    failed = api.run_parse_task(
        project_id="project-public",
        task_id=task.task_id,
        execution_context=context,
    )

    assert failed.status is ParseTaskStatus.FAILED
    assert failed.error_type is ParseErrorType.OCR_REQUIRED
    assert failed.retryable is True
    assert "Synthetic" not in (failed.error_message or "")


def test_ocr_required_invalidates_previous_parsed_snapshot(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()
    document = api.upload_document(
        project_id="project-public",
        filename="document-that-changes.pdf",
        mime_type="application/pdf",
        content=_simple_pdf("Initial extractable text"),
        idempotency_key="upload-changing-document",
        execution_context=context,
    )
    first_task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-initial",
        execution_context=context,
    )
    first_result = api.run_parse_task(
        project_id="project-public",
        task_id=first_task.task_id,
        execution_context=context,
    )
    assert first_result.status is ParseTaskStatus.SUCCEEDED
    assert (
        len(
            api.get_parsed_document(
                project_id="project-public", document_id=document.document_id
            ).blocks
        )
        == 1
    )

    Path(document.storage_path).write_bytes(_scanned_pdf())
    second_task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-after-file-change",
        execution_context=context,
    )
    second_result = api.run_parse_task(
        project_id="project-public",
        task_id=second_task.task_id,
        execution_context=context,
    )

    assert second_result.status is ParseTaskStatus.FAILED
    assert second_result.error_type is ParseErrorType.OCR_REQUIRED
    document_record = api.service.repository.get_document(
        project_id="project-public",
        document_id=document.document_id,
    )
    assert document_record is not None
    assert document_record.status is DocumentStatus.OCR_REQUIRED
    assert (
        api.service.repository.list_blocks(
            project_id="project-public",
            document_id=document.document_id,
        )
        == []
    )
    assert (
        api.service.repository.list_tables(
            project_id="project-public",
            document_id=document.document_id,
        )
        == []
    )


def test_older_parse_task_cannot_replace_newer_snapshot(tmp_path: Path) -> None:
    parser = FakeParserProvider([])
    api = _api(tmp_path, parser)
    context = _context()
    document = api.upload_document(
        project_id="project-public",
        filename="document-with-racing-parses.pdf",
        mime_type="application/pdf",
        content=_simple_pdf("parse race"),
        idempotency_key="upload-racing-parses",
        execution_context=context,
    )

    def result(text: str, block_id: str) -> ParseDocumentResult:
        return ParseDocumentResult(
            document_id=document.document_id,
            page_count=1,
            blocks=[
                ParsedDocumentBlock(
                    document_id=document.document_id,
                    page_number=1,
                    block_id=block_id,
                    block_type="text",
                    text=text,
                    parser_name="fake-parser",
                    parser_version="test-only",
                )
            ],
            tables=[],
            parser_name="fake-parser",
            parser_version="test-only",
        )

    parser.responses = (
        result("newer parse", "newer-block"),
        result("older parse", "older-block"),
    )
    first_task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-older",
        execution_context=context,
    )
    second_task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-newer",
        execution_context=context,
    )

    newer_result = api.run_parse_task(
        project_id="project-public",
        task_id=second_task.task_id,
        execution_context=context,
    )
    assert newer_result.status is ParseTaskStatus.SUCCEEDED

    older_result = api.run_parse_task(
        project_id="project-public",
        task_id=first_task.task_id,
        execution_context=context,
    )
    assert older_result.status is ParseTaskStatus.FAILED
    assert older_result.error_type is ParseErrorType.PARSER_ERROR
    assert older_result.error_message == "parse task was superseded by a newer task"

    current_document = api.service.repository.get_document(
        project_id="project-public",
        document_id=document.document_id,
    )
    assert current_document is not None
    assert current_document.status is DocumentStatus.PARSED
    current = api.get_parsed_document(
        project_id="project-public",
        document_id=document.document_id,
    )
    assert [block.text for block in current.blocks] == ["newer parse"]


def test_scanned_pdf_can_run_ocr_lifecycle(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()
    document = api.upload_document(
        project_id="project-public",
        filename="scan.pdf",
        mime_type="application/pdf",
        content=_scanned_pdf(),
        idempotency_key="upload-scan-ocr",
        execution_context=context,
    )
    parse_task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-scan-ocr",
        execution_context=context,
    )
    failed_parse = api.run_parse_task(
        project_id="project-public",
        task_id=parse_task.task_id,
        execution_context=context,
    )
    assert failed_parse.status is ParseTaskStatus.FAILED
    assert failed_parse.error_type is ParseErrorType.OCR_REQUIRED
    document_record = api.service.repository.get_document(
        project_id="project-public",
        document_id=document.document_id,
    )
    assert document_record is not None
    assert document_record.status is DocumentStatus.OCR_REQUIRED

    ocr_task = api.create_ocr_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="ocr-scan-ocr",
        execution_context=context,
    )
    assert ocr_task.status is OcrTaskStatus.PENDING
    assert ocr_task.source_parse_task_id == failed_parse.task_id
    document_record = api.service.repository.get_document(
        project_id="project-public",
        document_id=document.document_id,
    )
    assert document_record is not None
    assert document_record.status is DocumentStatus.OCR_PENDING

    running = api.start_ocr_task(
        project_id="project-public",
        task_id=ocr_task.task_id,
        execution_context=context,
    )
    assert running.status is OcrTaskStatus.RUNNING
    document_record = api.service.repository.get_document(
        project_id="project-public",
        document_id=document.document_id,
    )
    assert document_record is not None
    assert document_record.status is DocumentStatus.OCR_RUNNING

    completed = api.complete_ocr_task(
        project_id="project-public",
        task_id=ocr_task.task_id,
        execution_context=context,
        pages=[
            OcrPageText(page_number=1, text="Scanned tender clause"),
            OcrPageText(page_number=2, text="Second OCR line"),
        ],
    )
    assert completed.status is OcrTaskStatus.SUCCEEDED
    assert completed.provider_name == "fake-ocr"
    assert completed.result_json == {
        "page_count": 2,
        "block_count": 2,
        "pages": [
            {"page_number": 1, "text": "Scanned tender clause"},
            {"page_number": 2, "text": "Second OCR line"},
        ],
    }
    parsed = api.get_parsed_document(project_id="project-public", document_id=document.document_id)
    assert parsed.document.status is DocumentStatus.PARSED
    source_parse_task = api.service.repository.get_parse_task(
        project_id="project-public",
        task_id=parse_task.task_id,
    )
    assert source_parse_task is not None
    assert source_parse_task.status is ParseTaskStatus.SUCCEEDED
    assert source_parse_task.error_type is None
    assert [block.block_type for block in parsed.blocks] == ["ocr_text", "ocr_text"]
    assert [block.text for block in parsed.blocks] == ["Scanned tender clause", "Second OCR line"]
    assert parsed.blocks[0].metadata["ocr_task_id"] == ocr_task.task_id
    latest_ocr_task = api.get_latest_ocr_task(
        project_id="project-public",
        document_id=document.document_id,
    )
    assert latest_ocr_task is not None
    assert latest_ocr_task.status is OcrTaskStatus.SUCCEEDED
    repeated_completed = api.complete_ocr_task(
        project_id="project-public",
        task_id=ocr_task.task_id,
        execution_context=context,
        pages=[OcrPageText(page_number=1, text="ignored")],
    )
    assert repeated_completed.task_id == completed.task_id
    assert (
        len(
            api.service.repository.list_blocks(
                project_id="project-public",
                document_id=document.document_id,
            )
        )
        == 2
    )
    with pytest.raises(DocumentServiceError, match="cannot be started"):
        api.start_ocr_task(
            project_id="project-public",
            task_id=ocr_task.task_id,
            execution_context=context,
        )
    with pytest.raises(DocumentServiceError, match="cannot fail"):
        api.fail_ocr_task(
            project_id="project-public",
            task_id=ocr_task.task_id,
            execution_context=context,
            error_code="SHOULD_NOT_APPLY",
            error_message="succeeded tasks are terminal",
            retryable=True,
        )
    with pytest.raises(DocumentServiceError, match="only failed"):
        api.retry_ocr_task(
            project_id="project-public",
            task_id=ocr_task.task_id,
            execution_context=context,
        )

    failed_document = api.upload_document(
        project_id="project-public",
        filename="scan-fail.pdf",
        mime_type="application/pdf",
        content=_scanned_pdf(),
        idempotency_key="upload-scan-fail",
        execution_context=context,
    )
    failed_parse_task = api.create_parse_task(
        project_id="project-public",
        document_id=failed_document.document_id,
        idempotency_key="parse-scan-fail",
        execution_context=context,
    )
    failed_parse = api.run_parse_task(
        project_id="project-public",
        task_id=failed_parse_task.task_id,
        execution_context=context,
    )
    assert failed_parse.status is ParseTaskStatus.FAILED
    assert failed_parse.error_type is ParseErrorType.OCR_REQUIRED

    direct_failed_ocr = api.create_ocr_task(
        project_id="project-public",
        document_id=failed_document.document_id,
        idempotency_key="ocr-scan-fail",
        execution_context=context,
    )
    assert direct_failed_ocr.status is OcrTaskStatus.PENDING

    failed = api.fail_ocr_task(
        project_id="project-public",
        task_id=direct_failed_ocr.task_id,
        execution_context=context,
        error_code="OCR_PROVIDER_UNAVAILABLE",
        error_message="provider is down",
        retryable=True,
    )
    assert failed.status is OcrTaskStatus.FAILED
    assert failed.error_code == "OCR_PROVIDER_UNAVAILABLE"
    assert failed.retryable is True

    repeated_failed = api.fail_ocr_task(
        project_id="project-public",
        task_id=direct_failed_ocr.task_id,
        execution_context=context,
        error_code="OCR_PROVIDER_UNAVAILABLE",
        error_message="provider is down",
        retryable=True,
    )
    assert repeated_failed.status is OcrTaskStatus.FAILED
    assert repeated_failed.task_id == direct_failed_ocr.task_id
    failed_document_record = api.service.repository.get_document(
        project_id="project-public",
        document_id=failed_document.document_id,
    )
    assert failed_document_record is not None
    assert failed_document_record.status is DocumentStatus.FAILED

    retried = api.retry_ocr_task(
        project_id="project-public",
        task_id=direct_failed_ocr.task_id,
        execution_context=context,
    )
    assert retried.status is OcrTaskStatus.PENDING
    assert retried.attempt_count == failed.attempt_count
    started_after_retry = api.start_ocr_task(
        project_id="project-public",
        task_id=direct_failed_ocr.task_id,
        execution_context=context,
    )
    assert started_after_retry.status is OcrTaskStatus.RUNNING
    assert started_after_retry.attempt_count == 1


def test_parse_failure_records_existing_status_and_cleans_temp_dir(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()
    document = api.upload_document(
        project_id="project-public",
        filename="empty.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        content=_empty_docx(),
        idempotency_key="upload-empty-docx",
        execution_context=context,
    )
    task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-empty-docx",
        execution_context=context,
    )

    failed = api.run_parse_task(
        project_id="project-public",
        task_id=task.task_id,
        execution_context=context,
    )

    assert failed.status is ParseTaskStatus.FAILED
    assert failed.error_type is ParseErrorType.NO_TEXT_EXTRACTED
    assert failed.retryable is False
    assert (
        api.service.repository.list_blocks(
            project_id="project-public",
            document_id=document.document_id,
        )
        == []
    )
    assert not (tmp_path / "tmp" / "project-public" / task.task_id).exists()


def _create_ocr_required_task(
    api: DocumentApi,
    *,
    context: ExecutionContext,
    suffix: str,
) -> tuple[str, str]:
    document = api.upload_document(
        project_id="project-public",
        filename=f"{suffix}.pdf",
        mime_type="application/pdf",
        content=_scanned_pdf(),
        idempotency_key=f"upload-{suffix}",
        execution_context=context,
    )
    parse_task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key=f"parse-{suffix}",
        execution_context=context,
    )
    failed_parse = api.run_parse_task(
        project_id="project-public",
        task_id=parse_task.task_id,
        execution_context=context,
    )
    assert failed_parse.status is ParseTaskStatus.FAILED
    assert failed_parse.error_type is ParseErrorType.OCR_REQUIRED
    ocr_task = api.create_ocr_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key=f"ocr-{suffix}",
        execution_context=context,
    )
    return document.document_id, ocr_task.task_id


def test_ocr_duplicate_create_and_concurrent_start_are_single_task(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()
    document_id, task_id = _create_ocr_required_task(api, context=context, suffix="claim")

    duplicate = api.create_ocr_task(
        project_id="project-public",
        document_id=document_id,
        idempotency_key="ocr-claim-second-key",
        execution_context=context,
    )
    assert duplicate.task_id == task_id
    assert duplicate.status is OcrTaskStatus.PENDING

    barrier = threading.Barrier(6)

    def start_once() -> OcrTaskStatus:
        barrier.wait()
        return api.start_ocr_task(
            project_id="project-public",
            task_id=task_id,
            execution_context=context,
        ).status

    with ThreadPoolExecutor(max_workers=6) as executor:
        statuses = list(executor.map(lambda _: start_once(), range(6)))

    assert statuses == [OcrTaskStatus.RUNNING] * 6
    task = api.get_ocr_task(project_id="project-public", task_id=task_id)
    assert task.status is OcrTaskStatus.RUNNING
    assert task.attempt_count == 1


def test_ocr_retry_respects_max_attempts_and_failed_only(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    api.service.config = replace(api.service.config, max_ocr_attempts=1)
    context = _context()
    _document_id, task_id = _create_ocr_required_task(api, context=context, suffix="max-retry")

    running = api.start_ocr_task(
        project_id="project-public",
        task_id=task_id,
        execution_context=context,
    )
    assert running.attempt_count == 1
    failed = api.fail_ocr_task(
        project_id="project-public",
        task_id=task_id,
        execution_context=context,
        error_code="OCR_PROVIDER_UNAVAILABLE",
        error_message="provider failed",
        retryable=True,
    )
    assert failed.status is OcrTaskStatus.FAILED
    with pytest.raises(DocumentServiceError, match="exceeded max retry attempts"):
        api.retry_ocr_task(
            project_id="project-public",
            task_id=task_id,
            execution_context=context,
        )


def test_invalid_ocr_completion_does_not_persist_partial_blocks(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()
    document_id, task_id = _create_ocr_required_task(api, context=context, suffix="invalid-ocr")
    api.start_ocr_task(
        project_id="project-public",
        task_id=task_id,
        execution_context=context,
    )

    with pytest.raises(DocumentServiceError, match="duplicate page numbers"):
        api.complete_ocr_task(
            project_id="project-public",
            task_id=task_id,
            execution_context=context,
            pages=[
                OcrPageText(page_number=1, text="first"),
                OcrPageText(page_number=1, text="second"),
            ],
        )

    assert (
        api.service.repository.list_blocks(
            project_id="project-public",
            document_id=document_id,
        )
        == []
    )
    task = api.get_ocr_task(project_id="project-public", task_id=task_id)
    assert task.status is OcrTaskStatus.RUNNING


def test_provider_registry_resolves_fake_ocr_by_execution_mode() -> None:
    public_ocr = FakeOCRProvider(
        responses=[FakeOCRResponse(pages=(OcrPageText(page_number=1, text="public"),))]
    )
    private_ocr = FakeOCRProvider(
        responses=[FakeOCRResponse(pages=(OcrPageText(page_number=1, text="private"),))]
    )
    registry = ProviderRegistry(
        public_llm=cast(Any, object()),
        public_ocr=public_ocr,
        private_ocr=private_ocr,
    )

    assert registry.ocr_for(_context(DeploymentMode.PUBLIC_DEMO)) is public_ocr
    assert registry.ocr_for(_context(DeploymentMode.PRIVATE)) is private_ocr

    missing = ProviderRegistry(public_llm=cast(Any, object()))
    with pytest.raises(ProviderError, match="ocr provider is required"):
        missing.ocr_for(_context())


def test_pdf_page_limit_returns_stable_parse_failure(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()
    page_objects = b"".join(
        f"{index + 3} 0 obj << /Type /Page /Parent 2 0 R >> endobj\n".encode()
        for index in range(201)
    )
    content = b"%PDF-1.4\n" + page_objects + b"trailer << /Root 1 0 R >>\n%%EOF\n"
    document = api.upload_document(
        project_id="project-public",
        filename="too-many-pages.pdf",
        mime_type="application/pdf",
        content=content,
        idempotency_key="upload-too-many-pages",
        execution_context=context,
    )
    task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-too-many-pages",
        execution_context=context,
    )

    failed = api.run_parse_task(
        project_id="project-public",
        task_id=task.task_id,
        execution_context=context,
    )

    assert failed.status is ParseTaskStatus.FAILED
    assert failed.error_type is ParseErrorType.PARSER_ERROR
    assert failed.retryable is False
    assert "page limit" in (failed.error_message or "")


@pytest.mark.parametrize(
    ("filename", "mime_type", "content", "expected"),
    [
        ("empty.pdf", "application/pdf", b"", ParseErrorType.EMPTY_FILE),
        (
            "huge.pdf",
            "application/pdf",
            b"%PDF-1.4\n" + (b"x" * 1_100_000),
            ParseErrorType.FILE_TOO_LARGE,
        ),
        ("bad.txt", "text/plain", b"hello", ParseErrorType.UNSUPPORTED_FILE_TYPE),
        ("bad.pdf", "application/pdf", b"not pdf", ParseErrorType.VALIDATION_ERROR),
    ],
)
def test_upload_validation_errors(
    tmp_path: Path,
    filename: str,
    mime_type: str,
    content: bytes,
    expected: ParseErrorType,
) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())

    with pytest.raises(DocumentServiceError) as exc_info:
        api.upload_document(
            project_id="project-public",
            filename=filename,
            mime_type=mime_type,
            content=content,
            idempotency_key="upload-bad",
            execution_context=_context(),
        )

    assert exc_info.value.error_type is expected


def test_parser_failure_records_error_type_without_blocks(tmp_path: Path) -> None:
    result = ParseDocumentResult(
        document_id="unused",
        page_count=0,
        blocks=[],
        tables=[],
        parser_name="fake-parser",
        parser_version="test-only",
    )
    api = _api(
        tmp_path,
        FakeParserProvider(
            [
                DocumentParserError(
                    ParseErrorType.PARSER_ERROR,
                    "parser failed before reading text",
                    retryable=False,
                ),
                result,
            ]
        ),
    )
    document = api.upload_document(
        project_id="project-public",
        filename="synthetic.pdf",
        mime_type="application/pdf",
        content=_simple_pdf("not returned by fake"),
        idempotency_key="upload-fail",
        execution_context=_context(),
    )
    task = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="parse-fail",
        execution_context=_context(),
    )

    failed = api.run_parse_task(
        project_id="project-public",
        task_id=task.task_id,
        execution_context=_context(),
    )

    assert failed.status is ParseTaskStatus.FAILED
    assert failed.error_type is ParseErrorType.PARSER_ERROR
    assert (
        api.service.repository.list_blocks(
            project_id="project-public",
            document_id=document.document_id,
        )
        == []
    )


def test_duplicate_task_submit_and_retry_do_not_duplicate_blocks(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    context = _context()
    document = api.upload_document(
        project_id="project-public",
        filename="synthetic.pdf",
        mime_type="application/pdf",
        content=_simple_pdf("Repeatable clause"),
        idempotency_key="upload-repeat",
        execution_context=context,
    )
    first = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="same-key",
        execution_context=context,
    )
    second = api.create_parse_task(
        project_id="project-public",
        document_id=document.document_id,
        idempotency_key="same-key",
        execution_context=context,
    )

    assert first.task_id == second.task_id
    api.run_parse_task(
        project_id="project-public",
        task_id=first.task_id,
        execution_context=context,
    )
    api.run_parse_task(
        project_id="project-public",
        task_id=first.task_id,
        execution_context=context,
    )
    blocks = api.get_parsed_document(
        project_id="project-public",
        document_id=document.document_id,
    ).blocks

    assert len(blocks) == 1
    assert blocks[0].block_id == "p1-b1"


def test_private_public_parser_denied_before_parse(tmp_path: Path) -> None:
    provider = ProviderEndpointConfig(
        kind=ProviderKind.DOCUMENT_PARSER,
        name="public-parser",
        endpoint="https://api.openai.com",
        deployment_scope=DeploymentScope.PUBLIC,
        data_retention=DataRetention.PROVIDER_RETAINED,
        telemetry_enabled=True,
    )
    config = RuntimeSecurityConfig(
        mode=DeploymentMode.PRIVATE,
        providers=(provider,),
        private_allowlist=NetworkAllowlist(),
        environment={},
    )
    startup = validate_startup_security(
        config,
        dns_resolver=lambda host, port: ("104.18.1.1",),
    )
    service = DocumentParsingService(
        repository=DocumentRepository(tmp_path / "db.sqlite3"),
        parser_provider=LocalDocumentParserProvider(),
        runtime_security_config=config,
        config=DocumentServiceConfig(storage_root=tmp_path / "storage", temp_root=tmp_path / "tmp"),
    )
    api = DocumentApi(service=service)

    assert startup.allowed is False
    assert SecurityErrorCode.PUBLIC_PROVIDER_IN_PRIVATE in {
        violation.code for violation in startup.violations
    }
    with pytest.raises(DocumentServiceError) as exc_info:
        api.upload_document(
            project_id="project-public",
            filename="synthetic.pdf",
            mime_type="application/pdf",
            content=_simple_pdf("internal"),
            idempotency_key="upload-private",
            execution_context=_context(DeploymentMode.PRIVATE),
        )
    assert exc_info.value.error_type is ParseErrorType.SECURITY_CHECK_FAILED


def test_search_hybrid_delegates_to_configured_service(tmp_path: Path) -> None:
    api = _api(tmp_path, LocalDocumentParserProvider())
    query = RetrievalQuery(project_id="project-public", query_text="投标保证金")
    execution_context = _context()
    candidate = RetrievalCandidate(
        project_id="project-public",
        document_id="doc-1",
        page_number=1,
        block_id="p1-b1",
        text="投标保证金为人民币10万元",
        block_type="text",
        keyword_score=0.4,
        vector_score=0.6,
        fused_score=0.5,
        retrieval_method=RetrievalMethod.HYBRID,
    )
    result = RetrievalResult(query=query, candidates=[candidate], total_candidates=1)
    hybrid_service = RecordingHybridRetrievalService(result=result)
    api = DocumentApi(service=api.service, hybrid_retrieval_service=hybrid_service)

    returned = api.search_hybrid(query=query, execution_context=execution_context)

    assert returned is result
    assert hybrid_service.requests == [(query, execution_context)]


def test_fake_parser_provider_unit_records_requests(tmp_path: Path) -> None:
    request = ParseDocumentRequest(
        document_id="doc-test",
        file_path=tmp_path / "x.pdf",
        file_type=DocumentFileType.PDF,
    )
    result = ParseDocumentResult(
        document_id="doc-test",
        page_count=1,
        blocks=[
            ParsedDocumentBlock(
                document_id="doc-test",
                page_number=1,
                block_id="p1-b1",
                block_type="text",
                text="fake text",
                parser_name="fake-parser",
                parser_version="test-only",
            )
        ],
        tables=[
            ParsedTable(
                table_id="p1-t1",
                page_number=1,
                rows=[["A"]],
                cells=[ParsedTableCell(row_index=0, column_index=0, text="A")],
            )
        ],
        parser_name="fake-parser",
        parser_version="test-only",
    )
    provider = FakeParserProvider([result])

    parsed = provider.parse(request=request, execution_context=_context())

    assert parsed == result
    assert provider.requests == [request]


def test_database_migration_creates_structured_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "db.sqlite3"

    version = migrate_database(db_path)

    with sqlite3.connect(db_path) as connection:
        table_names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        }
    with sqlite3.connect(db_path) as connection:
        requirement_run_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(requirement_runs)").fetchall()
        }
        scoring_run_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(scoring_runs)").fetchall()
        }
    assert version == SCHEMA_VERSION
    assert {
        "documents",
        "parse_tasks",
        "document_blocks",
        "document_tables",
        "requirement_runs",
        "scoring_runs",
    }.issubset(table_names)
    assert "created_sequence" in requirement_run_columns
    assert "created_sequence" in scoring_run_columns
    assert {"lease_owner", "lease_expires_at", "attempt_count"}.issubset(requirement_run_columns)
    assert {"lease_owner", "lease_expires_at", "attempt_count"}.issubset(scoring_run_columns)
