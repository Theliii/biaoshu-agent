"""Local document parser provider implementations."""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from domain import ExecutionContext
from domain.document import (
    DocumentFileType,
    ParsedDocumentBlock,
    ParseDocumentRequest,
    ParseDocumentResult,
    ParsedTable,
    ParsedTableCell,
    ParseErrorType,
)


class DocumentParserError(RuntimeError):
    def __init__(self, error_type: ParseErrorType, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.retryable = retryable


MAX_PDF_PAGES = 200
MAX_DOCX_MEMBERS = 256
MAX_DOCX_UNCOMPRESSED_BYTES = 25 * 1024 * 1024
MAX_DOCX_COMPRESSION_RATIO = 100


@dataclass(frozen=True, slots=True)
class LocalDocumentParserProvider:
    """Pure local parser for text PDFs and OOXML Word documents.

    This provider intentionally avoids network access and third-party SDKs. PDF support is limited
    to simple text PDFs with extractable content streams; scanned PDFs return OCR_REQUIRED.
    DOCX parsing uses the OOXML zip/xml structure and preserves table row/column relationships.
    """

    parser_name: str = "local-stdlib-document-parser"
    parser_version: str = "1.1.0"
    endpoint: str = "local://document-parser"

    def parse(
        self,
        *,
        request: ParseDocumentRequest,
        execution_context: ExecutionContext,
    ) -> ParseDocumentResult:
        if request.file_type is DocumentFileType.PDF:
            return self._parse_pdf(request)
        if request.file_type is DocumentFileType.DOCX:
            return self._parse_docx(request)
        raise DocumentParserError(
            ParseErrorType.UNSUPPORTED_FILE_TYPE,
            "document file type is not supported by the local parser",
            retryable=False,
        )

    def _parse_pdf(self, request: ParseDocumentRequest) -> ParseDocumentResult:
        data = request.file_path.read_bytes()
        page_count = self._pdf_page_count(data)
        page_texts = self._extract_pdf_page_texts(data, page_count=page_count)
        if len(page_texts) < page_count:
            raise DocumentParserError(
                ParseErrorType.OCR_REQUIRED,
                "PDF contains pages without extractable text and requires OCR",
                retryable=True,
            )
        page_lines = [_body_lines(text) for text in page_texts]
        header_footer_lines = _repeated_margin_lines(page_lines)
        blocks: list[ParsedDocumentBlock] = []
        tables: list[ParsedTable] = []
        table_index = 0
        pending_continuation: tuple[int, str] | None = None
        for index, lines in enumerate(page_lines, start=1):
            page_number = min(index, page_count)
            body_lines = [line for line in lines if line not in header_footer_lines]
            for line in body_lines:
                if pending_continuation is not None and _pipe_table_rows(line) is None:
                    start_page, pending_text = pending_continuation
                    blocks.append(
                        ParsedDocumentBlock(
                            document_id=request.document_id,
                            page_number=start_page,
                            block_id=f"p{start_page}-b{len(blocks) + 1}",
                            block_type="text",
                            text=_normalize_text(f"{pending_text}{line}"),
                            bounding_box=None,
                            parser_name=self.parser_name,
                            parser_version=self.parser_version,
                            metadata={"continued_to_page": page_number},
                        )
                    )
                    pending_continuation = None
                    continue
                table_rows = _pipe_table_rows(line)
                if table_rows is not None:
                    if pending_continuation is not None:
                        start_page, pending_text = pending_continuation
                        blocks.append(
                            ParsedDocumentBlock(
                                document_id=request.document_id,
                                page_number=start_page,
                                block_id=f"p{start_page}-b{len(blocks) + 1}",
                                block_type="text",
                                text=pending_text,
                                bounding_box=None,
                                parser_name=self.parser_name,
                                parser_version=self.parser_version,
                            )
                        )
                        pending_continuation = None
                    table_index += 1
                    table_id = f"p{page_number}-t{table_index}"
                    cells = _table_cells(table_rows)
                    tables.append(
                        ParsedTable(
                            table_id=table_id,
                            page_number=page_number,
                            rows=table_rows,
                            cells=cells,
                            bounding_box=None,
                        )
                    )
                    blocks.append(
                        ParsedDocumentBlock(
                            document_id=request.document_id,
                            page_number=page_number,
                            block_id=table_id,
                            block_type="table",
                            text="\n".join(" | ".join(row) for row in table_rows),
                            bounding_box=None,
                            parser_name=self.parser_name,
                            parser_version=self.parser_version,
                            metadata={"table_id": table_id, "rows": len(table_rows)},
                        )
                    )
                    continue
                cleaned = _normalize_text(line)
                if not cleaned:
                    continue
                if _may_continue_on_next_page(cleaned):
                    if pending_continuation is not None:
                        start_page, pending_text = pending_continuation
                        blocks.append(
                            ParsedDocumentBlock(
                                document_id=request.document_id,
                                page_number=start_page,
                                block_id=f"p{start_page}-b{len(blocks) + 1}",
                                block_type="text",
                                text=pending_text,
                                bounding_box=None,
                                parser_name=self.parser_name,
                                parser_version=self.parser_version,
                            )
                        )
                    pending_continuation = (page_number, cleaned)
                    continue
                blocks.append(
                    ParsedDocumentBlock(
                        document_id=request.document_id,
                        page_number=page_number,
                        block_id=f"p{page_number}-b{len(blocks) + 1}",
                        block_type="text",
                        text=cleaned,
                        bounding_box=None,
                        parser_name=self.parser_name,
                        parser_version=self.parser_version,
                    )
                )
        if pending_continuation is not None:
            start_page, pending_text = pending_continuation
            blocks.append(
                ParsedDocumentBlock(
                    document_id=request.document_id,
                    page_number=start_page,
                    block_id=f"p{start_page}-b{len(blocks) + 1}",
                    block_type="text",
                    text=pending_text,
                    bounding_box=None,
                    parser_name=self.parser_name,
                    parser_version=self.parser_version,
                )
            )
        if not blocks:
            raise DocumentParserError(
                ParseErrorType.OCR_REQUIRED,
                "PDF contains no extractable text blocks and requires OCR",
                retryable=True,
            )
        return ParseDocumentResult(
            document_id=request.document_id,
            page_count=page_count,
            blocks=blocks,
            tables=tables,
            parser_name=self.parser_name,
            parser_version=self.parser_version,
        )

    def _pdf_page_count(self, data: bytes) -> int:
        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-2048:]:
            raise DocumentParserError(
                ParseErrorType.PARSER_ERROR,
                "PDF structure is invalid or truncated",
                retryable=False,
            )
        page_count = max(1, len(re.findall(rb"/Type\s*/Page\b", data)))
        if page_count > MAX_PDF_PAGES:
            raise DocumentParserError(
                ParseErrorType.PARSER_ERROR,
                "PDF exceeds the supported page limit",
                retryable=False,
            )
        return page_count

    def _extract_pdf_page_texts(self, data: bytes, *, page_count: int) -> list[str]:
        page_texts = self._extract_pdf_stream_texts(data)
        if not page_texts and _pdf_has_image_only_content(data):
            raise DocumentParserError(
                ParseErrorType.OCR_REQUIRED,
                "PDF contains image-only pages and requires OCR",
                retryable=True,
            )
        return page_texts[:page_count]

    def _extract_pdf_stream_texts(self, data: bytes) -> list[str]:
        texts: list[str] = []
        for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, flags=re.DOTALL):
            stream = match.group(1)
            decoded = self._maybe_decompress(stream)
            extracted = self._extract_text_from_pdf_content(decoded)
            if extracted:
                texts.append(extracted)
        return texts

    def _maybe_decompress(self, stream: bytes) -> bytes:
        stripped = stream.strip()
        try:
            return zlib.decompress(stripped)
        except zlib.error:
            return stripped

    def _extract_text_from_pdf_content(self, content: bytes) -> str:
        text_parts: list[str] = []
        content_text = _decode_pdf_content_bytes(content)
        for literal in re.findall(r"\(((?:\\.|[^\\)])*)\)\s*Tj", content_text):
            text_parts.append(_decode_pdf_literal(literal))
        for array_body in re.findall(r"\[(.*?)\]\s*TJ", content_text, flags=re.DOTALL):
            for literal in re.findall(r"\((?:\\.|[^\\)])*\)", array_body):
                text_parts.append(_decode_pdf_literal(literal[1:-1]))
        return "\n".join(text_parts)

    def _parse_docx(self, request: ParseDocumentRequest) -> ParseDocumentResult:
        try:
            with ZipFile(request.file_path) as archive:
                _validate_docx_archive(archive)
                xml_bytes = archive.read("word/document.xml")
        except (BadZipFile, KeyError) as exc:
            raise DocumentParserError(
                ParseErrorType.PARSER_ERROR,
                "DOCX package is invalid or missing document.xml",
                retryable=False,
            ) from exc
        except DocumentParserError:
            raise

        try:
            root = ElementTree.fromstring(xml_bytes)
        except ElementTree.ParseError as exc:
            raise DocumentParserError(
                ParseErrorType.PARSER_ERROR,
                "DOCX document.xml is not well-formed XML",
                retryable=False,
            ) from exc
        namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        blocks: list[ParsedDocumentBlock] = []
        tables: list[ParsedTable] = []
        block_index = 0
        table_index = 0
        body = root.find("w:body", namespace)
        if body is None:
            raise DocumentParserError(
                ParseErrorType.NO_TEXT_EXTRACTED,
                "DOCX body contains no parseable content",
                retryable=False,
            )

        for element in list(body):
            tag_name = _local_name(element.tag)
            if tag_name == "p":
                text = _paragraph_text(element, namespace)
                if text:
                    block_index += 1
                    blocks.append(
                        ParsedDocumentBlock(
                            document_id=request.document_id,
                            page_number=1,
                            block_id=f"p1-b{block_index}",
                            block_type="text",
                            text=text,
                            bounding_box=None,
                            parser_name=self.parser_name,
                            parser_version=self.parser_version,
                        )
                    )
            elif tag_name == "tbl":
                table_index += 1
                rows, cells = _table_content(element, namespace)
                if rows:
                    table_id = f"p1-t{table_index}"
                    tables.append(
                        ParsedTable(
                            table_id=table_id,
                            page_number=1,
                            rows=rows,
                            cells=cells,
                            bounding_box=None,
                        )
                    )
                    block_index += 1
                    blocks.append(
                        ParsedDocumentBlock(
                            document_id=request.document_id,
                            page_number=1,
                            block_id=table_id,
                            block_type="table",
                            text="\n".join(" | ".join(row) for row in rows),
                            bounding_box=None,
                            parser_name=self.parser_name,
                            parser_version=self.parser_version,
                            metadata={"table_id": table_id, "rows": len(rows)},
                        )
                    )

        if not blocks:
            raise DocumentParserError(
                ParseErrorType.NO_TEXT_EXTRACTED,
                "DOCX contains no extractable text blocks",
                retryable=False,
            )
        return ParseDocumentResult(
            document_id=request.document_id,
            page_count=1,
            blocks=blocks,
            tables=tables,
            parser_name=self.parser_name,
            parser_version=self.parser_version,
        )


def _decode_pdf_content_bytes(value: bytes) -> str:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return value.decode("latin-1", errors="ignore")


def _decode_pdf_literal(value: str) -> str:
    replacements = {
        r"\(": "(",
        r"\)": ")",
        r"\\": "\\",
        r"\n": "\n",
        r"\r": "\r",
        r"\t": "\t",
        r"\b": "\b",
        r"\f": "\f",
    }
    for source, target in replacements.items():
        value = value.replace(source, target)
    return value


def _pdf_has_image_only_content(data: bytes) -> bool:
    return bool(re.search(rb"/Subtype\s*/Image\b|/XObject\b", data))


def _validate_docx_archive(archive: ZipFile) -> None:
    infos = archive.infolist()
    if len(infos) > MAX_DOCX_MEMBERS:
        raise DocumentParserError(
            ParseErrorType.PARSER_ERROR,
            "DOCX package exceeds the supported member count",
            retryable=False,
        )
    total_uncompressed = 0
    for info in infos:
        _validate_docx_member_name(info.filename)
        total_uncompressed += info.file_size
        if total_uncompressed > MAX_DOCX_UNCOMPRESSED_BYTES:
            raise DocumentParserError(
                ParseErrorType.PARSER_ERROR,
                "DOCX package exceeds the supported uncompressed size",
                retryable=False,
            )
        if (
            info.compress_size > 0
            and info.file_size / info.compress_size > MAX_DOCX_COMPRESSION_RATIO
        ):
            raise DocumentParserError(
                ParseErrorType.PARSER_ERROR,
                "DOCX package compression ratio exceeds the supported limit",
                retryable=False,
            )


def _validate_docx_member_name(filename: str) -> None:
    path = PurePosixPath(filename.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts:
        raise DocumentParserError(
            ParseErrorType.PARSER_ERROR,
            "DOCX package contains an unsafe member path",
            retryable=False,
        )


def _normalize_text(value: str) -> str:
    return " ".join(value.replace("\x00", " ").split())


def _body_lines(value: str) -> list[str]:
    return [line for line in (_normalize_text(line) for line in value.splitlines()) if line]


def _repeated_margin_lines(page_lines: list[list[str]]) -> set[str]:
    if len(page_lines) < 2:
        return set()
    candidates: dict[str, int] = {}
    for lines in page_lines:
        for line in {*lines[:1], *lines[-1:]}:
            candidates[line] = candidates.get(line, 0) + 1
    threshold = max(2, len(page_lines) // 2 + 1)
    return {line for line, count in candidates.items() if count >= threshold}


def _pipe_table_rows(line: str) -> list[list[str]] | None:
    if "|" not in line or ";" not in line:
        return None
    rows = [[cell.strip() for cell in row.split("|")] for row in line.split(";") if row.strip()]
    if len(rows) < 2:
        return None
    column_count = len(rows[0])
    if column_count < 2 or any(len(row) != column_count for row in rows):
        return None
    return rows


def _table_cells(rows: list[list[str]]) -> list[ParsedTableCell]:
    return [
        ParsedTableCell(row_index=row_index, column_index=column_index, text=cell)
        for row_index, row in enumerate(rows)
        for column_index, cell in enumerate(row)
    ]


def _may_continue_on_next_page(text: str) -> bool:
    return text.endswith(("，", "、", "；", "：", ",", ";", ":"))


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _paragraph_text(element: ElementTree.Element, namespace: dict[str, str]) -> str:
    texts = [text.text or "" for text in element.findall(".//w:t", namespace)]
    return _normalize_text("".join(texts))


def _table_content(
    element: ElementTree.Element, namespace: dict[str, str]
) -> tuple[list[list[str]], list[ParsedTableCell]]:
    rows: list[list[str]] = []
    cells: list[ParsedTableCell] = []
    for row_index, row in enumerate(element.findall("w:tr", namespace)):
        row_values: list[str] = []
        for column_index, cell in enumerate(row.findall("w:tc", namespace)):
            paragraph_texts = (
                _paragraph_text(paragraph, namespace)
                for paragraph in cell.findall("w:p", namespace)
            )
            cell_text = _normalize_text(" ".join(paragraph_texts))
            row_values.append(cell_text)
            cells.append(
                ParsedTableCell(
                    row_index=row_index,
                    column_index=column_index,
                    text=cell_text,
                    row_span=1,
                    column_span=1,
                    bounding_box=None,
                )
            )
        if row_values:
            rows.append(row_values)
    return rows, cells
