"""Auditable, snapshot-based project exports."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any
from uuid import uuid4
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from domain import ExportMode, ExportType, ProjectRecord, RequirementReviewStatus
from infrastructure import DocumentRepository, ExportRepository

from .docx_export_renderer import DocxExportRendererError, ReviewReportDocxRenderer

EXPORT_SNAPSHOT_VERSION = "1.0"
EXPORT_ARTIFACT_RETENTION_DAYS = 7
DRAFT_EXPORT_NOTICE = "内部草稿，非投标承诺"


class ExportEligibilityError(RuntimeError):
    def __init__(self, code: str, details: list[dict[str, str]] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.details = details or []


@dataclass(frozen=True, slots=True)
class GeneratedExport:
    export_run_id: str
    artifact_id: str
    file_name: str
    media_type: str
    content: bytes
    sha256: str


@dataclass(frozen=True, slots=True)
class AuditableExportService:
    repository: DocumentRepository
    export_repository: ExportRepository
    docx_renderer: ReviewReportDocxRenderer = ReviewReportDocxRenderer()
    artifact_retention_days: int = EXPORT_ARTIFACT_RETENTION_DAYS

    def __post_init__(self) -> None:
        if self.artifact_retention_days <= 0:
            raise ValueError("artifact retention days must be positive")

    def create(
        self,
        *,
        project: ProjectRecord,
        export_type: ExportType,
        export_mode: ExportMode,
        requested_by: str,
        creator_identity: dict[str, str | None],
        idempotency_key: str | None,
    ) -> GeneratedExport:
        if idempotency_key:
            existing = self.export_repository.get_by_idempotency(
                project_id=project.project_id, idempotency_key=idempotency_key
            )
            if existing is not None:
                return self._existing(existing)
        snapshot = self._snapshot(
            project=project,
            export_type=export_type,
            mode=export_mode,
            requested_by=requested_by,
            creator_identity=creator_identity,
        )
        self._check_sources(snapshot)
        if export_mode is ExportMode.FINAL:
            self._check_eligibility(snapshot)
        run_id = f"export_{uuid4().hex}"
        self.export_repository.create_run(
            {
                "export_run_id": run_id,
                "project_id": project.project_id,
                "export_type": export_type.value,
                "export_mode": export_mode.value,
                "status": "PENDING",
                "requested_by": requested_by,
                "idempotency_key": idempotency_key,
                "snapshot_version": EXPORT_SNAPSHOT_VERSION,
                "snapshot_json": json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
            }
        )
        try:
            content, media_type, suffix = self._render(snapshot, export_type)
        except DocxExportRendererError as exc:
            self.export_repository.fail_run(export_run_id=run_id, safe_error_code=exc.code)
            raise ExportEligibilityError(exc.code) from exc
        artifact_id = f"artifact_{uuid4().hex}"
        digest = hashlib.sha256(content).hexdigest()
        project_label = _safe_filename(project.name, fallback=project.project_id)
        self.export_repository.create_artifact(
            {
                "artifact_id": artifact_id,
                "project_id": project.project_id,
                "export_run_id": run_id,
                "file_name": f"{project_label}-review-report-{export_mode.value.lower()}.{suffix}"
                if export_type is ExportType.REVIEW_REPORT_DOCX
                else f"bid-agent-{project.project_id.lower()}-{export_mode.value.lower()}.{suffix}",
                "media_type": media_type,
                "storage_key": f"exports/{project.project_id}/{artifact_id}.{suffix}",
                "size_bytes": len(content),
                "sha256": digest,
                "created_by": requested_by,
                "expires_at": (
                    datetime.now(UTC) + timedelta(days=self.artifact_retention_days)
                ).isoformat(),
            }
        )
        return GeneratedExport(
            run_id,
            artifact_id,
            (
                f"{project_label}-review-report-{export_mode.value.lower()}.{suffix}"
                if export_type is ExportType.REVIEW_REPORT_DOCX
                else f"bid-agent-{project.project_id.lower()}-{export_mode.value.lower()}.{suffix}"
            ),
            media_type,
            content,
            digest,
        )

    def _snapshot(
        self,
        *,
        project: ProjectRecord,
        export_type: ExportType,
        mode: ExportMode,
        requested_by: str,
        creator_identity: dict[str, str | None],
    ) -> dict[str, Any]:
        requirements = self.repository.list_requirement_items(project_id=project.project_id)
        matrix = self.repository.list_response_matrix_items(project_id=project.project_id)
        reviews = {
            item.matrix_item_id: self.repository.list_response_matrix_reviews(
                project_id=project.project_id, matrix_item_id=item.matrix_item_id
            )
            for item in matrix
        }
        documents = self.repository.list_documents(project_id=project.project_id)
        return {
            "schema_version": EXPORT_SNAPSHOT_VERSION,
            "project_id": project.project_id,
            "project_name": project.name,
            "export_type": export_type.value,
            "export_mode": mode.value,
            "created_at": datetime.now(UTC).isoformat(),
            "generated_at": datetime.now(UTC).isoformat(),
            "requested_by": requested_by,
            "creator": dict(creator_identity),
            "is_final": mode is ExportMode.FINAL,
            "commitment_boundary": (
                "FINAL_SYSTEM_CHECKED_SNAPSHOT"
                if mode is ExportMode.FINAL
                else "INTERNAL_DRAFT_NON_BID_COMMITMENT"
            ),
            "draft_notice": DRAFT_EXPORT_NOTICE if mode is ExportMode.DRAFT else None,
            "requirement_items": [item.model_dump(mode="json") for item in requirements],
            "response_matrix_items": [item.model_dump(mode="json") for item in matrix],
            "validation_results": [
                {
                    "matrix_item_id": item.matrix_item_id,
                    **result.model_dump(mode="json"),
                }
                for item in matrix
                for result in item.rule_results
            ],
            "review_history": {
                key: [record.model_dump(mode="json") for record in value]
                for key, value in reviews.items()
            },
            "source_documents": [
                {
                    "document_id": document.document_id,
                    "file_name": document.filename,
                    "media_type": document.mime_type,
                    "checksum": document.checksum,
                    "status": document.status.value,
                    "page_count": document.page_count,
                }
                for document in documents
            ],
        }

    def _check_sources(self, snapshot: dict[str, Any]) -> None:
        project_id = str(snapshot["project_id"])
        problems: list[dict[str, str]] = []
        references = [
            reference
            for collection in (
                snapshot["requirement_items"],
                snapshot["response_matrix_items"],
            )
            for item in collection
            for reference in item.get("evidence", [])
        ]
        for reference in references:
            document_id = str(reference["document_id"])
            owner = self.repository.get_document_project_id(document_id=document_id)
            document = self.repository.get_document(
                project_id=project_id,
                document_id=document_id,
            )
            if owner != project_id or document is None:
                problems.append(
                    {
                        "document_id": document_id,
                        "code": "EXPORT_SOURCE_DELETED",
                    }
                )
        if problems:
            raise ExportEligibilityError("EXPORT_SOURCE_DELETED", problems)

    def _check_eligibility(self, snapshot: dict[str, Any]) -> None:
        requirements = snapshot["requirement_items"]
        matrix = snapshot["response_matrix_items"]
        matrix_by_requirement = {item["requirement_id"]: item for item in matrix}
        problems: list[dict[str, str]] = []
        for requirement in requirements:
            item = matrix_by_requirement.get(requirement["requirement_id"])
            if requirement["mandatory"] and item is None:
                problems.append(
                    {"requirement_id": requirement["requirement_id"], "code": "EXPORT_INCOMPLETE"}
                )
                continue
            if item is None:
                continue
            if item["review_status"] != RequirementReviewStatus.APPROVED.value:
                problems.append(
                    {"matrix_item_id": item["matrix_item_id"], "code": "EXPORT_NOT_APPROVED"}
                )
            if item["validation_status"] != "PASS":
                problems.append(
                    {"matrix_item_id": item["matrix_item_id"], "code": "EXPORT_VALIDATION_FAILED"}
                )
            if requirement["mandatory"] and not item["response_text"].strip():
                problems.append(
                    {"matrix_item_id": item["matrix_item_id"], "code": "EXPORT_INCOMPLETE"}
                )
        if problems:
            priority = (
                "EXPORT_VALIDATION_FAILED",
                "EXPORT_INCOMPLETE",
                "EXPORT_NOT_APPROVED",
            )
            codes = {problem["code"] for problem in problems}
            code = next(candidate for candidate in priority if candidate in codes)
            raise ExportEligibilityError(code, problems)

    def _render(self, snapshot: dict[str, Any], export_type: ExportType) -> tuple[bytes, str, str]:
        if export_type is ExportType.PROJECT_JSON:
            return (
                json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True).encode(),
                "application/json",
                "json",
            )
        if export_type is ExportType.RESPONSE_MATRIX_XLSX:
            return (
                _xlsx(snapshot),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "xlsx",
            )
        if export_type is ExportType.REVIEW_REPORT_DOCX:
            return (
                self.docx_renderer.render(snapshot),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "docx",
            )
        raise ExportEligibilityError("EXPORT_SERVICE_UNAVAILABLE")

    def _existing(self, row: sqlite3.Row) -> GeneratedExport:
        data = {key: row[key] for key in row.keys()}
        raise ExportEligibilityError(
            "EXPORT_SERVICE_UNAVAILABLE",
            [{"export_run_id": data["export_run_id"], "code": "REUSE_DOWNLOAD_REQUIRED"}],
        )


def _xlsx(snapshot: dict[str, Any]) -> bytes:
    requirements = {item["requirement_id"]: item for item in snapshot["requirement_items"]}
    matrix_items = snapshot["response_matrix_items"]
    draft_notice = str(
        snapshot.get("draft_notice")
        or (DRAFT_EXPORT_NOTICE if snapshot["export_mode"] == ExportMode.DRAFT.value else "")
    )
    project_rows = [
        ["字段", "值"],
        ["项目名称", snapshot["project_name"]],
        ["导出模式", snapshot["export_mode"]],
        ["导出版本", snapshot["schema_version"]],
        ["生成时间", snapshot["generated_at"]],
        ["操作者", snapshot["requested_by"]],
        ["条目统计", len(matrix_items)],
        [
            "审核状态统计",
            json.dumps(
                _status_counts(matrix_items, "review_status"),
                ensure_ascii=False,
                sort_keys=True,
            ),
        ],
    ]
    if draft_notice:
        project_rows.insert(1, ["草稿声明", draft_notice])

    matrix_rows: list[list[object]] = [
        [
            "序号",
            "需求类型",
            "需求标题",
            "mandatory",
            "参数名称",
            "运算符",
            "期望值",
            "单位",
            "响应内容",
            "校验状态",
            "审核状态",
            "审核人",
            "证据文档",
            "页码",
            "block_id",
            "rule_codes",
        ]
    ]
    for index, item in enumerate(matrix_items, 1):
        requirement = requirements.get(item["requirement_id"], {})
        evidence = item.get("evidence") or []
        matrix_rows.append(
            [
                index,
                requirement.get("requirement_type", ""),
                requirement.get("title", ""),
                requirement.get("mandatory", False),
                requirement.get("parameter_name", ""),
                requirement.get("operator", ""),
                requirement.get("expected_value", ""),
                requirement.get("unit", ""),
                item.get("response_text", ""),
                item.get("validation_status", ""),
                item.get("review_status", ""),
                item.get("reviewer_id") or "",
                _join_values(evidence, "document_id"),
                _join_values(evidence, "page_number"),
                _join_values(evidence, "block_id"),
                ", ".join(result["rule_code"] for result in item.get("rule_results", [])),
            ]
        )
    if draft_notice:
        matrix_rows.insert(1, [draft_notice])

    validation_rows: list[list[object]] = [["matrix_item_id", "rule_code", "status", "message"]]
    for item in matrix_items:
        validation_rows.extend(
            [
                [
                    item["matrix_item_id"],
                    result["rule_code"],
                    result["status"],
                    result["message"],
                ]
                for result in item.get("rule_results", [])
            ]
        )

    review_rows: list[list[object]] = [
        [
            "matrix_item_id",
            "previous_status",
            "new_status",
            "reviewer_id",
            "review_comment",
            "request_id",
            "created_at",
        ]
    ]
    for matrix_item_id, records in snapshot["review_history"].items():
        review_rows.extend(
            [
                [
                    matrix_item_id,
                    record["previous_status"],
                    record["new_status"],
                    record["reviewer_id"],
                    record.get("review_comment") or "",
                    record["request_id"],
                    record.get("created_at") or "",
                ]
                for record in records
            ]
        )

    sheets = [
        ("项目信息", project_rows, False),
        ("响应矩阵", matrix_rows, True),
        ("校验明细", validation_rows, True),
        ("审核历史", review_rows, True),
    ]
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _content_types_xml(len(sheets)))
        archive.writestr("_rels/.rels", _root_relationships_xml())
        archive.writestr("xl/workbook.xml", _workbook_xml([name for name, _, _ in sheets]))
        archive.writestr("xl/_rels/workbook.xml.rels", _workbook_relationships_xml(len(sheets)))
        archive.writestr("xl/styles.xml", _styles_xml())
        for index, (_, rows, filter_enabled) in enumerate(sheets, 1):
            archive.writestr(
                f"xl/worksheets/sheet{index}.xml",
                _sheet_xml(rows, filter_enabled=filter_enabled),
            )
    return output.getvalue()


def _safe_filename(value: str, *, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff._-]+", "-", value).strip(".-")
    return cleaned[:100] or fallback


def _status_counts(items: list[dict[str, Any]], field: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        value = str(item.get(field, "UNKNOWN"))
        counts[value] = counts.get(value, 0) + 1
    return counts


def _join_values(items: list[dict[str, Any]], field: str) -> str:
    return ", ".join(str(item[field]) for item in items if item.get(field) is not None)


def _sheet_xml(rows: list[list[object]], *, filter_enabled: bool) -> str:
    max_columns = max((len(row) for row in rows), default=1)
    widths = []
    for column in range(max_columns):
        width = max(
            (len(str(row[column])) for row in rows if column < len(row)),
            default=8,
        )
        widths.append(min(max(width + 2, 10), 60))
    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" '
        'activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>',
        "<cols>",
        *[
            f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>'
            for index, width in enumerate(widths, 1)
        ],
        "</cols><sheetData>",
    ]
    for index, row in enumerate(rows, 1):
        lines.append(f'<row r="{index}">')
        for col, value in enumerate(row, 1):
            text = str(value or "")
            if text[:1] in {"=", "+", "-", "@"}:
                text = "'" + text
            cell_ref = f"{_column_letter(col)}{index}"
            lines.append(
                f'<c r="{cell_ref}" s="1" t="inlineStr">'
                f'<is><t xml:space="preserve">{escape(text)}</t></is></c>'
            )
        lines.append("</row>")
    lines.append("</sheetData>")
    if filter_enabled and rows:
        lines.append(f'<autoFilter ref="A1:{_column_letter(max_columns)}{len(rows)}"/>')
    lines.append("</worksheet>")
    return "".join(lines)


def _column_letter(column: int) -> str:
    letters = ""
    while column:
        column, remainder = divmod(column - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _content_types_xml(sheet_count: int) -> str:
    sheet_overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{index}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for index in range(1, sheet_count + 1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        f"{sheet_overrides}</Types>"
    )


def _root_relationships_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>'
    )


def _workbook_xml(sheet_names: list[str]) -> str:
    sheets = "".join(
        f'<sheet name="{escape(name)}" sheetId="{index}" r:id="rId{index}"/>'
        for index, name in enumerate(sheet_names, 1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{sheets}</sheets></workbook>"
    )


def _workbook_relationships_xml(sheet_count: int) -> str:
    relationships = "".join(
        f'<Relationship Id="rId{index}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{index}.xml"/>'
        for index in range(1, sheet_count + 1)
    )
    relationships += (
        f'<Relationship Id="rId{sheet_count + 1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{relationships}</Relationships>"
    )


def _styles_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="1"><font><sz val="11"/><name val="Arial"/></font></fonts>'
        '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>'
        '<borders count="1"><border/></borders>'
        '<cellStyleXfs count="1"><xf/></cellStyleXfs>'
        '<cellXfs count="2"><xf/><xf applyAlignment="1">'
        '<alignment wrapText="1" vertical="top"/></xf></cellXfs>'
        "</styleSheet>"
    )
