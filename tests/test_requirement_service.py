from __future__ import annotations

import json
import re
import socket
import sqlite3
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from types import TracebackType
from typing import Any, cast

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
            result_json=result_json or {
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
    assert 'block_id=block-001' in provider.requests[0].user_prompt


def test_requirement_extraction_service_creates_distinct_runs_for_distinct_idempotency_keys(
    tmp_path: Path,
) -> None:
    context = _execution_context()
    provider = FakeLLMProvider(
        responses=[_requirement_response(), _requirement_response()]
    )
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


def test_delete_document_removes_requirement_runs_and_keeps_other_documents(
    tmp_path: Path,
) -> None:
    repository = DocumentRepository(tmp_path / "db.sqlite3")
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
