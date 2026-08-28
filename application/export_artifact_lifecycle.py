"""Local export artifact expiry, validation, and reconciliation."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from infrastructure import ArtifactStorageProvider, ExportRepository, StorageError


class ExportArtifactValidationError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ExportReconciliationSummary:
    checked: int = 0
    expired: int = 0
    missing: int = 0
    orphaned: int = 0
    hash_mismatch: int = 0
    cleaned: int = 0
    failed: int = 0

    def as_payload(self) -> dict[str, int]:
        return {
            "checked": self.checked,
            "expired": self.expired,
            "missing": self.missing,
            "orphaned": self.orphaned,
            "hash_mismatch": self.hash_mismatch,
            "cleaned": self.cleaned,
            "failed": self.failed,
        }


@dataclass(frozen=True, slots=True)
class ExportArtifactLifecycleService:
    repository: ExportRepository
    storage: ArtifactStorageProvider

    def validate_download(self, *, artifact_id: str, project_id: str) -> tuple[sqlite3.Row, bytes]:
        row = self.repository.get_artifact_with_run(
            artifact_id=artifact_id,
            project_id=project_id,
        )
        if row is None or row["run_project_id"] != project_id:
            raise ExportArtifactValidationError("EXPORT_ARTIFACT_NOT_FOUND")
        if row["run_status"] != "COMPLETED":
            raise ExportArtifactValidationError("EXPORT_ARTIFACT_NOT_AVAILABLE")
        if row["scan_status"] != "CLEAN":
            raise ExportArtifactValidationError("EXPORT_ARTIFACT_SCAN_REQUIRED")
        if self._is_expired(row["expires_at"]):
            self._expire(row)
            raise ExportArtifactValidationError("EXPORT_ARTIFACT_EXPIRED")
        storage_key = str(row["storage_key"])
        if not self._valid_project_key(project_id=project_id, storage_key=storage_key):
            self.repository.mark_invalid(
                export_run_id=row["export_run_id"],
                safe_error_code="EXPORT_ARTIFACT_PATH_INVALID",
            )
            raise ExportArtifactValidationError("EXPORT_ARTIFACT_NOT_FOUND")
        try:
            metadata = self.storage.stat(storage_key=storage_key)
            content = self.storage.open_download(storage_key=storage_key) if metadata else None
        except StorageError as exc:
            raise ExportArtifactValidationError("EXPORT_ARTIFACT_NOT_AVAILABLE") from exc
        if metadata is None or content is None:
            self.repository.mark_invalid(
                export_run_id=row["export_run_id"],
                safe_error_code="EXPORT_ARTIFACT_MISSING",
            )
            raise ExportArtifactValidationError("EXPORT_ARTIFACT_NOT_FOUND")
        if metadata.size_bytes != row["size_bytes"] or len(content) != row["size_bytes"]:
            self.repository.mark_invalid(
                export_run_id=row["export_run_id"],
                safe_error_code="EXPORT_ARTIFACT_SIZE_MISMATCH",
            )
            raise ExportArtifactValidationError("EXPORT_ARTIFACT_INVALID")
        if hashlib.sha256(content).hexdigest() != row["sha256"]:
            self.repository.mark_invalid(
                export_run_id=row["export_run_id"],
                safe_error_code="EXPORT_ARTIFACT_HASH_MISMATCH",
            )
            raise ExportArtifactValidationError("EXPORT_ARTIFACT_INVALID")
        return row, content

    def reconcile(self, *, project_id: str) -> ExportReconciliationSummary:
        rows = self.repository.list_artifacts(project_id=project_id)
        expected_keys: set[str] = set()
        checked = expired = missing = orphaned = hash_mismatch = cleaned = failed = 0
        for row in rows:
            checked += 1
            if row["run_project_id"] != project_id:
                failed += 1
                self.repository.mark_invalid(
                    export_run_id=row["export_run_id"],
                    safe_error_code="EXPORT_ARTIFACT_PROJECT_MISMATCH",
                )
                continue
            storage_key = str(row["storage_key"])
            if not self._valid_project_key(project_id=project_id, storage_key=storage_key):
                failed += 1
                self.repository.mark_invalid(
                    export_run_id=row["export_run_id"],
                    safe_error_code="EXPORT_ARTIFACT_PATH_INVALID",
                )
                continue
            expected_keys.add(storage_key)
            if self._is_expired(row["expires_at"]):
                expired += 1
                try:
                    self.storage.delete(storage_key=storage_key)
                    cleaned += 1
                except StorageError:
                    failed += 1
                self.repository.mark_expired(export_run_id=row["export_run_id"])
                continue
            try:
                metadata = self.storage.stat(storage_key=storage_key)
            except StorageError:
                failed += 1
                continue
            if metadata is None:
                missing += 1
                self.repository.mark_invalid(
                    export_run_id=row["export_run_id"],
                    safe_error_code="EXPORT_ARTIFACT_MISSING",
                )
                continue
            size_mismatch = metadata.size_bytes != row["size_bytes"]
            try:
                content = self.storage.open_download(storage_key=storage_key)
            except StorageError:
                failed += 1
                continue
            digest_mismatch = hashlib.sha256(content).hexdigest() != row["sha256"]
            if size_mismatch or digest_mismatch:
                hash_mismatch += 1
                self.repository.mark_invalid(
                    export_run_id=row["export_run_id"],
                    safe_error_code="EXPORT_ARTIFACT_HASH_MISMATCH",
                )

        try:
            actual_keys = self.storage.list_project_objects(project_id=project_id)
        except StorageError:
            actual_keys = ()
            failed += 1
        for storage_key in actual_keys:
            if storage_key not in expected_keys:
                orphaned += 1
                try:
                    self.storage.delete(storage_key=storage_key)
                    cleaned += 1
                except StorageError:
                    failed += 1
        return ExportReconciliationSummary(
            checked=checked,
            expired=expired,
            missing=missing,
            orphaned=orphaned,
            hash_mismatch=hash_mismatch,
            cleaned=cleaned,
            failed=failed,
        )

    def reconcile_all(self) -> ExportReconciliationSummary:
        totals = ExportReconciliationSummary()
        for project_id in self.repository.list_project_ids():
            summary = self.reconcile(project_id=project_id)
            totals = ExportReconciliationSummary(
                checked=totals.checked + summary.checked,
                expired=totals.expired + summary.expired,
                missing=totals.missing + summary.missing,
                orphaned=totals.orphaned + summary.orphaned,
                hash_mismatch=totals.hash_mismatch + summary.hash_mismatch,
                cleaned=totals.cleaned + summary.cleaned,
                failed=totals.failed + summary.failed,
            )
        return totals

    def _expire(self, row: sqlite3.Row) -> None:
        export_run_id = row["export_run_id"]
        storage_key = str(row["storage_key"])
        try:
            self.storage.delete(storage_key=storage_key)
        except StorageError:
            pass
        self.repository.mark_expired(export_run_id=export_run_id)

    @staticmethod
    def _valid_project_key(*, project_id: str, storage_key: str) -> bool:
        return storage_key.startswith(f"exports/{project_id}/") and ".." not in storage_key.split(
            "/"
        )

    @staticmethod
    def _is_expired(value: str | None) -> bool:
        if value is None:
            return False
        try:
            expires_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return True
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        return expires_at <= datetime.now(UTC)
