from __future__ import annotations

import json
import socket
import sqlite3
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock

import pytest

from agents import RequirementType
from api import DocumentApi
from application import (
    DataRetention,
    DeploymentScope,
    DocumentParsingService,
    DocumentServiceConfig,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
    ScoringExtractionError,
    ScoringExtractionService,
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
    ParseTaskRecord,
    ParseTaskStatus,
    RequirementRunRecord,
    RequirementRunStatus,
    ScoringResult,
    ScoringResultView,
    ScoringRunRecord,
    ScoringRunStatus,
)
from infrastructure import DocumentRepository
from providers import ProviderRegistry
from providers.fake import FakeLLMProvider
from providers.fake_parser import FakeParserProvider
from providers.interfaces import LLMProvider, LLMRequest, LLMResponse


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


def _repository(tmp_path: Path) -> DocumentRepository:
    return DocumentRepository(tmp_path / "db.sqlite3")


def _service(repository: DocumentRepository, provider: LLMProvider) -> ScoringExtractionService:
    return ScoringExtractionService(
        document_repository=repository,
        provider_registry=ProviderRegistry(public_llm=provider, private_llm=provider),
        runtime_security_config=_runtime_security_config(),
        dns_resolver=_resolver,
    )


class _BlockingLLMProvider:
    def __init__(
        self,
        *,
        response: LLMResponse,
        started: Event,
        release: Event,
    ) -> None:
        self._response = response
        self._started = started
        self._release = release
        self._lock = Lock()
        self.requests: list[LLMRequest] = []

    @property
    def provider_name(self) -> str:
        return "blocking-llm"

    def generate(self, request: LLMRequest) -> LLMResponse:
        with self._lock:
            self.requests.append(request)
        self._started.set()
        assert self._release.wait(5), "provider release event was not set"
        return self._response


def _seed_document(
    repository: DocumentRepository,
    tmp_path: Path,
    *,
    project_id: str = "project-001",
    document_id: str = "doc-001",
    task_id: str = "task-001",
) -> None:
    _seed_document_with_project(
        repository,
        tmp_path,
        project_id=project_id,
        document_id=document_id,
        task_id=task_id,
    )


def _seed_document_with_project(
    repository: DocumentRepository,
    tmp_path: Path,
    *,
    project_id: str,
    document_id: str = "doc-001",
    task_id: str = "task-001",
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
            status=DocumentStatus.PARSED,
            page_count=1,
        )
    )
    repository.insert_parse_task_if_absent(
        ParseTaskRecord(
            task_id=task_id,
            document_id=document_id,
            project_id=project_id,
            status=ParseTaskStatus.SUCCEEDED,
            idempotency_key=f"parse-{task_id}",
            attempt_count=1,
            parser_name="local-parser",
            parser_version="1",
        )
    )
    repository.replace_parse_result(
        project_id=project_id,
        task_id=task_id,
        document_id=document_id,
        page_count=1,
        parser_name="local-parser",
        parser_version="1",
        blocks=[
            ParsedDocumentBlock(
                document_id=document_id,
                page_number=1,
                block_id="block-001",
                block_type="text",
                text="投标人应提供三年质保，满分20分。",
                parser_name="local-parser",
                parser_version="1",
            )
        ],
        tables=[],
    )


def _seed_requirement_run(
    repository: DocumentRepository,
    *,
    status: RequirementRunStatus = RequirementRunStatus.COMPLETED,
    project_id: str = "project-001",
    document_id: str = "doc-001",
    run_id: str = "reqrun-001",
    idempotency_key: str = "req-key",
    request_fingerprint: str = "req-fingerprint",
    result_json: dict[str, object] | None = None,
) -> None:
    if result_json is None and status is RequirementRunStatus.COMPLETED:
        result_json = {
            "requirements": [
                {
                    "requirement_text": "投标人应提供三年质保，满分20分。",
                    "requirement_type": RequirementType.service.value,
                    "source_refs": [
                        {
                            "document_id": "doc-001",
                            "page_number": 1,
                            "block_id": "block-001",
                            "quote": "投标人应提供三年质保，满分20分。",
                        }
                    ],
                    "confidence": 0.9,
                    "needs_review": False,
                }
            ],
            "validation_issues": [],
            "status": "completed",
            "error_code": None,
            "run_metadata": {
                "model_name": "req-model",
                "prompt_version": "req-v1",
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
                "latency_ms": 1,
            },
        }
    repository.insert_requirement_run_if_absent(
        RequirementRunRecord(
            run_id=run_id,
            project_id=project_id,
            document_id=document_id,
            operation_name="extract_requirements",
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            status=status,
            result_json=result_json,
        )
    )


def _scoring_response() -> LLMResponse:
    return LLMResponse(
        model_name="score-model",
        content=json.dumps(
            {
                "items": [
                    {
                        "item_name": "商务响应",
                        "category": "商务",
                        "max_score": 20,
                        "scoring_rule": "投标人应提供三年质保，满分20分。",
                        "required_evidence": ["20分"],
                        "source_refs": [
                            {
                                "document_id": "doc-001",
                                "page_number": 1,
                                "block_id": "block-001",
                                "quote": "投标人应提供三年质保，满分20分。",
                            }
                        ],
                        "confidence": 0.95,
                        "needs_review": False,
                        "validation_errors": [],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        prompt_tokens=3,
        completion_tokens=5,
        total_tokens=8,
        latency_ms=4,
    )


def test_scoring_service_extracts_from_completed_requirement_run(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response()])
    service = _service(repository, provider)

    result = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    assert result["status"] == "ok"
    scoring_result = ScoringResult.model_validate(result)
    assert scoring_result.summary.item_count == 1
    assert scoring_result.summary.total_score == 20
    assert scoring_result.items[0].score_value == 20
    assert scoring_result.items[0].source_refs[0].document_id == "doc-001"
    assert len(provider.requests) == 1
    assert "满分20分" in provider.requests[0].user_prompt
    view = service.get_latest_scoring_run_for_requirement(
        project_id="project-001",
        requirement_run_id="reqrun-001",
    )
    assert view.status.value == "completed"
    assert view.requirement_run_id == "reqrun-001"
    assert view.result_json == result
    public_result = service.get_latest_scoring_result_for_requirement(
        project_id="project-001",
        requirement_run_id="reqrun-001",
    )
    assert isinstance(public_result, ScoringResultView)
    assert public_result.result_json == result
    assert public_result.status.value == "completed"


def test_scoring_service_replays_completed_idempotent_run(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response()])
    service = _service(repository, provider)

    first = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )
    second = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    assert second == first
    assert len(provider.requests) == 1


def test_scoring_service_allows_only_one_provider_call_under_concurrency(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    started = Event()
    release = Event()
    provider = _BlockingLLMProvider(
        response=_scoring_response(),
        started=started,
        release=release,
    )
    service = _service(repository, provider)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(
            service.extract_scoring,
            project_id="project-001",
            requirement_run_id="reqrun-001",
            execution_context=_execution_context(),
            model_name="score-model",
            prompt_version="score-v1",
            idempotency_key="score-key",
            max_retries=0,
        )
        assert started.wait(5), "provider did not start"
        second_future = executor.submit(
            service.extract_scoring,
            project_id="project-001",
            requirement_run_id="reqrun-001",
            execution_context=_execution_context(),
            model_name="score-model",
            prompt_version="score-v1",
            idempotency_key="score-key",
            max_retries=0,
        )
        release.set()
        first = first_future.result(timeout=5)
        second = second_future.result(timeout=5)

    assert first == second
    assert len(provider.requests) == 1


def test_scoring_service_rejects_same_key_for_different_request(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response()])
    service = _service(repository, provider)

    service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    with pytest.raises(ValueError, match="idempotency_key"):
        service.extract_scoring(
            project_id="project-001",
            requirement_run_id="reqrun-001",
            execution_context=_execution_context(),
            model_name="score-model",
            prompt_version="score-v2",
            idempotency_key="score-key",
            max_retries=0,
        )


def test_scoring_service_rejects_tampered_requirement_source_quote(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(
        repository,
        document_id="doc-001",
        project_id="project-001",
        idempotency_key="req-key",
        request_fingerprint="req-fingerprint",
        run_id="reqrun-001",
        result_json={
            "requirements": [
                {
                    "requirement_text": "投标人应提供三年质保",
                    "requirement_type": RequirementType.service.value,
                    "source_refs": [
                        {
                            "document_id": "doc-001",
                            "page_number": 1,
                            "block_id": "block-001",
                            "quote": "伪造的引用文本",
                        }
                    ],
                    "confidence": 0.9,
                    "needs_review": False,
                }
            ],
            "validation_issues": [],
            "status": "completed",
            "error_code": None,
            "error_message": None,
            "run_metadata": {
                "model_name": "req-model",
                "prompt_version": "req-v1",
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
                "latency_ms": 1,
            },
        },
    )
    provider = FakeLLMProvider(responses=[])
    service = _service(repository, provider)

    with pytest.raises(ValueError, match="stored block"):
        service.extract_scoring(
            project_id="project-001",
            requirement_run_id="reqrun-001",
            execution_context=_execution_context(),
            model_name="score-model",
            prompt_version="score-v1",
            idempotency_key="score-key",
            max_retries=0,
        )

    assert provider.requests == []


def test_scoring_service_rejects_invalid_requirement_result_shape(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(
        repository,
        document_id="doc-001",
        project_id="project-001",
        idempotency_key="req-key",
        request_fingerprint="req-fingerprint",
        run_id="reqrun-001",
        result_json={
            "requirements": [
                {
                    "requirement_text": "投标人应提供三年质保",
                    "requirement_type": RequirementType.service.value,
                    "source_refs": "not-a-list",
                    "confidence": 0.9,
                    "needs_review": False,
                }
            ],
            "validation_issues": [],
            "status": "completed",
            "error_code": None,
            "error_message": None,
            "run_metadata": {
                "model_name": "req-model",
                "prompt_version": "req-v1",
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
                "latency_ms": 1,
            },
        },
    )
    provider = FakeLLMProvider(responses=[])
    service = _service(repository, provider)

    with pytest.raises(ValueError, match="requirement run result is invalid"):
        service.extract_scoring(
            project_id="project-001",
            requirement_run_id="reqrun-001",
            execution_context=_execution_context(),
            model_name="score-model",
            prompt_version="score-v1",
            idempotency_key="score-key",
            max_retries=0,
        )

    assert provider.requests == []


def test_scoring_service_masks_sensitive_provider_exception(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[RuntimeError("secret token=abc123 prompt=leak-me")])
    service = _service(repository, provider)

    with pytest.raises(ScoringExtractionError) as exc_info:
        service.extract_scoring(
            project_id="project-001",
            requirement_run_id="reqrun-001",
            execution_context=_execution_context(),
            model_name="score-model",
            prompt_version="score-v1",
            idempotency_key="score-key",
            max_retries=0,
        )

    assert exc_info.value.error_code == "scoring_extraction_failed"
    assert "secret token" not in str(exc_info.value)
    run = service.get_latest_scoring_run_for_requirement(
        project_id="project-001",
        requirement_run_id="reqrun-001",
    )
    assert run.error_message == "Scoring extraction failed."
    assert run.result_json is not None
    assert "secret token" not in json.dumps(run.result_json, ensure_ascii=False)


def test_scoring_service_rejects_cross_project_scoring_run_queries(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path, project_id="project-001")
    _seed_requirement_run(
        repository,
        document_id="doc-001",
        project_id="project-001",
        idempotency_key="req-key",
        request_fingerprint="req-fingerprint",
        run_id="reqrun-001",
    )
    provider = FakeLLMProvider(responses=[_scoring_response()])
    service = _service(repository, provider)
    service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )
    actual_run = service.get_latest_scoring_run_for_requirement(
        project_id="project-001",
        requirement_run_id="reqrun-001",
    )

    with pytest.raises(ValueError, match="scoring run was not found"):
        service.get_scoring_run(project_id="project-002", run_id=actual_run.run_id)

    with pytest.raises(ValueError, match="scoring run was not found"):
        service.get_latest_scoring_run_for_requirement(
            project_id="project-002",
            requirement_run_id="reqrun-001",
        )


def test_scoring_service_replays_failed_agent_result(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(
        responses=[LLMResponse(model_name="score-model", content="not-json")]
    )
    service = _service(repository, provider)

    first = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )
    second = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    assert first["status"] == "failed"
    assert first["error_code"] == "INVALID_JSON"
    assert second == first
    assert len(provider.requests) == 1
    view = service.get_latest_scoring_run_for_requirement(
        project_id="project-001",
        requirement_run_id="reqrun-001",
    )
    assert view.status.value == "failed"
    assert view.error_code == "INVALID_JSON"


def test_scoring_service_requires_completed_requirement_run(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository, status=RequirementRunStatus.RUNNING)
    provider = FakeLLMProvider(responses=[])
    service = _service(repository, provider)

    with pytest.raises(ValueError, match="completed"):
        service.extract_scoring(
            project_id="project-001",
            requirement_run_id="reqrun-001",
            execution_context=_execution_context(),
            model_name="score-model",
            prompt_version="score-v1",
            idempotency_key="score-key",
            max_retries=0,
        )

    assert provider.requests == []


def test_scoring_service_result_queries_are_read_only(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response()])
    service = _service(repository, provider)

    result = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    provider.requests.clear()
    latest_run = service.get_latest_scoring_run_for_requirement(
        project_id="project-001",
        requirement_run_id="reqrun-001",
    )
    by_run_id = service.get_scoring_result(
        project_id="project-001",
        run_id=latest_run.run_id,
    )
    by_requirement = service.get_latest_scoring_result_for_requirement(
        project_id="project-001",
        requirement_run_id="reqrun-001",
    )

    assert isinstance(by_run_id, ScoringResultView)
    assert isinstance(by_requirement, ScoringResultView)
    assert by_run_id.result_json == result
    assert by_requirement.result_json == result
    assert provider.requests == []


def test_scoring_service_result_queries_reject_cross_project_access(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response()])
    service = _service(repository, provider)

    service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    with pytest.raises(ValueError, match="not found"):
        service.get_scoring_result(project_id="project-002", run_id="score-001")

    with pytest.raises(ValueError, match="not found"):
        service.get_latest_scoring_result_for_requirement(
            project_id="project-002",
            requirement_run_id="reqrun-001",
        )


def test_scoring_service_result_queries_expose_pending_and_running_state(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository, status=RequirementRunStatus.RUNNING)
    repository.insert_scoring_run_if_absent(
        ScoringRunRecord(
            run_id="score-pending",
            project_id="project-001",
            document_id="doc-001",
            requirement_run_id="reqrun-001",
            operation_name="extract_scoring",
            idempotency_key="score-pending-key",
            request_fingerprint="fingerprint-1",
            status=ScoringRunStatus.PENDING,
        )
    )
    running_created = repository.claim_scoring_run(
        project_id="project-001",
        operation_name="extract_scoring",
        idempotency_key="score-pending-key",
        request_fingerprint="fingerprint-1",
    )

    service = _service(repository, FakeLLMProvider(responses=[]))
    pending_view = service.get_scoring_result(project_id="project-001", run_id="score-pending")
    latest_view = service.get_latest_scoring_result_for_requirement(
        project_id="project-001",
        requirement_run_id="reqrun-001",
    )

    assert running_created is True
    assert pending_view.status is ScoringRunStatus.RUNNING
    assert pending_view.result_json is None
    assert latest_view.status is ScoringRunStatus.RUNNING
    assert latest_view.result_json is None


def test_document_delete_clears_scoring_runs(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response()])
    service = _service(repository, provider)
    service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    deleted = repository.delete_document(project_id="project-001", document_id="doc-001")

    assert deleted is not None
    with sqlite3.connect(repository.db_path) as connection:
        count = connection.execute("SELECT COUNT(*) FROM scoring_runs").fetchone()[0]
    assert count == 0


def test_document_api_delegates_scoring_extraction(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response()])
    scoring_service = _service(repository, provider)
    document_service = DocumentParsingService(
        repository=repository,
        parser_provider=FakeParserProvider(responses=[]),
        runtime_security_config=RuntimeSecurityConfig(
            mode=DeploymentMode.PUBLIC_DEMO,
            providers=(),
            private_allowlist=NetworkAllowlist(),
            environment={},
        ),
        config=DocumentServiceConfig(
            storage_root=tmp_path / "storage",
            temp_root=tmp_path / "tmp",
        ),
    )
    api = DocumentApi(service=document_service, scoring_service=scoring_service)

    result = api.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    assert result["status"] == "ok"
    assert (
        api.get_latest_scoring_run_for_requirement(
            project_id="project-001",
            requirement_run_id="reqrun-001",
        ).result_json
        == result
    )
    latest_result = api.get_latest_scoring_result_for_requirement(
        project_id="project-001",
        requirement_run_id="reqrun-001",
    )
    assert isinstance(latest_result, ScoringResultView)
    assert latest_result.result_json == result
