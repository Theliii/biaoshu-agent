"""Snapshot-only DOCX renderer for review reports."""

from __future__ import annotations

from io import BytesIO
from typing import Any

from docx import Document
from docx.document import Document as DocxDocument
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.shared import Inches, Pt


class DocxExportRendererError(RuntimeError):
    """A safe, classifiable DOCX rendering failure."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ReviewReportDocxRenderer:
    """Render a completed export snapshot without reading application state."""

    def render(self, snapshot: dict[str, Any]) -> bytes:
        try:
            return self._render(snapshot)
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise DocxExportRendererError("EXPORT_RENDER_INVALID_SNAPSHOT") from exc
        except Exception as exc:
            raise DocxExportRendererError("EXPORT_RENDER_FAILED") from exc

    def _render(self, snapshot: dict[str, Any]) -> bytes:
        document = Document()
        self._configure(document)
        self._cover(document, snapshot)
        self._boundary(document, snapshot)
        self._summary(document, snapshot)
        self._matrix(document, snapshot)
        self._validation(document, snapshot)
        self._evidence(document, snapshot)
        self._history(document, snapshot)
        output = BytesIO()
        document.save(output)
        return output.getvalue()

    @staticmethod
    def _configure(document: DocxDocument) -> None:
        section = document.sections[0]
        section.top_margin = Inches(0.65)
        section.bottom_margin = Inches(0.65)
        section.left_margin = Inches(0.7)
        section.right_margin = Inches(0.7)
        normal = document.styles["Normal"]
        normal.font.name = "Arial"
        normal.font.size = Pt(9)
        normal.paragraph_format.space_after = Pt(3)

    @staticmethod
    def _title(document: DocxDocument, text: str) -> None:
        paragraph = document.add_paragraph()
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = paragraph.add_run(text)
        run.bold = True
        run.font.size = Pt(20)

    def _cover(self, document: DocxDocument, snapshot: dict[str, Any]) -> None:
        self._title(document, "响应矩阵审核报告")
        paragraph = document.add_paragraph()
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        paragraph.add_run(str(snapshot["project_name"])).bold = True
        for label, key in (
            ("导出模式", "export_mode"),
            ("导出版本", "schema_version"),
            ("生成时间", "generated_at"),
            ("操作者", "requested_by"),
        ):
            paragraph = document.add_paragraph()
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            paragraph.add_run(f"{label}：{snapshot[key]}")
        document.add_paragraph().add_run().add_break(WD_BREAK.PAGE)

    def _boundary(self, document: DocxDocument, snapshot: dict[str, Any]) -> None:
        document.add_heading("导出边界说明", level=1)
        document.add_paragraph(
            "FINAL 仅表示生成快照时系统审核和确定性校验条件满足，不代表法律、商务或投标审批完成。"
        )
        if snapshot["export_mode"] == "DRAFT":
            document.add_paragraph("内部草稿，非投标承诺").runs[0].bold = True

    def _summary(self, document: DocxDocument, snapshot: dict[str, Any]) -> None:
        requirements = snapshot["requirement_items"]
        matrix = snapshot["response_matrix_items"]
        document.add_heading("项目摘要", level=1)
        rows = [
            ("需求总数", len(requirements)),
            ("mandatory 数量", sum(bool(item.get("mandatory")) for item in requirements)),
            ("矩阵条目数", len(matrix)),
        ]
        for field in ("validation_status", "review_status"):
            counts = self._counts(matrix, field)
            rows.extend((f"{field} {key}", value) for key, value in sorted(counts.items()))
        self._table(document, ["指标", "数量"], [[key, value] for key, value in rows])

    def _matrix(self, document: DocxDocument, snapshot: dict[str, Any]) -> None:
        document.add_heading("响应矩阵明细", level=1)
        requirements = {item["requirement_id"]: item for item in snapshot["requirement_items"]}
        headers = [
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
        ]
        rows = []
        for index, item in enumerate(snapshot["response_matrix_items"], 1):
            requirement = requirements.get(item["requirement_id"], {})
            rows.append(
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
                ]
            )
        self._table(document, headers, rows)

    def _validation(self, document: DocxDocument, snapshot: dict[str, Any]) -> None:
        document.add_heading("校验明细", level=1)
        rows = [
            [
                item["matrix_item_id"],
                item.get("rule_code", ""),
                item.get("status", ""),
                item.get("message", ""),
            ]
            for item in snapshot["validation_results"]
        ]
        self._table(document, ["matrix_item_id", "rule_code", "status", "message"], rows)

    def _evidence(self, document: DocxDocument, snapshot: dict[str, Any]) -> None:
        document.add_heading("证据定位", level=1)
        filenames = {
            item["document_id"]: item.get("file_name", "") for item in snapshot["source_documents"]
        }
        rows = []
        for item in snapshot["response_matrix_items"] + snapshot["requirement_items"]:
            for evidence in item.get("evidence", []):
                rows.append(
                    [
                        evidence.get("document_id", ""),
                        filenames.get(evidence.get("document_id"), ""),
                        evidence.get("page_number", ""),
                        evidence.get("block_id", ""),
                        evidence.get("table_id", ""),
                    ]
                )
        self._table(document, ["document_id", "文件名", "页码", "block_id", "table_id"], rows)

    def _history(self, document: DocxDocument, snapshot: dict[str, Any]) -> None:
        document.add_heading("审核历史", level=1)
        rows = []
        for matrix_item_id, records in snapshot["review_history"].items():
            for record in records:
                rows.append(
                    [
                        matrix_item_id,
                        record.get("previous_status", ""),
                        record.get("new_status", ""),
                        record.get("reviewer_id", ""),
                        record.get("review_comment", ""),
                        record.get("request_id", ""),
                        record.get("created_at", ""),
                    ]
                )
        self._table(
            document,
            [
                "matrix_item_id",
                "previous_status",
                "new_status",
                "reviewer_id",
                "review_comment",
                "request_id",
                "created_at",
            ],
            rows,
        )

    @staticmethod
    def _counts(items: list[dict[str, Any]], field: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in items:
            value = str(item.get(field, "UNKNOWN"))
            counts[value] = counts.get(value, 0) + 1
        return counts

    @staticmethod
    def _table(document: DocxDocument, headers: list[str], rows: list[list[Any]]) -> None:
        table = document.add_table(rows=1, cols=len(headers))
        table.style = "Table Grid"
        table.autofit = True
        for cell, value in zip(table.rows[0].cells, headers, strict=True):
            cell.text = str(value)
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            for run in cell.paragraphs[0].runs:
                run.bold = True
        for values in rows:
            cells = table.add_row().cells
            for cell, value in zip(cells, values, strict=True):
                cell.text = str(value if value is not None else "")
                cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
        document.add_paragraph()
