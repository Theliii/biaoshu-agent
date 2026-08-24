"""Lock-contention tests for the run-lease repository paths.

Concurrent workers share a single SQLite file, and SQLite serializes writers with a
database-level write lock, so every lease transition has to stay correct while losers
wait inside the driver's busy handler. These tests start all threads on a barrier so
the conditional UPDATEs genuinely overlap, then assert a single winner per transition,
a fenced stale worker, and no ``sqlite3.OperationalError`` escaping the lock wait.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict

from domain.document import (
    DocumentFileType,
    DocumentRecord,
    DocumentStatus,
    OcrTaskRecord,
    OcrTaskStatus,
    ParsedDocumentBlock,
    ParseErrorType,
    ParseTaskRecord,
    ParseTaskStatus,
    RequirementRunRecord,
    RequirementRunStatus,
    ScoringRunRecord,
    ScoringRunStatus,
)
from infrastructure import DocumentRepository
from infrastructure.document_repository import RUN_MAX_ATTEMPTS_DEFAULT, RunLeaseLostError
from infrastructure.migrations import SQLITE_BUSY_TIMEOUT_SECONDS

_WORKERS = 8
_PROJECT_ID = "project-001"
_DOCUMENT_ID = "doc-001"
_REQUIREMENT_OPERATION = "extract_requirements"
_SCORING_OPERATION = "score_requirements"
_KEY = "contended-key"
_FINGERPRINT = "fingerprint-contended"
_REQUIREMENT_RUN_ID = "reqrun-contended"
_SCORING_RUN_ID = "scorerun-contended"
_OCR_TASK_ID = "ocrtask-contended"
_EXPIRED_LEASE_SECONDS = 0


def _repository(tmp_path: Path) -> DocumentRepository:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    repository.insert_document_if_absent(
        DocumentRecord(
            document_id=_DOCUMENT_ID,
            project_id=_PROJECT_ID,
            filename="synthetic.pdf",
            mime_type="application/pdf",
            file_type=DocumentFileType.PDF,
            storage_path=str(tmp_path / "synthetic.pdf"),
            checksum=f"checksum-{_DOCUMENT_ID}",
            size_bytes=1,
            status=DocumentStatus.UPLOADED,
            page_count=1,
        )
    )
    return repository


def _seed_pending_requirement_run(repository: DocumentRepository) -> None:
    repository.insert_requirement_run_if_absent(
        RequirementRunRecord(
            run_id=_REQUIREMENT_RUN_ID,
            project_id=_PROJECT_ID,
            document_id=_DOCUMENT_ID,
            operation_name=_REQUIREMENT_OPERATION,
            idempotency_key=_KEY,
            request_fingerprint=_FINGERPRINT,
            status=RequirementRunStatus.PENDING,
        )
    )


def _seed_pending_scoring_run(repository: DocumentRepository) -> None:
    # Scoring runs reference a requirement run, so the parent row has to exist first.
    repository.insert_requirement_run_if_absent(
        RequirementRunRecord(
            run_id=_REQUIREMENT_RUN_ID,
            project_id=_PROJECT_ID,
            document_id=_DOCUMENT_ID,
            operation_name=_REQUIREMENT_OPERATION,
            idempotency_key="parent-key",
            request_fingerprint="fingerprint-parent",
            status=RequirementRunStatus.COMPLETED,
        )
    )
    repository.insert_scoring_run_if_absent(
        ScoringRunRecord(
            run_id=_SCORING_RUN_ID,
            project_id=_PROJECT_ID,
            document_id=_DOCUMENT_ID,
            requirement_run_id=_REQUIREMENT_RUN_ID,
            operation_name=_SCORING_OPERATION,
            idempotency_key=_KEY,
            request_fingerprint=_FINGERPRINT,
            status=ScoringRunStatus.PENDING,
        )
    )


def _ocr_execution_context_json() -> dict[str, object]:
    return {
        "project_id": _PROJECT_ID,
        "request_id": "request-ocr",
        "mode": "PUBLIC_DEMO",
        "data_level": "PUBLIC",
        "allowed_providers": ["DOCUMENT_PARSER", "OCR"],
        "network_egress_policy": "PUBLIC_AND_INTERNAL",
        "tracing_policy": "PUBLIC_ALLOWED",
        "export_approval_policy": "OPTIONAL",
        "retention_days": 7,
    }


def _seed_ocr_task(
    repository: DocumentRepository,
    *,
    status: OcrTaskStatus = OcrTaskStatus.PENDING,
    lease_owner: str | None = None,
    lease_expires_at: str | None = None,
    attempt_count: int = 0,
) -> None:
    repository.insert_parse_task_if_absent(
        ParseTaskRecord(
            task_id="parsetask-contended",
            document_id=_DOCUMENT_ID,
            project_id=_PROJECT_ID,
            status=ParseTaskStatus.FAILED,
            idempotency_key=_KEY,
            attempt_count=1,
            error_type=ParseErrorType.OCR_REQUIRED,
            error_message="ocr required",
            retryable=True,
        )
    )
    repository.insert_ocr_task_if_absent(
        OcrTaskRecord(
            task_id=_OCR_TASK_ID,
            document_id=_DOCUMENT_ID,
            project_id=_PROJECT_ID,
            source_parse_task_id="parsetask-contended",
            status=status,
            idempotency_key=_KEY,
            attempt_count=attempt_count,
            provider_name=None,
            provider_version=None,
            result_json=None,
            lease_owner=lease_owner,
            lease_expires_at=lease_expires_at,
            execution_context_json=_ocr_execution_context_json(),
        )
    )


class _LeaseRow(TypedDict):
    status: str
    lease_owner: str | None
    attempt_count: int
    result_json: str | None
    error_code: str | None


def _requirement_lease_row(repository: DocumentRepository) -> _LeaseRow:
    with repository._connect() as connection:
        row = connection.execute(
            """
            SELECT status, lease_owner, attempt_count, result_json, error_code
            FROM requirement_runs
            WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
            """,
            (_PROJECT_ID, _REQUIREMENT_OPERATION, _KEY),
        ).fetchone()
    assert row is not None
    return _lease_row_from_row(row)


def _scoring_lease_row(repository: DocumentRepository) -> _LeaseRow:
    with repository._connect() as connection:
        row = connection.execute(
            """
            SELECT status, lease_owner, attempt_count, result_json, error_code
            FROM scoring_runs
            WHERE project_id = ? AND operation_name = ? AND idempotency_key = ?
            """,
            (_PROJECT_ID, _SCORING_OPERATION, _KEY),
        ).fetchone()
    assert row is not None
    return _lease_row_from_row(row)


def _ocr_lease_row(repository: DocumentRepository) -> _LeaseRow:
    with repository._connect() as connection:
        row = connection.execute(
            """
            SELECT status, lease_owner, attempt_count, result_json, error_code
            FROM ocr_tasks
            WHERE project_id = ? AND task_id = ?
            """,
            (_PROJECT_ID, _OCR_TASK_ID),
        ).fetchone()
    assert row is not None
    return _lease_row_from_row(row)


def _lease_row_from_row(row: sqlite3.Row) -> _LeaseRow:
    return _LeaseRow(
        status=str(row["status"]),
        lease_owner=row["lease_owner"],
        attempt_count=int(row["attempt_count"]),
        result_json=row["result_json"],
        error_code=row["error_code"],
    )


def _result_payload(row: _LeaseRow) -> dict[str, object]:
    result_json = row["result_json"]
    assert result_json is not None
    payload = json.loads(result_json)
    assert isinstance(payload, dict)
    return payload


def _ocr_result_payload(row: _LeaseRow) -> dict[str, object]:
    return _result_payload(row)


def _race(
    worker: Callable[[int], object],
    *,
    count: int = _WORKERS,
) -> tuple[list[object], list[BaseException | None]]:
    """Run ``worker`` in ``count`` threads released together by a barrier."""
    barrier = threading.Barrier(count)
    results: list[object] = [None] * count
    errors: list[BaseException | None] = [None] * count

    def target(index: int) -> None:
        try:
            barrier.wait(timeout=10)
            results[index] = worker(index)
        except BaseException as exc:  # pragma: no cover - re-asserted by each test
            errors[index] = exc

    threads = [threading.Thread(target=target, args=(index,)) for index in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads)
    assert not any(isinstance(error, sqlite3.OperationalError) for error in errors)
    return results, errors


def _winner_index(results: list[object]) -> int:
    winners = [index for index, result in enumerate(results) if result is True]
    assert len(winners) == 1
    return winners[0]


def test_connection_applies_explicit_lock_wait_budget(tmp_path: Path) -> None:
    repository = _repository(tmp_path)

    with repository._connect() as connection:
        busy_timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]

    assert busy_timeout == int(SQLITE_BUSY_TIMEOUT_SECONDS * 1000)
    # Rollback-journal mode means writers exclude readers as well, which is why the
    # lock-wait budget above is the mechanism that absorbs contention.
    assert journal_mode == "delete"
    assert foreign_keys == 1


def test_concurrent_requirement_claim_has_single_winner(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_pending_requirement_run(repository)

    def claim(index: int) -> bool:
        return repository.claim_requirement_run(
            project_id=_PROJECT_ID,
            operation_name=_REQUIREMENT_OPERATION,
            idempotency_key=_KEY,
            request_fingerprint=_FINGERPRINT,
            lease_owner=f"owner-{index}",
        )

    results, errors = _race(claim)

    assert errors == [None] * _WORKERS
    winner = _winner_index(results)
    row = _requirement_lease_row(repository)
    assert row["status"] == RequirementRunStatus.RUNNING.value
    assert row["lease_owner"] == f"owner-{winner}"
    assert row["attempt_count"] == 1


def test_concurrent_requirement_takeover_of_expired_lease_has_single_winner(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    _seed_pending_requirement_run(repository)
    assert repository.claim_requirement_run(
        project_id=_PROJECT_ID,
        operation_name=_REQUIREMENT_OPERATION,
        idempotency_key=_KEY,
        request_fingerprint=_FINGERPRINT,
        lease_owner="owner-stale",
        lease_seconds=_EXPIRED_LEASE_SECONDS,
    )

    def takeover(index: int) -> bool:
        return repository.takeover_requirement_run(
            project_id=_PROJECT_ID,
            operation_name=_REQUIREMENT_OPERATION,
            idempotency_key=_KEY,
            request_fingerprint=_FINGERPRINT,
            lease_owner=f"owner-{index}",
            max_attempts=_WORKERS + 2,
        )

    results, errors = _race(takeover)

    assert errors == [None] * _WORKERS
    winner = _winner_index(results)
    row = _requirement_lease_row(repository)
    assert row["status"] == RequirementRunStatus.RUNNING.value
    assert row["lease_owner"] == f"owner-{winner}"
    assert row["attempt_count"] == 2


def test_concurrent_requirement_completion_writes_back_once(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_pending_requirement_run(repository)
    assert repository.claim_requirement_run(
        project_id=_PROJECT_ID,
        operation_name=_REQUIREMENT_OPERATION,
        idempotency_key=_KEY,
        request_fingerprint=_FINGERPRINT,
        lease_owner="owner-holder",
    )

    def complete(index: int) -> object:
        return repository.mark_requirement_run_completed(
            project_id=_PROJECT_ID,
            operation_name=_REQUIREMENT_OPERATION,
            idempotency_key=_KEY,
            request_fingerprint=_FINGERPRINT,
            result_json={"requirements": [], "worker": index},
            lease_owner="owner-holder",
        )

    results, errors = _race(complete)

    completed = [index for index, result in enumerate(results) if result is not None]
    assert len(completed) == 1
    assert all(
        isinstance(error, RunLeaseLostError)
        for index, error in enumerate(errors)
        if index != completed[0]
    )
    row = _requirement_lease_row(repository)
    assert row["status"] == RequirementRunStatus.COMPLETED.value
    assert row["lease_owner"] is None
    assert _result_payload(row)["worker"] == completed[0]


def test_stale_requirement_worker_cannot_overwrite_after_takeover(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_pending_requirement_run(repository)
    assert repository.claim_requirement_run(
        project_id=_PROJECT_ID,
        operation_name=_REQUIREMENT_OPERATION,
        idempotency_key=_KEY,
        request_fingerprint=_FINGERPRINT,
        lease_owner="owner-stale",
        lease_seconds=_EXPIRED_LEASE_SECONDS,
    )
    assert repository.takeover_requirement_run(
        project_id=_PROJECT_ID,
        operation_name=_REQUIREMENT_OPERATION,
        idempotency_key=_KEY,
        request_fingerprint=_FINGERPRINT,
        lease_owner="owner-fresh",
    )

    def finish(index: int) -> object:
        owner = "owner-stale" if index % 2 == 0 else "owner-fresh"
        return repository.mark_requirement_run_completed(
            project_id=_PROJECT_ID,
            operation_name=_REQUIREMENT_OPERATION,
            idempotency_key=_KEY,
            request_fingerprint=_FINGERPRINT,
            result_json={"requirements": [], "owner": owner},
            lease_owner=owner,
        )

    results, errors = _race(finish)

    completed = [index for index, result in enumerate(results) if result is not None]
    assert len(completed) == 1
    assert completed[0] % 2 == 1
    assert all(
        isinstance(error, RunLeaseLostError)
        for index, error in enumerate(errors)
        if index != completed[0]
    )
    row = _requirement_lease_row(repository)
    assert row["status"] == RequirementRunStatus.COMPLETED.value
    assert _result_payload(row)["owner"] == "owner-fresh"


def test_concurrent_requirement_exhausted_recovery_finalizes_once(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_pending_requirement_run(repository)
    assert repository.claim_requirement_run(
        project_id=_PROJECT_ID,
        operation_name=_REQUIREMENT_OPERATION,
        idempotency_key=_KEY,
        request_fingerprint=_FINGERPRINT,
        lease_owner="owner-stale",
        lease_seconds=_EXPIRED_LEASE_SECONDS,
    )

    def exhaust(index: int) -> bool:
        return repository.fail_requirement_run_after_exhausted_recovery(
            project_id=_PROJECT_ID,
            operation_name=_REQUIREMENT_OPERATION,
            idempotency_key=_KEY,
            request_fingerprint=_FINGERPRINT,
            error_code="requirement_recovery_exhausted",
            error_message=f"worker-{index}",
            max_attempts=1,
        )

    results, errors = _race(exhaust)

    assert errors == [None] * _WORKERS
    _winner_index(results)
    row = _requirement_lease_row(repository)
    assert row["status"] == RequirementRunStatus.FAILED.value
    assert row["lease_owner"] is None
    assert row["error_code"] == "requirement_recovery_exhausted"


def test_concurrent_scoring_claim_has_single_winner(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_pending_scoring_run(repository)

    def claim(index: int) -> bool:
        return repository.claim_scoring_run(
            project_id=_PROJECT_ID,
            operation_name=_SCORING_OPERATION,
            idempotency_key=_KEY,
            request_fingerprint=_FINGERPRINT,
            lease_owner=f"owner-{index}",
        )

    results, errors = _race(claim)

    assert errors == [None] * _WORKERS
    winner = _winner_index(results)
    row = _scoring_lease_row(repository)
    assert row["status"] == ScoringRunStatus.RUNNING.value
    assert row["lease_owner"] == f"owner-{winner}"
    assert row["attempt_count"] == 1


def test_concurrent_scoring_takeover_of_expired_lease_has_single_winner(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_pending_scoring_run(repository)
    assert repository.claim_scoring_run(
        project_id=_PROJECT_ID,
        operation_name=_SCORING_OPERATION,
        idempotency_key=_KEY,
        request_fingerprint=_FINGERPRINT,
        lease_owner="owner-stale",
        lease_seconds=_EXPIRED_LEASE_SECONDS,
    )

    def takeover(index: int) -> bool:
        return repository.takeover_scoring_run(
            project_id=_PROJECT_ID,
            operation_name=_SCORING_OPERATION,
            idempotency_key=_KEY,
            request_fingerprint=_FINGERPRINT,
            lease_owner=f"owner-{index}",
            max_attempts=_WORKERS + 2,
        )

    results, errors = _race(takeover)

    assert errors == [None] * _WORKERS
    winner = _winner_index(results)
    row = _scoring_lease_row(repository)
    assert row["status"] == ScoringRunStatus.RUNNING.value
    assert row["lease_owner"] == f"owner-{winner}"
    assert row["attempt_count"] == 2


def test_concurrent_ocr_claim_has_single_winner(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_ocr_task(repository)

    def claim(index: int) -> bool:
        return (
            repository.claim_ocr_task_running(
                project_id=_PROJECT_ID,
                task_id=_OCR_TASK_ID,
                lease_owner=f"owner-{index}",
            )
            is not None
        )

    results, errors = _race(claim)

    assert errors == [None] * _WORKERS
    winner = _winner_index(results)
    row = _ocr_lease_row(repository)
    assert row["status"] == OcrTaskStatus.RUNNING.value
    assert row["lease_owner"] == f"owner-{winner}"
    assert row["attempt_count"] == 1


def test_concurrent_ocr_takeover_of_expired_lease_has_single_winner(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_ocr_task(
        repository,
        status=OcrTaskStatus.RUNNING,
        lease_owner="owner-stale",
        lease_expires_at="2000-01-01 00:00:00",
        attempt_count=1,
    )

    def takeover(index: int) -> bool:
        return (
            repository.takeover_ocr_task_running(
                project_id=_PROJECT_ID,
                task_id=_OCR_TASK_ID,
                lease_owner=f"owner-{index}",
            )
            is not None
        )

    results, errors = _race(takeover)

    assert errors == [None] * _WORKERS
    winner = _winner_index(results)
    row = _ocr_lease_row(repository)
    assert row["status"] == OcrTaskStatus.RUNNING.value
    assert row["lease_owner"] == f"owner-{winner}"
    assert row["attempt_count"] == 2


def test_stale_ocr_worker_cannot_overwrite_after_takeover(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_ocr_task(
        repository,
        status=OcrTaskStatus.RUNNING,
        lease_owner="owner-stale",
        lease_expires_at="2000-01-01 00:00:00",
        attempt_count=1,
    )
    assert repository.takeover_ocr_task_running(
        project_id=_PROJECT_ID,
        task_id=_OCR_TASK_ID,
        lease_owner="owner-fresh",
    )

    def finish(index: int) -> object:
        owner = "owner-stale" if index % 2 == 0 else "owner-fresh"
        return repository.replace_ocr_result(
            project_id=_PROJECT_ID,
            task_id=_OCR_TASK_ID,
            document_id=_DOCUMENT_ID,
            page_count=1,
            provider_name="fake-ocr",
            provider_version="test-only",
            blocks=[
                ParsedDocumentBlock(
                    document_id=_DOCUMENT_ID,
                    page_number=1,
                    block_id=f"block-{owner}",
                    block_type="ocr_text",
                    text=owner,
                    bounding_box=None,
                    parser_name="fake-ocr",
                    parser_version="test-only",
                    metadata={"owner": owner},
                )
            ],
            tables=[],
            result_json={"pages": [{"page_number": 1, "text": owner}], "owner": owner},
            lease_owner=owner,
        )

    results, errors = _race(finish)

    completed = [index for index, result in enumerate(results) if result is not None]
    assert len(completed) == 1
    assert completed[0] % 2 == 1
    assert all(
        isinstance(error, RunLeaseLostError)
        for index, error in enumerate(errors)
        if index != completed[0]
    )
    row = _ocr_lease_row(repository)
    assert row["status"] == OcrTaskStatus.SUCCEEDED.value
    assert row["lease_owner"] is None
    assert _ocr_result_payload(row)["owner"] == "owner-fresh"


def test_concurrent_ocr_exhausted_recovery_finalizes_once(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_ocr_task(
        repository,
        status=OcrTaskStatus.RUNNING,
        lease_owner="owner-stale",
        lease_expires_at="2000-01-01 00:00:00",
        attempt_count=RUN_MAX_ATTEMPTS_DEFAULT,
    )

    def exhaust(index: int) -> bool:
        return repository.fail_ocr_task_after_exhausted_recovery(
            project_id=_PROJECT_ID,
            task_id=_OCR_TASK_ID,
            error_code="ocr_recovery_exhausted",
            error_message=f"worker-{index}",
            max_attempts=RUN_MAX_ATTEMPTS_DEFAULT,
        )

    results, errors = _race(exhaust)

    assert errors == [None] * _WORKERS
    _winner_index(results)
    row = _ocr_lease_row(repository)
    assert row["status"] == OcrTaskStatus.FAILED.value
    assert row["lease_owner"] is None
    assert row["error_code"] == "ocr_recovery_exhausted"


def test_stale_scoring_worker_cannot_overwrite_after_takeover(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_pending_scoring_run(repository)
    assert repository.claim_scoring_run(
        project_id=_PROJECT_ID,
        operation_name=_SCORING_OPERATION,
        idempotency_key=_KEY,
        request_fingerprint=_FINGERPRINT,
        lease_owner="owner-stale",
        lease_seconds=_EXPIRED_LEASE_SECONDS,
    )
    assert repository.takeover_scoring_run(
        project_id=_PROJECT_ID,
        operation_name=_SCORING_OPERATION,
        idempotency_key=_KEY,
        request_fingerprint=_FINGERPRINT,
        lease_owner="owner-fresh",
    )

    def finish(index: int) -> object:
        owner = "owner-stale" if index % 2 == 0 else "owner-fresh"
        return repository.mark_scoring_run_completed(
            project_id=_PROJECT_ID,
            operation_name=_SCORING_OPERATION,
            idempotency_key=_KEY,
            request_fingerprint=_FINGERPRINT,
            result_json={"scores": [], "owner": owner},
            lease_owner=owner,
        )

    results, errors = _race(finish)

    completed = [index for index, result in enumerate(results) if result is not None]
    assert len(completed) == 1
    assert completed[0] % 2 == 1
    assert all(
        isinstance(error, RunLeaseLostError)
        for index, error in enumerate(errors)
        if index != completed[0]
    )
    row = _scoring_lease_row(repository)
    assert row["status"] == ScoringRunStatus.COMPLETED.value
    assert _result_payload(row)["owner"] == "owner-fresh"


def test_concurrent_scoring_exhausted_recovery_finalizes_once(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_pending_scoring_run(repository)
    assert repository.claim_scoring_run(
        project_id=_PROJECT_ID,
        operation_name=_SCORING_OPERATION,
        idempotency_key=_KEY,
        request_fingerprint=_FINGERPRINT,
        lease_owner="owner-stale",
        lease_seconds=_EXPIRED_LEASE_SECONDS,
    )

    def exhaust(index: int) -> bool:
        return repository.fail_scoring_run_after_exhausted_recovery(
            project_id=_PROJECT_ID,
            operation_name=_SCORING_OPERATION,
            idempotency_key=_KEY,
            request_fingerprint=_FINGERPRINT,
            error_code="scoring_recovery_exhausted",
            error_message=f"worker-{index}",
            max_attempts=1,
        )

    results, errors = _race(exhaust)

    assert errors == [None] * _WORKERS
    _winner_index(results)
    row = _scoring_lease_row(repository)
    assert row["status"] == ScoringRunStatus.FAILED.value
    assert row["lease_owner"] is None
    assert row["error_code"] == "scoring_recovery_exhausted"


def test_mixed_write_load_does_not_surface_database_is_locked(tmp_path: Path) -> None:
    """Independent workers hammering the same file must not see ``database is locked``."""
    repository = _repository(tmp_path)

    def churn(index: int) -> bool:
        document_id = f"doc-load-{index}"
        repository.insert_document_if_absent(
            DocumentRecord(
                document_id=document_id,
                project_id=_PROJECT_ID,
                filename="synthetic.pdf",
                mime_type="application/pdf",
                file_type=DocumentFileType.PDF,
                storage_path=str(tmp_path / f"{document_id}.pdf"),
                checksum=f"checksum-{document_id}",
                size_bytes=1,
                status=DocumentStatus.UPLOADED,
                page_count=1,
            )
        )
        key = f"load-key-{index}"
        fingerprint = f"load-fingerprint-{index}"
        for round_index in range(5):
            repository.insert_requirement_run_if_absent(
                RequirementRunRecord(
                    run_id=f"reqrun-load-{index}-{round_index}",
                    project_id=_PROJECT_ID,
                    document_id=document_id,
                    operation_name=_REQUIREMENT_OPERATION,
                    idempotency_key=f"{key}-{round_index}",
                    request_fingerprint=fingerprint,
                    status=RequirementRunStatus.PENDING,
                )
            )
            assert repository.claim_requirement_run(
                project_id=_PROJECT_ID,
                operation_name=_REQUIREMENT_OPERATION,
                idempotency_key=f"{key}-{round_index}",
                request_fingerprint=fingerprint,
                lease_owner=f"owner-{index}",
            )
            repository.mark_requirement_run_completed(
                project_id=_PROJECT_ID,
                operation_name=_REQUIREMENT_OPERATION,
                idempotency_key=f"{key}-{round_index}",
                request_fingerprint=fingerprint,
                result_json={"requirements": [], "worker": index},
                lease_owner=f"owner-{index}",
            )
        return True

    results, errors = _race(churn)

    assert errors == [None] * _WORKERS
    assert results == [True] * _WORKERS
    for index in range(_WORKERS):
        run = repository.get_requirement_run(
            project_id=_PROJECT_ID,
            operation_name=_REQUIREMENT_OPERATION,
            idempotency_key=f"load-key-{index}-4",
        )
        assert run is not None
        assert run.status is RequirementRunStatus.COMPLETED
