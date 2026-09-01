from __future__ import annotations

import json
import re
import socket
import sqlite3
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import TracebackType
from typing import Any, TypedDict, cast

import pytest

from agents import (
    RequirementAgentInput,
    RequirementAgentResult,
    RequirementParseError,
    RequirementParseErrorCode,
    RequirementType,
)
from application import (
    DataRetention,
    DeploymentScope,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RequirementExtractionService,
    RuntimeSecurityConfig,
)
from application.requirement_service import (
    REQUIREMENT_EXTRACTION_OPERATION,
    REQUIREMENT_RECOVERY_EXHAUSTED_ERROR_CODE,
    REQUIREMENT_RECOVERY_EXHAUSTED_MESSAGE,
)
from application.security_validation import (
    SecurityErrorCode,
    SecurityValidationError,
    SecurityViolation,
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
    DocumentRecord,
    DocumentStatus,
    ParsedDocumentBlock,
    RequirementRunRecord,
    RequirementRunStatus,
)
from infrastructure import DocumentRepository
from infrastructure.document_repository import RunLeaseLostError
from providers import (
    LLMProvider,
    LLMRequest,
    ProviderError,
    ProviderRegistry,
    ProviderTimeoutError,
)
from providers.fake import FakeLLMProvider
from providers.interfaces import LLMResponse


def _resolver(host: str, port: int | None) -> Sequence[str]:
    records = {"llm.svc.cluster.local": ("10.0.0.1",)}
    if host not in records:
        raise socket.gaierror(host)
    return records[host]


def _execution_context() -> ExecutionContext:
    return ExecutionContext(
        project_id="project-001",
        request_id="request-001",
        mode=DeploymentMode.PRIVATE,
        data_level=DataLevel.INTERNAL,
        allowed_providers=(ProviderKind.LLM,),
        network_egress_policy=NetworkEgressPolicy.INTERNAL_ONLY,
        tracing_policy=TracingPolicy.INTERNAL_ONLY,
        export_approval_policy=ExportApprovalPolicy.REQUIRED,
        retention_policy=RetentionPolicy(30),
    )


def _runtime_security_config() -> RuntimeSecurityConfig:
    return RuntimeSecurityConfig(
        mode=DeploymentMode.PRIVATE,
        providers=(
            ProviderEndpointConfig(
                kind=ProviderKind.LLM,
                name="provider-a",
                endpoint="https://llm.svc.cluster.local",
                deployment_scope=DeploymentScope.PRIVATE,
                data_retention=DataRetention.ENTERPRISE_CONTROLLED,
                telemetry_enabled=False,
            ),
        ),
        private_allowlist=NetworkAllowlist(
            allowed_domains=("svc.cluster.local",),
            allowed_cidrs=("10.0.0.0/8",),
        ),
        environment={},
    )


def _provider_registry(provider: LLMProvider) -> ProviderRegistry:
    return ProviderRegistry(public_llm=provider, private_llm=provider)


def _seed_requirement_document(
    repository: DocumentRepository,
    tmp_path: Path,
    *,
    document_id: str = "doc-001",
    project_id: str = "project-001",
) -> None:
    repository.insert_document_if_absent(
        DocumentRecord(
            document_id=document_id,
            project_id=project_id,
            filename="synthetic.pdf",
            mime_type="application/pdf",
            file_type=DocumentFileType.PDF,
            storage_path=str(tmp_path / "synthetic.pdf"),
            checksum=f"checksum-{document_id}",
            size_bytes=1,
            status=DocumentStatus.UPLOADED,
            page_count=1,
        )
    )


def _requirement_blocks(
    *,
    text: str = "投标人应提供三年质保。",
    document_id: str = "doc-001",
) -> tuple[ParsedDocumentBlock, ...]:
    return (
        ParsedDocumentBlock(
            document_id=document_id,
            page_number=1,
            block_id="block-001",
            block_type="text",
            text=text,
            parser_name="parser-a",
            parser_version="v1",
        ),
    )


def _requirement_response(*, model_name: str = "model-a") -> LLMResponse:
    return LLMResponse(
        model_name=model_name,
        content=json.dumps(
            {
                "requirements": [
                    {
                        "requirement_text": "投标人应提供三年质保",
                        "requirement_type": RequirementType.service.value,
                        "source_refs": [
                            {
                                "document_id": "doc-001",
                                "page_number": 1,
                                "block_id": "block-001",
                                "quote": "投标人应提供三年质保。",
                            }
                        ],
                        "confidence": 0.9,
                        "needs_review": False,
                    }
                ]
            },
            ensure_ascii=False,
        ),
        prompt_tokens=5,
        completion_tokens=7,
        total_tokens=12,
        latency_ms=3,
    )


def _seed_requirement_run(
    repository: DocumentRepository,
    *,
    document_id: str,
    project_id: str,
    idempotency_key: str,
    request_fingerprint: str,
    run_id: str,
    status: RequirementRunStatus = RequirementRunStatus.COMPLETED,
    result_json: dict[str, object] | None = None,
) -> RequirementRunRecord:
    return repository.insert_requirement_run_if_absent(
        RequirementRunRecord(
            run_id=run_id,
            project_id=project_id,
            document_id=document_id,
            operation_name="extract_requirements",
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            status=status,
            result_json=result_json
            or {
                "requirements": [],
                "validation_issues": [],
                "status": status.value,
                "error_code": None,
                "error_message": None,
                "run_metadata": {
                    "model_name": "model-a",
                    "prompt_version": "v1",
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "latency_ms": 0,
                },
            },
        )
    )


def _failing_connect_factory(repository: DocumentRepository) -> Callable[[], Any]:
    class _ConnectionProxy:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self._connection = connection

        def __enter__(self) -> _ConnectionProxy:
            self._connection.__enter__()
            return self

        def __exit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> bool | None:
            return self._connection.__exit__(exc_type, exc, tb)

        def execute(
            self,
            sql: str,
            params: Sequence[object] | dict[str, object] = (),
        ) -> sqlite3.Cursor:
            if "UPDATE documents" in sql:
                raise RuntimeError("boom")
            return self._connection.execute(sql, params)

    def _connect() -> _ConnectionProxy:
        connection = sqlite3.connect(repository.db_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return _ConnectionProxy(connection)

    return _connect


def _failing_requirement_node(
    exc: BaseException,
) -> Callable[..., dict[str, object]]:
    def _raise(*args: object, **kwargs: object) -> dict[str, object]:
        raise exc

    return _raise


def test_requirement_extraction_service_uses_parsed_blocks(tmp_path: Path) -> None:
    context = _execution_context()
    blocks = _requirement_blocks()
    provider = FakeLLMProvider(responses=[_requirement_response()])
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    service = RequirementExtractionService(
        document_repository=repository,
        provider_registry=_provider_registry(provider),
        runtime_security_config=_runtime_security_config(),
        dns_resolver=_resolver,
    )

    delta = service.extract_requirements(
        project_id="project-001",
        document_id="doc-001",
        execution_context=context,
        source_blocks=blocks,
        model_name="model-a",
        prompt_version="v1",
    )

    requirements = cast(list[dict[str, Any]], delta["requirements"])
    assert delta["status"] == "completed"
    assert delta["error_code"] is None
    assert cast(str, requirements[0]["requirement_id"]).startswith("req-")
    assert provider.requests[0].execution_context == context
    assert 'section_ids=["block-001"]' in provider.requests[0].user_prompt
    assert "block_id=block-001" in provider.requests[0].user_prompt


def test_requirement_extraction_service_creates_distinct_runs_for_distinct_idempotency_keys(
    tmp_path: Path,
) -> None:
    context = _execution_context()
    provider = FakeLLMProvider(responses=[_requirement_response(), _requirement_response()])
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    service = RequirementExtractionService(
        document_repository=repository,
        provider_registry=_provider_registry(provider),
        runtime_security_config=_runtime_security_config(),
        dns_resolver=_resolver,
    )

    first = service.extract_requirements(
        project_id="project-001",
        document_id="doc-001",
        execution_context=context,
        source_blocks=_requirement_blocks(),
        model_name="model-a",
        prompt_version="v1",
        idempotency_key="req-a",
    )
    second = service.extract_requirements(
        project_id="project-001",
        document_id="doc-001",
        execution_context=context,
        source_blocks=_requirement_blocks(),
        model_name="model-a",
        prompt_version="v1",
        idempotency_key="req-b",
    )

    first_run = repository.get_requirement_run(
        project_id="project-001",
        operation_name="extract_requirements",
        idempotency_key="req-a",
    )
    second_run = repository.get_requirement_run(
        project_id="project-001",
        operation_name="extract_requirements",
        idempotency_key="req-b",
    )

    assert first["status"] == "completed"
    assert second["status"] == "completed"
    assert first_run is not None
    assert second_run is not None
    assert first_run.request_fingerprint == second_run.request_fingerprint
    assert first_run.run_id != second_run.run_id
    assert len(provider.requests) == 2


def test_requirement_extraction_service_reuses_run_for_same_idempotency_key(
    tmp_path: Path,
) -> None:
    context = _execution_context()
    provider = FakeLLMProvider(responses=[_requirement_response()])
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    service = RequirementExtractionService(
        document_repository=repository,
        provider_registry=_provider_registry(provider),
        runtime_security_config=_runtime_security_config(),
        dns_resolver=_resolver,
    )

    first = service.extract_requirements(
        project_id="project-001",
        document_id="doc-001",
        execution_context=context,
        source_blocks=_requirement_blocks(),
        model_name="model-a",
        prompt_version="v1",
        idempotency_key="req-same",
    )
    first_run = repository.get_requirement_run(
        project_id="project-001",
        operation_name="extract_requirements",
        idempotency_key="req-same",
    )
    second = service.extract_requirements(
        project_id="project-001",
        document_id="doc-001",
        execution_context=context,
        source_blocks=_requirement_blocks(),
        model_name="model-a",
        prompt_version="v1",
        idempotency_key="req-same",
    )
    second_run = repository.get_requirement_run(
        project_id="project-001",
        operation_name="extract_requirements",
        idempotency_key="req-same",
    )

    assert first["status"] == "completed"
    assert second["status"] == "completed"
    assert first == second
    assert first_run is not None
    assert second_run is not None
    assert first_run.run_id == second_run.run_id
    assert len(provider.requests) == 1


def test_requirement_extraction_service_rejects_same_key_with_different_fingerprint(
    tmp_path: Path,
) -> None:
    context = _execution_context()
    provider = FakeLLMProvider(responses=[_requirement_response()])
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    service = RequirementExtractionService(
        document_repository=repository,
        provider_registry=_provider_registry(provider),
        runtime_security_config=_runtime_security_config(),
        dns_resolver=_resolver,
    )

    service.extract_requirements(
        project_id="project-001",
        document_id="doc-001",
        execution_context=context,
        source_blocks=_requirement_blocks(text="投标人应提供三年质保。"),
        model_name="model-a",
        prompt_version="v1",
        idempotency_key="req-conflict",
    )

    with pytest.raises(
        ValueError,
        match="idempotency_key was already used for a different requirement extraction request",
    ):
        service.extract_requirements(
            project_id="project-001",
            document_id="doc-001",
            execution_context=context,
            source_blocks=_requirement_blocks(text="投标人应提供五年质保。"),
            model_name="model-a",
            prompt_version="v1",
            idempotency_key="req-conflict",
        )

    assert len(provider.requests) == 1


def test_requirement_extraction_service_only_calls_provider_once_for_concurrent_same_key(
    tmp_path: Path,
) -> None:
    context = _execution_context()
    release_provider = threading.Event()
    provider_started = threading.Event()
    provider_calls = 0
    provider_calls_lock = threading.Lock()

    class BlockingLLMProvider:
        provider_name = "blocking-llm"

        def __init__(self, delegate: FakeLLMProvider) -> None:
            self._delegate = delegate

        def generate(self, request: LLMRequest) -> LLMResponse:
            nonlocal provider_calls
            with provider_calls_lock:
                provider_calls += 1
            provider_started.set()
            if not release_provider.wait(timeout=1):
                raise TimeoutError("provider release was not signaled")
            return self._delegate.generate(request)

    delegate = FakeLLMProvider(responses=[_requirement_response()])
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    service = RequirementExtractionService(
        document_repository=repository,
        provider_registry=_provider_registry(BlockingLLMProvider(delegate)),
        runtime_security_config=_runtime_security_config(),
        dns_resolver=_resolver,
    )

    results: list[dict[str, object] | None] = [None, None]
    errors: list[BaseException | None] = [None, None]
    second_started = threading.Event()

    def invoke(index: int) -> None:
        try:
            if index == 1:
                second_started.set()
            results[index] = service.extract_requirements(
                project_id="project-001",
                document_id="doc-001",
                execution_context=context,
                source_blocks=_requirement_blocks(),
                model_name="model-a",
                prompt_version="v1",
                idempotency_key="req-concurrent",
            )
        except BaseException as exc:  # pragma: no cover - propagated to assertions below
            errors[index] = exc

    first = threading.Thread(target=invoke, args=(0,))
    second = threading.Thread(target=invoke, args=(1,))
    first.start()
    assert provider_started.wait(timeout=1)
    second.start()
    assert second_started.wait(timeout=1)
    running_run = repository.get_requirement_run(
        project_id="project-001",
        operation_name="extract_requirements",
        idempotency_key="req-concurrent",
    )
    assert running_run is not None
    assert running_run.status.value == "running"
    release_provider.set()
    first.join(timeout=1)
    second.join(timeout=1)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == [None, None]
    assert results[0] is not None
    assert results[1] is not None
    assert results[0]["status"] == "completed"
    assert results[1]["status"] == "completed"
    assert provider_calls == 1
    assert len(delegate.requests) == 1


def test_requirement_extraction_stays_single_provider_call_under_write_lock_contention(
    tmp_path: Path,
) -> None:
    """Same-key callers plus background writers must not break single-flight extraction.

    The extra threads keep SQLite's database-level write lock busy while the callers
    race on the claim UPDATE, so this covers the case where losers wait inside the
    driver's busy handler instead of failing with ``database is locked``.
    """

    callers = 6
    loaders = 4
    context = _execution_context()
    provider_calls = 0
    provider_calls_lock = threading.Lock()

    class CountingLLMProvider:
        provider_name = "counting-llm"

        def generate(self, request: LLMRequest) -> LLMResponse:
            nonlocal provider_calls
            with provider_calls_lock:
                provider_calls += 1
            return _requirement_response()

    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    service = RequirementExtractionService(
        document_repository=repository,
        provider_registry=_provider_registry(CountingLLMProvider()),
        runtime_security_config=_runtime_security_config(),
        dns_resolver=_resolver,
    )

    barrier = threading.Barrier(callers + loaders)
    results: list[dict[str, object] | None] = [None] * callers
    errors: list[BaseException | None] = [None] * (callers + loaders)

    def call(index: int) -> None:
        try:
            barrier.wait(timeout=10)
            results[index] = service.extract_requirements(
                project_id="project-001",
                document_id="doc-001",
                execution_context=context,
                source_blocks=_requirement_blocks(),
                model_name="model-a",
                prompt_version="v1",
                idempotency_key="req-lock-contention",
            )
        except BaseException as exc:  # pragma: no cover - propagated to assertions below
            errors[index] = exc

    def load(index: int) -> None:
        try:
            barrier.wait(timeout=10)
            for round_index in range(5):
                key = f"load-key-{index}-{round_index}"
                fingerprint = f"load-fingerprint-{index}-{round_index}"
                owner = f"load-owner-{index}"
                _seed_requirement_run(
                    repository,
                    document_id="doc-001",
                    project_id="project-001",
                    idempotency_key=key,
                    request_fingerprint=fingerprint,
                    run_id=f"load-run-{index}-{round_index}",
                    status=RequirementRunStatus.PENDING,
                )
                assert repository.claim_requirement_run(
                    project_id="project-001",
                    operation_name=REQUIREMENT_EXTRACTION_OPERATION,
                    idempotency_key=key,
                    request_fingerprint=fingerprint,
                    lease_owner=owner,
                )
                repository.mark_requirement_run_completed(
                    project_id="project-001",
                    operation_name=REQUIREMENT_EXTRACTION_OPERATION,
                    idempotency_key=key,
                    request_fingerprint=fingerprint,
                    result_json={"requirements": [], "worker": index},
                    lease_owner=owner,
                )
        except BaseException as exc:  # pragma: no cover - propagated to assertions below
            errors[callers + index] = exc

    threads = [threading.Thread(target=call, args=(index,)) for index in range(callers)]
    threads.extend(threading.Thread(target=load, args=(index,)) for index in range(loaders))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert all(not thread.is_alive() for thread in threads)
    assert not any(isinstance(error, sqlite3.OperationalError) for error in errors)
    assert errors == [None] * (callers + loaders)
    assert provider_calls == 1
    assert all(result is not None for result in results)
    assert all(cast(dict[str, object], result)["status"] == "completed" for result in results)
    serialized = {json.dumps(result, ensure_ascii=False, sort_keys=True) for result in results}
    assert len(serialized) == 1

    stored = repository.get_requirement_run(
        project_id="project-001",
        operation_name=REQUIREMENT_EXTRACTION_OPERATION,
        idempotency_key="req-lock-contention",
    )
    assert stored is not None
    assert stored.status is RequirementRunStatus.COMPLETED


def test_delete_document_removes_requirement_runs_and_keeps_other_documents(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "db.sqlite3"
    repository = DocumentRepository(db_path)
    _seed_requirement_document(repository, tmp_path, document_id="doc-001")
    _seed_requirement_document(repository, tmp_path, document_id="doc-002")
    _seed_requirement_run(
        repository,
        document_id="doc-001",
        project_id="project-001",
        idempotency_key="req-a",
        request_fingerprint="fingerprint-a",
        run_id="reqrun-a",
    )
    _seed_requirement_run(
        repository,
        document_id="doc-002",
        project_id="project-001",
        idempotency_key="req-b",
        request_fingerprint="fingerprint-b",
        run_id="reqrun-b",
    )
    with sqlite3.connect(db_path) as connection:
        for suffix, document_id in (("a", "doc-001"), ("b", "doc-002")):
            connection.execute(
                """
                INSERT INTO analysis_runs(
                    run_id,
                    document_id,
                    project_id,
                    operation_name,
                    idempotency_key,
                    request_fingerprint,
                    status,
                    stages_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"analysis-{suffix}",
                    document_id,
                    "project-001",
                    "run_project_analysis",
                    f"analysis-{suffix}:key",
                    f"analysis-{suffix}:fingerprint",
                    "completed",
                    json.dumps(
                        [
                            {
                                "stage": "REQUIREMENT_EXTRACTION",
                                "status": "SUCCEEDED",
                                "requirement_run_id": f"reqrun-{suffix}",
                            }
                        ],
                        sort_keys=True,
                    ),
                ),
            )

    deleted = repository.delete_document(project_id="project-001", document_id="doc-001")

    assert deleted is not None
    assert repository.get_document(project_id="project-001", document_id="doc-001") is None
    assert (
        repository.get_requirement_run(
            project_id="project-001",
            operation_name="extract_requirements",
            idempotency_key="req-a",
        )
        is None
    )
    assert (
        repository.get_requirement_run(
            project_id="project-001",
            operation_name="extract_requirements",
            idempotency_key="req-b",
        )
        is not None
    )
    with sqlite3.connect(db_path) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM analysis_runs WHERE run_id = ?", ("analysis-a",)
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM analysis_runs WHERE run_id = ?", ("analysis-b",)
            ).fetchone()[0]
            == 1
        )
    assert repository.get_document(project_id="project-001", document_id="doc-002") is not None


def test_delete_document_rolls_back_requirement_run_cleanup_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path, document_id="doc-001")
    _seed_requirement_run(
        repository,
        document_id="doc-001",
        project_id="project-001",
        idempotency_key="req-a",
        request_fingerprint="fingerprint-a",
        run_id="reqrun-a",
    )
    monkeypatch.setattr(repository, "_connect", _failing_connect_factory(repository))

    with pytest.raises(RuntimeError, match="boom"):
        repository.delete_document(project_id="project-001", document_id="doc-001")

    existing = repository.get_document(project_id="project-001", document_id="doc-001")
    requirement_run = repository.get_requirement_run(
        project_id="project-001",
        operation_name="extract_requirements",
        idempotency_key="req-a",
    )

    assert existing is not None
    assert existing.status is DocumentStatus.UPLOADED
    assert requirement_run is not None
    assert requirement_run.result_json is not None


def test_requirement_extraction_service_replays_failed_result(tmp_path: Path) -> None:
    class FailingRequirementAgent:
        def extract(self, agent_input: RequirementAgentInput) -> RequirementAgentResult:
            raise RuntimeError("boom")

    context = _execution_context()
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    service = RequirementExtractionService(
        document_repository=repository,
        provider_registry=_provider_registry(FakeLLMProvider(responses=[])),
        runtime_security_config=_runtime_security_config(),
        dns_resolver=_resolver,
        requirement_agent=FailingRequirementAgent(),
    )

    with pytest.raises(RuntimeError, match="boom"):
        service.extract_requirements(
            project_id="project-001",
            document_id="doc-001",
            execution_context=context,
            source_blocks=_requirement_blocks(),
            model_name="model-a",
            prompt_version="v1",
            idempotency_key="req-fail",
        )

    failed_run = repository.get_requirement_run(
        project_id="project-001",
        operation_name="extract_requirements",
        idempotency_key="req-fail",
    )
    assert failed_run is not None
    assert failed_run.status.value == "failed"
    assert failed_run.error_code == "requirement_extraction_failed"
    assert failed_run.error_message == "Requirement extraction failed."
    assert failed_run.result_json is not None
    failed_result = cast(dict[str, Any], failed_run.result_json)
    failed_metadata = cast(dict[str, Any], failed_result["run_metadata"])
    assert failed_result["status"] == "failed"
    assert failed_result["error_code"] == "requirement_extraction_failed"
    assert failed_result["error_message"] == "Requirement extraction failed."
    assert failed_metadata["model_name"] == "model-a"
    assert "boom" not in json.dumps(failed_result, ensure_ascii=False)

    replay = service.extract_requirements(
        project_id="project-001",
        document_id="doc-001",
        execution_context=context,
        source_blocks=_requirement_blocks(),
        model_name="model-a",
        prompt_version="v1",
        idempotency_key="req-fail",
    )

    replay_result = cast(dict[str, Any], replay)
    replay_metadata = cast(dict[str, Any], replay_result["run_metadata"])
    assert replay_result["status"] == "failed"
    assert replay_result["error_code"] == "requirement_extraction_failed"
    assert replay_result["error_message"] == "Requirement extraction failed."
    assert replay_metadata["model_name"] == "model-a"


@pytest.mark.parametrize(
    ("exc", "expected_code", "expected_message"),
    [
        (
            ProviderTimeoutError("slow"),
            "provider_timeout",
            "Requirement extraction timed out.",
        ),
        (
            ProviderError("down"),
            "provider_unavailable",
            "Requirement extraction provider is unavailable.",
        ),
        (
            RequirementParseError(
                RequirementParseErrorCode.INVALID_JSON,
                "response was not valid JSON",
            ),
            "invalid_json",
            "Requirement extraction response was invalid JSON.",
        ),
        (
            RequirementParseError(
                RequirementParseErrorCode.INVALID_SCHEMA,
                "schema validation failed",
            ),
            "invalid_schema",
            "Requirement extraction response failed schema validation.",
        ),
        (
            RequirementParseError(
                RequirementParseErrorCode.INVALID_SOURCE_REF,
                "source ref mismatch",
            ),
            "invalid_source_reference",
            "Requirement extraction response contained invalid source references.",
        ),
        (
            SecurityValidationError(
                (
                    SecurityViolation(
                        code=SecurityErrorCode.PUBLIC_PROVIDER_IN_PRIVATE,
                        message="public provider blocked in private mode",
                    ),
                )
            ),
            "policy_denied",
            "Requirement extraction was denied by policy.",
        ),
        (
            RuntimeError("boom"),
            "requirement_extraction_failed",
            "Requirement extraction failed.",
        ),
    ],
)
def test_requirement_extraction_service_maps_failure_payloads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc: BaseException,
    expected_code: str,
    expected_message: str,
) -> None:
    context = _execution_context()
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    service = RequirementExtractionService(
        document_repository=repository,
        provider_registry=_provider_registry(FakeLLMProvider(responses=[])),
        runtime_security_config=_runtime_security_config(),
        dns_resolver=_resolver,
    )
    monkeypatch.setattr(
        "workflow.extract_requirement_node",
        _failing_requirement_node(exc),
    )

    with pytest.raises(type(exc), match=re.escape(str(exc))):
        service.extract_requirements(
            project_id="project-001",
            document_id="doc-001",
            execution_context=context,
            source_blocks=_requirement_blocks(),
            model_name="model-a",
            prompt_version="v1",
            idempotency_key=f"req-{expected_code}",
        )

    failed_run = repository.get_requirement_run(
        project_id="project-001",
        operation_name="extract_requirements",
        idempotency_key=f"req-{expected_code}",
    )
    assert failed_run is not None
    assert failed_run.status.value == "failed"
    assert failed_run.error_code == expected_code
    assert failed_run.error_message == expected_message
    assert failed_run.result_json is not None
    failed_result = cast(dict[str, Any], failed_run.result_json)
    assert failed_result["status"] == "failed"
    assert failed_result["error_code"] == expected_code
    assert failed_result["error_message"] == expected_message
    assert str(exc) not in json.dumps(failed_result, ensure_ascii=False)


_REQ_LEASE_KEY = "req-lease-key"
_REQ_LEASE_FINGERPRINT = "req-lease-fingerprint"
_REQ_LEASE_RUN_ID = "reqrun-lease"


class _FirstCallBlockingLLMProvider:
    """Blocks only its first call so a second worker can finish while the first hangs."""

    def __init__(
        self,
        *,
        response: LLMResponse,
        started: threading.Event,
        release: threading.Event,
    ) -> None:
        self._response = response
        self._started = started
        self._release = release
        self._lock = threading.Lock()
        self.requests: list[LLMRequest] = []

    @property
    def provider_name(self) -> str:
        return "first-call-blocking-llm"

    def generate(self, request: LLMRequest) -> LLMResponse:
        with self._lock:
            self.requests.append(request)
            is_first_call = len(self.requests) == 1
        if is_first_call:
            self._started.set()
            assert self._release.wait(5), "provider release event was not set"
        return self._response


def _recovery_requirement_service(
    repository: DocumentRepository,
    provider: LLMProvider,
    *,
    lease_seconds: int,
    max_attempts: int,
) -> RequirementExtractionService:
    return RequirementExtractionService(
        document_repository=repository,
        provider_registry=_provider_registry(provider),
        runtime_security_config=_runtime_security_config(),
        dns_resolver=_resolver,
        lease_seconds=lease_seconds,
        max_attempts=max_attempts,
    )


def _seed_pending_requirement_run(
    repository: DocumentRepository,
    *,
    project_id: str = "project-001",
    document_id: str = "doc-001",
) -> None:
    repository.insert_requirement_run_if_absent(
        RequirementRunRecord(
            run_id=_REQ_LEASE_RUN_ID,
            project_id=project_id,
            document_id=document_id,
            operation_name=REQUIREMENT_EXTRACTION_OPERATION,
            idempotency_key=_REQ_LEASE_KEY,
            request_fingerprint=_REQ_LEASE_FINGERPRINT,
            status=RequirementRunStatus.PENDING,
        )
    )


class _RequirementLeaseKeys(TypedDict):
    """Idempotency coordinates shared by every lease call in these tests."""

    project_id: str
    operation_name: str
    idempotency_key: str
    request_fingerprint: str


def _requirement_lease_keys(*, project_id: str = "project-001") -> _RequirementLeaseKeys:
    return {
        "project_id": project_id,
        "operation_name": REQUIREMENT_EXTRACTION_OPERATION,
        "idempotency_key": _REQ_LEASE_KEY,
        "request_fingerprint": _REQ_LEASE_FINGERPRINT,
    }


def _requirement_lease_row(
    repository: DocumentRepository,
) -> tuple[str, str | None, str | None, int]:
    with sqlite3.connect(repository.db_path) as connection:
        row = connection.execute(
            """
            SELECT status, lease_owner, lease_expires_at, attempt_count
            FROM requirement_runs
            WHERE idempotency_key = ?
            """,
            (_REQ_LEASE_KEY,),
        ).fetchone()
    assert row is not None
    return (str(row[0]), row[1], row[2], int(row[3]))


def _requirement_lease_result_json(
    *,
    status: RequirementRunStatus = RequirementRunStatus.COMPLETED,
    error_code: str | None = None,
    error_message: str | None = None,
) -> dict[str, object]:
    return {
        "requirements": [],
        "validation_issues": [],
        "status": status.value,
        "error_code": error_code,
        "error_message": error_message,
        "run_metadata": {
            "model_name": "model-a",
            "prompt_version": "v1",
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "latency_ms": 0,
        },
    }


def _stored_requirement_lease_run(
    repository: DocumentRepository,
) -> RequirementRunRecord | None:
    return repository.get_requirement_run(
        project_id="project-001",
        operation_name=REQUIREMENT_EXTRACTION_OPERATION,
        idempotency_key=_REQ_LEASE_KEY,
    )


def _set_requirement_document_status(
    repository: DocumentRepository,
    status: DocumentStatus,
) -> None:
    with sqlite3.connect(repository.db_path) as connection:
        connection.execute(
            "UPDATE documents SET status = ? WHERE document_id = ?",
            (status.value, "doc-001"),
        )


def _extract_lease_requirements(
    service: RequirementExtractionService,
) -> dict[str, object]:
    return service.extract_requirements(
        project_id="project-001",
        document_id="doc-001",
        execution_context=_execution_context(),
        source_blocks=_requirement_blocks(),
        model_name="model-a",
        prompt_version="v1",
        idempotency_key="req-lease-service",
        max_retries=0,
    )


def test_running_requirement_lease_is_not_taken_over_before_expiry(tmp_path: Path) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    _seed_pending_requirement_run(repository)

    assert repository.claim_requirement_run(
        **_requirement_lease_keys(),
        lease_owner="worker-a",
        lease_seconds=300,
    )
    assert not repository.takeover_requirement_run(
        **_requirement_lease_keys(),
        lease_owner="worker-b",
        lease_seconds=300,
        max_attempts=3,
    )
    assert not repository.fail_requirement_run_after_exhausted_recovery(
        **_requirement_lease_keys(),
        error_code=REQUIREMENT_RECOVERY_EXHAUSTED_ERROR_CODE,
        error_message="unused",
        max_attempts=1,
    )

    status, owner, expires_at, attempts = _requirement_lease_row(repository)
    assert status == RequirementRunStatus.RUNNING.value
    assert owner == "worker-a"
    assert expires_at is not None
    assert attempts == 1


def test_expired_requirement_lease_is_taken_over_by_exactly_one_worker(tmp_path: Path) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    _seed_pending_requirement_run(repository)
    assert repository.claim_requirement_run(
        **_requirement_lease_keys(),
        lease_owner="worker-a",
        lease_seconds=0,
    )
    contenders = ["worker-b", "worker-c", "worker-d", "worker-e"]

    def _takeover(owner: str) -> bool:
        return repository.takeover_requirement_run(
            **_requirement_lease_keys(),
            lease_owner=owner,
            lease_seconds=300,
            max_attempts=3,
        )

    with ThreadPoolExecutor(max_workers=len(contenders)) as executor:
        results = list(executor.map(_takeover, contenders))

    assert results.count(True) == 1
    status, owner, expires_at, attempts = _requirement_lease_row(repository)
    assert status == RequirementRunStatus.RUNNING.value
    assert owner in contenders
    assert expires_at is not None
    assert attempts == 2


def test_stale_requirement_worker_cannot_overwrite_after_takeover(tmp_path: Path) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    _seed_pending_requirement_run(repository)
    assert repository.claim_requirement_run(
        **_requirement_lease_keys(),
        lease_owner="worker-a",
        lease_seconds=0,
    )
    assert repository.takeover_requirement_run(
        **_requirement_lease_keys(),
        lease_owner="worker-b",
        lease_seconds=300,
        max_attempts=3,
    )

    with pytest.raises(RunLeaseLostError):
        repository.mark_requirement_run_completed(
            **_requirement_lease_keys(),
            result_json=_requirement_lease_result_json(),
            lease_owner="worker-a",
        )
    with pytest.raises(RunLeaseLostError):
        repository.mark_requirement_run_failed(
            **_requirement_lease_keys(),
            error_code="stale_worker",
            error_message="stale worker must not win",
            lease_owner="worker-a",
        )

    status, owner, expires_at, attempts = _requirement_lease_row(repository)
    assert (status, owner, attempts) == (RequirementRunStatus.RUNNING.value, "worker-b", 2)
    assert expires_at is not None
    stored = _stored_requirement_lease_run(repository)
    assert stored is not None
    assert stored.result_json is None
    assert stored.error_code is None


def test_requirement_run_replays_stable_result_after_takeover(tmp_path: Path) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    _seed_pending_requirement_run(repository)
    assert repository.claim_requirement_run(
        **_requirement_lease_keys(),
        lease_owner="worker-a",
        lease_seconds=0,
    )
    assert repository.takeover_requirement_run(
        **_requirement_lease_keys(),
        lease_owner="worker-b",
        lease_seconds=300,
        max_attempts=3,
    )
    payload = _requirement_lease_result_json()

    completed = repository.mark_requirement_run_completed(
        **_requirement_lease_keys(),
        result_json=payload,
        lease_owner="worker-b",
    )

    assert completed.status is RequirementRunStatus.COMPLETED
    status, owner, expires_at, attempts = _requirement_lease_row(repository)
    assert status == RequirementRunStatus.COMPLETED.value
    assert owner is None
    assert expires_at is None
    assert attempts == 2
    first_replay = _stored_requirement_lease_run(repository)
    second_replay = _stored_requirement_lease_run(repository)
    assert first_replay is not None
    assert second_replay is not None
    assert first_replay.result_json == payload
    assert second_replay.result_json == payload


def test_exhausted_requirement_recovery_fails_once_and_replays(tmp_path: Path) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    _seed_pending_requirement_run(repository)
    assert repository.claim_requirement_run(
        **_requirement_lease_keys(),
        lease_owner="worker-a",
        lease_seconds=0,
    )
    failure_payload = _requirement_lease_result_json(
        status=RequirementRunStatus.FAILED,
        error_code=REQUIREMENT_RECOVERY_EXHAUSTED_ERROR_CODE,
        error_message=REQUIREMENT_RECOVERY_EXHAUSTED_MESSAGE,
    )

    assert repository.fail_requirement_run_after_exhausted_recovery(
        **_requirement_lease_keys(),
        error_code=REQUIREMENT_RECOVERY_EXHAUSTED_ERROR_CODE,
        error_message=REQUIREMENT_RECOVERY_EXHAUSTED_MESSAGE,
        result_json=failure_payload,
        max_attempts=1,
    )
    assert not repository.fail_requirement_run_after_exhausted_recovery(
        **_requirement_lease_keys(),
        error_code=REQUIREMENT_RECOVERY_EXHAUSTED_ERROR_CODE,
        error_message=REQUIREMENT_RECOVERY_EXHAUSTED_MESSAGE,
        result_json=failure_payload,
        max_attempts=1,
    )

    status, owner, expires_at, attempts = _requirement_lease_row(repository)
    assert status == RequirementRunStatus.FAILED.value
    assert owner is None
    assert expires_at is None
    assert attempts == 1
    stored = _stored_requirement_lease_run(repository)
    assert stored is not None
    assert stored.error_code == REQUIREMENT_RECOVERY_EXHAUSTED_ERROR_CODE
    assert stored.error_message == REQUIREMENT_RECOVERY_EXHAUSTED_MESSAGE
    assert stored.result_json == failure_payload


def test_requirement_lease_keeps_project_and_soft_delete_semantics(tmp_path: Path) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    _seed_pending_requirement_run(repository)
    assert repository.claim_requirement_run(
        **_requirement_lease_keys(),
        lease_owner="worker-a",
        lease_seconds=0,
    )

    assert not repository.takeover_requirement_run(
        **_requirement_lease_keys(project_id="project-002"),
        lease_owner="worker-b",
        lease_seconds=300,
        max_attempts=3,
    )

    _set_requirement_document_status(repository, DocumentStatus.DELETED)
    assert repository.takeover_requirement_run(
        **_requirement_lease_keys(),
        lease_owner="worker-b",
        lease_seconds=0,
        max_attempts=3,
    )
    assert (
        repository.get_requirement_run_by_run_id(
            project_id="project-001",
            run_id=_REQ_LEASE_RUN_ID,
        )
        is None
    )
    assert _stored_requirement_lease_run(repository) is not None
    assert repository.delete_document(project_id="project-001", document_id="doc-001") is None

    _set_requirement_document_status(repository, DocumentStatus.PARSED)
    assert repository.delete_document(project_id="project-001", document_id="doc-001") is not None
    assert _stored_requirement_lease_run(repository) is None
    assert not repository.takeover_requirement_run(
        **_requirement_lease_keys(),
        lease_owner="worker-c",
        lease_seconds=300,
        max_attempts=3,
    )


def test_requirement_service_recovers_expired_lease_and_fences_stale_worker(
    tmp_path: Path,
) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    started = threading.Event()
    release = threading.Event()
    provider = _FirstCallBlockingLLMProvider(
        response=_requirement_response(),
        started=started,
        release=release,
    )
    service = _recovery_requirement_service(
        repository,
        provider,
        lease_seconds=0,
        max_attempts=3,
    )

    with ThreadPoolExecutor(max_workers=1) as executor:
        stale = executor.submit(_extract_lease_requirements, service)
        assert started.wait(5), "stale worker never reached the provider call"
        recovered = _extract_lease_requirements(service)
        release.set()
        with pytest.raises(RunLeaseLostError):
            stale.result(timeout=5)

    assert recovered["status"] == RequirementRunStatus.COMPLETED.value
    assert recovered["error_code"] is None
    assert len(provider.requests) == 2
    assert _extract_lease_requirements(service) == recovered
    assert len(provider.requests) == 2


def test_requirement_service_fails_stably_when_recovery_attempts_are_exhausted(
    tmp_path: Path,
) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    started = threading.Event()
    release = threading.Event()
    provider = _FirstCallBlockingLLMProvider(
        response=_requirement_response(),
        started=started,
        release=release,
    )
    service = _recovery_requirement_service(
        repository,
        provider,
        lease_seconds=0,
        max_attempts=1,
    )

    with ThreadPoolExecutor(max_workers=1) as executor:
        stale = executor.submit(_extract_lease_requirements, service)
        assert started.wait(5), "stale worker never reached the provider call"
        exhausted = _extract_lease_requirements(service)
        release.set()
        with pytest.raises(RunLeaseLostError):
            stale.result(timeout=5)

    assert exhausted == _requirement_lease_result_json(
        status=RequirementRunStatus.FAILED,
        error_code=REQUIREMENT_RECOVERY_EXHAUSTED_ERROR_CODE,
        error_message=REQUIREMENT_RECOVERY_EXHAUSTED_MESSAGE,
    )
    assert len(provider.requests) == 1
    assert _extract_lease_requirements(service) == exhausted
    assert len(provider.requests) == 1


def _normal_provider_failure_requirement_json(tmp_path: Path) -> dict[str, Any]:
    """Produce the stored payload of an ordinary provider failure for shape comparison."""
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    service = _recovery_requirement_service(
        repository,
        FakeLLMProvider(responses=[RuntimeError("synthetic failure")]),
        lease_seconds=300,
        max_attempts=3,
    )

    with pytest.raises(RuntimeError):
        _extract_lease_requirements(service)

    failed = repository.get_requirement_run(
        project_id="project-001",
        operation_name=REQUIREMENT_EXTRACTION_OPERATION,
        idempotency_key="req-lease-service",
    )
    assert failed is not None
    assert failed.result_json is not None
    return cast(dict[str, Any], failed.result_json)


def test_exhausted_requirement_recovery_matches_the_normal_failure_contract(
    tmp_path: Path,
) -> None:
    repository = DocumentRepository(tmp_path / "recovery" / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    started = threading.Event()
    release = threading.Event()
    provider = _FirstCallBlockingLLMProvider(
        response=_requirement_response(),
        started=started,
        release=release,
    )
    service = _recovery_requirement_service(
        repository,
        provider,
        lease_seconds=0,
        max_attempts=1,
    )

    with ThreadPoolExecutor(max_workers=1) as executor:
        stale = executor.submit(_extract_lease_requirements, service)
        assert started.wait(5), "stale worker never reached the provider call"
        exhausted = _extract_lease_requirements(service)
        # Replaying the same four idempotency keys while recovery is still in flight
        # must return the identical payload without calling the provider again.
        assert _extract_lease_requirements(service) == exhausted
        release.set()
        with pytest.raises(RunLeaseLostError):
            stale.result(timeout=5)

    stored = repository.get_requirement_run(
        project_id="project-001",
        operation_name=REQUIREMENT_EXTRACTION_OPERATION,
        idempotency_key="req-lease-service",
    )
    assert stored is not None
    assert stored.status is RequirementRunStatus.FAILED
    assert stored.error_code == REQUIREMENT_RECOVERY_EXHAUSTED_ERROR_CODE
    assert stored.error_message == REQUIREMENT_RECOVERY_EXHAUSTED_MESSAGE
    assert stored.result_json == exhausted
    assert exhausted["requirements"] == []
    metadata = cast(dict[str, Any], exhausted["run_metadata"])
    assert metadata["prompt_tokens"] == 0
    assert metadata["completion_tokens"] == 0
    assert metadata["total_tokens"] == 0
    assert metadata["latency_ms"] == 0
    normal_failure = _normal_provider_failure_requirement_json(tmp_path / "normal")
    assert sorted(exhausted) == sorted(normal_failure)
    assert sorted(metadata) == sorted(cast(dict[str, Any], normal_failure["run_metadata"]))
    assert len(provider.requests) == 1
    assert _extract_lease_requirements(service) == exhausted
    assert len(provider.requests) == 1


class _FirstCallBlockingFailingLLMProvider:
    """Blocks its first call and then fails it, while later calls succeed."""

    def __init__(
        self,
        *,
        response: LLMResponse,
        started: threading.Event,
        release: threading.Event,
    ) -> None:
        self._response = response
        self._started = started
        self._release = release
        self._lock = threading.Lock()
        self.requests: list[LLMRequest] = []

    @property
    def provider_name(self) -> str:
        return "first-call-blocking-failing-llm"

    def generate(self, request: LLMRequest) -> LLMResponse:
        with self._lock:
            self.requests.append(request)
            is_first_call = len(self.requests) == 1
        if is_first_call:
            self._started.set()
            assert self._release.wait(5), "provider release event was not set"
            raise RuntimeError("synthetic stale worker failure")
        return self._response


def test_failing_stale_requirement_worker_keeps_its_error_and_spares_the_new_owner(
    tmp_path: Path,
) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
    _seed_requirement_document(repository, tmp_path)
    started = threading.Event()
    release = threading.Event()
    provider = _FirstCallBlockingFailingLLMProvider(
        response=_requirement_response(),
        started=started,
        release=release,
    )
    service = _recovery_requirement_service(
        repository,
        provider,
        lease_seconds=0,
        max_attempts=3,
    )

    with ThreadPoolExecutor(max_workers=1) as executor:
        stale = executor.submit(_extract_lease_requirements, service)
        assert started.wait(5), "stale worker never reached the provider call"
        recovered = _extract_lease_requirements(service)
        release.set()
        # The stale worker lost its lease, yet the caller must still see the original
        # business failure rather than RunLeaseLostError.
        with pytest.raises(RuntimeError, match="synthetic stale worker failure") as excinfo:
            stale.result(timeout=5)

    assert not isinstance(excinfo.value, RunLeaseLostError)
    assert recovered["status"] == RequirementRunStatus.COMPLETED.value
    assert recovered["error_code"] is None
    stored = _stored_requirement_lease_run_for_service(repository)
    assert stored.status is RequirementRunStatus.COMPLETED
    assert stored.error_code is None
    assert stored.error_message is None
    assert stored.result_json == recovered
    assert len(provider.requests) == 2
    assert _extract_lease_requirements(service) == recovered
    assert len(provider.requests) == 2


def _stored_requirement_lease_run_for_service(
    repository: DocumentRepository,
) -> RequirementRunRecord:
    run = repository.get_requirement_run(
        project_id="project-001",
        operation_name=REQUIREMENT_EXTRACTION_OPERATION,
        idempotency_key="req-lease-service",
    )
    assert run is not None
    return run
