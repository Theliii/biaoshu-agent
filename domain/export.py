"""Export domain values."""

from __future__ import annotations

from enum import StrEnum


class ExportType(StrEnum):
    PROJECT_JSON = "PROJECT_JSON"
    RESPONSE_MATRIX_XLSX = "RESPONSE_MATRIX_XLSX"
    REVIEW_REPORT_DOCX = "REVIEW_REPORT_DOCX"


class ExportMode(StrEnum):
    FINAL = "FINAL"
    DRAFT = "DRAFT"


class ExportRunStatus(StrEnum):
    PENDING = "PENDING"
    GENERATING = "GENERATING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"
