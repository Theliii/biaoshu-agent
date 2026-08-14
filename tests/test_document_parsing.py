from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import TypedDict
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
    ParsedDocumentBlock,
    ParseDocumentRequest,
    ParseDocumentResult,
    ParsedTable,
    ParsedTableCell,
    ParseErrorType,
    ParseTaskStatus,
)
from infrastructure import DocumentRepository, migrate_database
from providers.document_parser import DocumentParserError, LocalDocumentParserProvider
from providers.fake_parser import FakeParserProvider


def _context(mode: DeploymentMode = DeploymentMode.PUBLIC_DEMO) -> ExecutionContext:
    return ExecutionContext(
        project_id="project-public",
        request_id="request-001",
        mode=mode,
        data_level=DataLevel.PUBLIC if mode is DeploymentMode.PUBLIC_DEMO else DataLevel.INTERNAL,
        allowed_providers=(ProviderKind.DOCUMENT_PARSER,),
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
    provider = ProviderEndpointConfig(
        kind=ProviderKind.DOCUMENT_PARSER,
        name="local-parser",
        endpoint="local://document-parser",
        deployment_scope=DeploymentScope.PRIVATE,
        data_retention=DataRetention.NONE,
        telemetry_enabled=False,
    )
    return RuntimeSecurityConfig(
        mode=mode,
        providers=(provider,),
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
    def __init__(self) -> None:
        self.requests: list[RequirementExtractionRequest] = []

    def extract_requirements(
        self,
        *,
        project_id: str,
        document_id: str,
        execution_context: ExecutionContext,
        source_blocks: Sequence[ParsedDocumentBlock],
        model_name: str,
        prompt_version: str,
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
            "model_name": model_name,
            "prompt_version": prompt_version,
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
    from io import BytesIO

    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types></Types>")
        archive.writestr("word/document.xml", document_xml)
    return buffer.getvalue()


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
    assert version == 2
    assert {"documents", "parse_tasks", "document_blocks", "document_tables"}.issubset(table_names)
