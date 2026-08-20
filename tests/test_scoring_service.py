from __future__ import annotations

import json
import socket
import sqlite3
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock
from typing import Any, TypedDict

import pytest
from pydantic import BaseModel, Field, ValidationError

from agents import (
    RequirementType,
    ScoreItem,
    ScoringAgentErrorCode,
    ScoringAgentResult,
    ScoringRunMetadata,
)
from agents import ScoringRunStatus as AgentScoringRunStatus
from api import DocumentApi
from application import (
    DataRetention,
    DeploymentScope,
    DocumentParsingService,
    DocumentServiceConfig,
    NetworkAllowlist,
    ProviderEndpointConfig,
    RequirementExtractionService,
    RuntimeSecurityConfig,
    ScoringExtractionError,
    ScoringExtractionService,
)
from application.scoring_service import (
    SCORING_EXTRACTION_OPERATION,
    SCORING_RECOVERY_EXHAUSTED_ERROR_CODE,
    SCORING_RECOVERY_EXHAUSTED_MESSAGE,
    _build_request_fingerprints,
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
    SCORING_RUBRIC_VERSION,
    DocumentFileType,
    DocumentRecord,
    DocumentStatus,
    ParsedDocumentBlock,
    ParseTaskRecord,
    ParseTaskStatus,
    RequirementRunRecord,
    RequirementRunStatus,
    ScoringResult,
    ScoringResultItem,
    ScoringResultItemStatus,
    ScoringResultSourceRef,
    ScoringResultStatus,
    ScoringResultSummary,
    ScoringResultView,
    ScoringRunRecord,
    ScoringRunStatus,
)
from infrastructure import DocumentRepository
from infrastructure.document_repository import RunLeaseLostError
from providers import ProviderError, ProviderRegistry, ProviderTimeoutError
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


_TENDER_BLOCK_TEXT = "投标人应提供三年质保，满分20分。"
_TECHNICAL_BLOCK_TEXT = "技术方案完整性，满分30分。"


def _seed_document(
    repository: DocumentRepository,
    tmp_path: Path,
    *,
    project_id: str = "project-001",
    document_id: str = "doc-001",
    task_id: str = "task-001",
    blocks: Sequence[tuple[str, str]] | None = None,
) -> None:
    _seed_document_with_project(
        repository,
        tmp_path,
        project_id=project_id,
        document_id=document_id,
        task_id=task_id,
        blocks=blocks,
    )


def _seed_document_with_project(
    repository: DocumentRepository,
    tmp_path: Path,
    *,
    project_id: str,
    document_id: str = "doc-001",
    task_id: str = "task-001",
    blocks: Sequence[tuple[str, str]] | None = None,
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
                block_id=block_id,
                block_type="text",
                text=text,
                parser_name="local-parser",
                parser_version="1",
            )
            for block_id, text in (blocks or [("block-001", _TENDER_BLOCK_TEXT)])
        ],
        tables=[],
    )


def _requirement_result_json(
    refs: Sequence[tuple[str, str]] = (("block-001", _TENDER_BLOCK_TEXT),),
) -> dict[str, object]:
    return {
        "requirements": [
            {
                "requirement_id": f"req-{index + 1:03d}",
                "requirement_text": quote,
                "requirement_type": RequirementType.service.value,
                "source_refs": [
                    {
                        "document_id": "doc-001",
                        "page_number": 1,
                        "block_id": block_id,
                        "quote": quote,
                    }
                ],
                "confidence": 0.9,
                "needs_review": False,
                "validation_errors": [],
            }
            for index, (block_id, quote) in enumerate(refs)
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
        result_json = _requirement_result_json()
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


def _score_item(
    *,
    item_name: str = "商务响应",
    category: str = "商务",
    max_score: object = 20,
    scoring_rule: str = _TENDER_BLOCK_TEXT,
    required_evidence: Sequence[str] = ("20分",),
    block_id: str = "block-001",
    quote: str = _TENDER_BLOCK_TEXT,
    needs_review: bool = False,
) -> dict[str, object]:
    return {
        "item_name": item_name,
        "category": category,
        "max_score": max_score,
        "scoring_rule": scoring_rule,
        "required_evidence": list(required_evidence),
        "source_refs": [
            {
                "document_id": "doc-001",
                "page_number": 1,
                "block_id": block_id,
                "quote": quote,
            }
        ],
        "confidence": 0.95,
        "needs_review": needs_review,
        "validation_errors": [],
    }


def _scoring_response_with(items: Sequence[dict[str, object]]) -> LLMResponse:
    return LLMResponse(
        model_name="score-model",
        content=json.dumps({"items": list(items)}, ensure_ascii=False),
        prompt_tokens=3,
        completion_tokens=5,
        total_tokens=8,
        latency_ms=4,
    )


def _scoring_response() -> LLMResponse:
    return _scoring_response_with([_score_item()])


def _workflow_delta(**overrides: object) -> dict[str, object]:
    delta: dict[str, object] = {
        "scoring_items": [_score_item()],
        "scoring_status": "OK",
        "scoring_error_code": None,
        "scoring_validation_errors": [],
        "scoring_run_metadata": {
            "model_name": "score-model",
            "prompt_version": "score-v1",
            "status": "OK",
        },
    }
    delta.update(overrides)
    return delta


def _domain_source_ref() -> ScoringResultSourceRef:
    return ScoringResultSourceRef(
        document_id="doc-001",
        page_number=1,
        block_id="block-001",
        quote=_TENDER_BLOCK_TEXT,
    )


def _domain_item(
    *,
    item_name: str = "商务响应",
    category: str = "商务",
    score_value: int = 20,
) -> ScoringResultItem:
    return ScoringResultItem(
        item_name=item_name,
        category=category,
        score_value=score_value,
        status=ScoringResultItemStatus.VALID,
        explanation=_TENDER_BLOCK_TEXT,
        required_evidence=["20分"],
        source_refs=[_domain_source_ref()],
    )


def _domain_result(
    *,
    status: ScoringResultStatus,
    items: Sequence[ScoringResultItem] = (),
    summary: ScoringResultSummary | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> ScoringResult:
    return ScoringResult(
        scoring_run_id="score-001",
        requirement_run_id="reqrun-001",
        document_id="doc-001",
        status=status,
        items=list(items),
        summary=summary
        or ScoringResultSummary(
            item_count=len(items),
            total_score=sum(item.score_value for item in items),
        ),
        error_code=error_code,
        error_message=error_message,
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
                    "requirement_id": "req-001",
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
                    "validation_errors": [],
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
        lease_owner="worker-a",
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


def test_scoring_service_stamps_rubric_version_on_completed_result(tmp_path: Path) -> None:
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

    assert result["result_version"] == "scoring-result-v1"
    assert result["rubric_version"] == SCORING_RUBRIC_VERSION
    stored = service.get_scoring_result(
        project_id="project-001",
        run_id=str(result["scoring_run_id"]),
    )
    assert stored.result_json is not None
    terminal_result = ScoringResult.model_validate(stored.result_json)
    assert terminal_result.status is ScoringResultStatus.OK
    assert terminal_result.rubric_version == SCORING_RUBRIC_VERSION
    assert terminal_result.error_code is None
    assert terminal_result.error_message is None
    assert terminal_result.items[0].status is ScoringResultItemStatus.VALID


def test_scoring_service_sums_scores_across_scoring_items(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    refs = (("block-001", _TENDER_BLOCK_TEXT), ("block-002", _TECHNICAL_BLOCK_TEXT))
    _seed_document(repository, tmp_path, blocks=list(refs))
    _seed_requirement_run(repository, result_json=_requirement_result_json(refs=refs))
    provider = FakeLLMProvider(
        responses=[
            _scoring_response_with(
                [
                    _score_item(),
                    _score_item(
                        item_name="技术方案",
                        category="技术",
                        max_score=30,
                        scoring_rule=_TECHNICAL_BLOCK_TEXT,
                        required_evidence=("30分",),
                        block_id="block-002",
                        quote=_TECHNICAL_BLOCK_TEXT,
                    ),
                ]
            )
        ]
    )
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

    scoring_result = ScoringResult.model_validate(result)
    assert scoring_result.status is ScoringResultStatus.OK
    assert scoring_result.summary.item_count == 2
    assert scoring_result.summary.total_score == 50
    assert [item.score_value for item in scoring_result.items] == [20, 30]


def test_scoring_service_drops_item_whose_score_is_absent_from_source(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response_with([_score_item(max_score=25)])])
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

    scoring_result = ScoringResult.model_validate(result)
    assert scoring_result.status is ScoringResultStatus.FAILED
    assert scoring_result.error_code == "MISSING_SCORE"
    assert scoring_result.error_message == "Scoring extraction failed validation."
    assert scoring_result.items == []
    assert scoring_result.summary.item_count == 0
    assert scoring_result.summary.total_score == 0


def test_scoring_service_keeps_single_item_for_duplicate_scoring_items(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response_with([_score_item(), _score_item()])])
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

    scoring_result = ScoringResult.model_validate(result)
    assert scoring_result.status is ScoringResultStatus.PARTIAL
    assert scoring_result.error_code == "DUPLICATE_ITEM"
    assert scoring_result.error_message == "Scoring extraction completed with validation issues."
    assert scoring_result.summary.item_count == 1
    assert scoring_result.summary.total_score == 20


def test_scoring_service_rejects_item_referencing_unknown_block(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(
        responses=[_scoring_response_with([_score_item(block_id="block-999")])]
    )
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

    scoring_result = ScoringResult.model_validate(result)
    assert scoring_result.status is ScoringResultStatus.FAILED
    assert scoring_result.error_code == "INVALID_REFERENCE"
    assert scoring_result.items == []


@pytest.mark.parametrize("max_score", ["twenty", 0, -5, 20.5])
def test_scoring_service_rejects_invalid_score_values(tmp_path: Path, max_score: object) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(
        responses=[_scoring_response_with([_score_item(max_score=max_score)])]
    )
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

    scoring_result = ScoringResult.model_validate(result)
    assert scoring_result.status is ScoringResultStatus.FAILED
    assert scoring_result.error_code == "INVALID_SCHEMA"
    assert scoring_result.error_message == "Scoring extraction response failed schema validation."
    assert scoring_result.items == []


def test_scoring_service_accepts_integral_float_score_without_rounding(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response_with([_score_item(max_score=20.0)])])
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

    scoring_result = ScoringResult.model_validate(result)
    assert scoring_result.status is ScoringResultStatus.OK
    assert scoring_result.items[0].score_value == 20
    assert isinstance(scoring_result.items[0].score_value, int)
    assert scoring_result.summary.total_score == 20


def test_scoring_result_accepts_legal_partial_and_failed_combinations() -> None:
    partial = _domain_result(
        status=ScoringResultStatus.PARTIAL,
        items=[_domain_item()],
        error_code="DUPLICATE_ITEM",
        error_message="Scoring extraction completed with validation issues.",
    )
    failed = _domain_result(
        status=ScoringResultStatus.FAILED,
        error_code="MISSING_SCORE",
        error_message="Scoring extraction failed validation.",
    )

    assert partial.summary.item_count == 1
    assert partial.summary.total_score == 20
    assert failed.summary.item_count == 0
    assert failed.summary.total_score == 0


def test_scoring_result_rejects_illegal_status_and_summary_combinations() -> None:
    with pytest.raises(ValidationError, match="partial scoring results must contain at least one"):
        _domain_result(
            status=ScoringResultStatus.PARTIAL,
            error_code="DUPLICATE_ITEM",
            error_message="Scoring extraction completed with validation issues.",
        )

    with pytest.raises(ValidationError, match="partial scoring results must include error_code"):
        _domain_result(
            status=ScoringResultStatus.PARTIAL,
            items=[_domain_item()],
            error_message="Scoring extraction completed with validation issues.",
        )

    with pytest.raises(ValidationError, match="partial scoring results must include error_message"):
        _domain_result(
            status=ScoringResultStatus.PARTIAL,
            items=[_domain_item()],
            error_code="DUPLICATE_ITEM",
        )

    with pytest.raises(ValidationError, match="ok scoring results must not include error_code"):
        _domain_result(
            status=ScoringResultStatus.OK,
            items=[_domain_item()],
            error_code="DUPLICATE_ITEM",
        )

    with pytest.raises(ValidationError, match="failed scoring results must not contain items"):
        _domain_result(
            status=ScoringResultStatus.FAILED,
            items=[_domain_item()],
            error_code="MISSING_SCORE",
            error_message="Scoring extraction failed validation.",
        )

    with pytest.raises(ValidationError, match="scoring items must not contain duplicates"):
        _domain_result(
            status=ScoringResultStatus.OK,
            items=[_domain_item(), _domain_item()],
        )

    with pytest.raises(ValidationError, match="summary.total_score must match the item score sum"):
        _domain_result(
            status=ScoringResultStatus.OK,
            items=[_domain_item()],
            summary=ScoringResultSummary(item_count=1, total_score=99),
        )

    with pytest.raises(ValidationError, match="summary.item_count must match the number of items"):
        _domain_result(
            status=ScoringResultStatus.OK,
            items=[_domain_item()],
            summary=ScoringResultSummary(item_count=2, total_score=20),
        )


def test_scoring_service_rejects_provider_supplied_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[])
    service = _service(repository, provider)

    def _fake_node(state: dict[str, object], **kwargs: object) -> dict[str, object]:
        return _workflow_delta(scoring_summary={"item_count": 1, "total_score": 999})

    monkeypatch.setattr("workflow.extract_scoring_node", _fake_node)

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

    assert exc_info.value.error_code == "scoring_invalid_result"
    run = service.get_latest_scoring_run_for_requirement(
        project_id="project-001",
        requirement_run_id="reqrun-001",
    )
    assert run.status is ScoringRunStatus.FAILED
    assert run.error_message == "Scoring extraction returned an invalid result."
    assert run.result_json is not None
    stored = ScoringResult.model_validate(run.result_json)
    assert stored.status is ScoringResultStatus.FAILED
    assert stored.error_code == "scoring_invalid_result"
    assert stored.items == []
    assert "999" not in json.dumps(run.result_json, ensure_ascii=False)


def test_scoring_service_fails_safely_when_ok_result_carries_error_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    service = _service(repository, FakeLLMProvider(responses=[]))

    def _fake_node(state: dict[str, object], **kwargs: object) -> dict[str, object]:
        return _workflow_delta(scoring_error_code="DUPLICATE_ITEM")

    monkeypatch.setattr("workflow.extract_scoring_node", _fake_node)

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

    assert exc_info.value.error_code == "scoring_invalid_result"
    run = service.get_latest_scoring_run_for_requirement(
        project_id="project-001",
        requirement_run_id="reqrun-001",
    )
    assert run.status is ScoringRunStatus.FAILED
    assert run.result_json is not None
    assert ScoringResult.model_validate(run.result_json).status is ScoringResultStatus.FAILED


def test_scoring_service_rubric_version_enters_request_fingerprint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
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
    monkeypatch.setattr(
        "application.scoring_service.SCORING_RUBRIC_VERSION",
        "scoring-rubric-v2",
    )

    with pytest.raises(ValueError, match="idempotency_key"):
        service.extract_scoring(
            project_id="project-001",
            requirement_run_id="reqrun-001",
            execution_context=_execution_context(),
            model_name="score-model",
            prompt_version="score-v1",
            idempotency_key="score-key",
            max_retries=0,
        )

    assert len(provider.requests) == 1


def test_scoring_service_rule_version_change_does_not_reuse_old_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response(), _scoring_response()])
    service = _service(repository, provider)

    first = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        max_retries=0,
    )
    replayed = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        max_retries=0,
    )

    assert replayed == first
    assert len(provider.requests) == 1

    monkeypatch.setattr(
        "application.scoring_service.SCORING_RUBRIC_VERSION",
        "scoring-rubric-v2",
    )
    after_bump = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        max_retries=0,
    )

    assert after_bump["scoring_run_id"] != first["scoring_run_id"]
    assert len(provider.requests) == 2


def _capture_request_fingerprints(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Record the current and legacy fingerprints the service computes for a request."""
    captured: dict[str, str] = {}

    def _wrapped(**kwargs: Any) -> tuple[str, str]:
        fingerprints = _build_request_fingerprints(**kwargs)
        captured["current"], captured["legacy"] = fingerprints
        return fingerprints

    monkeypatch.setattr("application.scoring_service._build_request_fingerprints", _wrapped)
    return captured


def _rewrite_scoring_run_to_legacy_format(
    repository: DocumentRepository,
    *,
    idempotency_key: str,
    legacy_fingerprint: str,
    legacy_idempotency_key: str | None = None,
) -> None:
    """Rewrite a stored run into the shape the pre-rubric-version code would have written.

    The old fingerprint payload differed from the current one only by the missing
    ``scoring_rubric_version`` key, so the persisted fingerprint (and, for implicit
    idempotency keys, the key derived from it) is the only column that changes.
    """
    target_key = legacy_idempotency_key if legacy_idempotency_key is not None else idempotency_key
    with sqlite3.connect(repository.db_path) as connection:
        connection.execute(
            """
            UPDATE scoring_runs
            SET request_fingerprint = ?, idempotency_key = ?
            WHERE idempotency_key = ?
            """,
            (legacy_fingerprint, target_key, idempotency_key),
        )


def _stored_scoring_run_row(
    repository: DocumentRepository,
    *,
    idempotency_key: str,
) -> tuple[str, str, str]:
    with sqlite3.connect(repository.db_path) as connection:
        row = connection.execute(
            """
            SELECT run_id, status, request_fingerprint
            FROM scoring_runs
            WHERE idempotency_key = ?
            """,
            (idempotency_key,),
        ).fetchone()
    assert row is not None
    return (str(row[0]), str(row[1]), str(row[2]))


def test_scoring_service_replays_legacy_fingerprint_run_for_explicit_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response()])
    service = _service(repository, provider)
    fingerprints = _capture_request_fingerprints(monkeypatch)

    first = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )
    _rewrite_scoring_run_to_legacy_format(
        repository,
        idempotency_key="score-key",
        legacy_fingerprint=fingerprints["legacy"],
    )

    replayed = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    assert replayed == first
    assert len(provider.requests) == 1
    run_id, status, stored_fingerprint = _stored_scoring_run_row(
        repository,
        idempotency_key="score-key",
    )
    assert run_id == first["scoring_run_id"]
    assert status == ScoringRunStatus.COMPLETED.value
    assert stored_fingerprint == fingerprints["legacy"]


def test_scoring_service_replays_legacy_fingerprint_run_for_default_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response()])
    service = _service(repository, provider)
    fingerprints = _capture_request_fingerprints(monkeypatch)

    first = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        max_retries=0,
    )
    _rewrite_scoring_run_to_legacy_format(
        repository,
        idempotency_key=fingerprints["current"],
        legacy_fingerprint=fingerprints["legacy"],
        legacy_idempotency_key=fingerprints["legacy"],
    )

    replayed = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        max_retries=0,
    )

    assert replayed == first
    assert len(provider.requests) == 1
    run_id, status, stored_fingerprint = _stored_scoring_run_row(
        repository,
        idempotency_key=fingerprints["legacy"],
    )
    assert run_id == first["scoring_run_id"]
    assert status == ScoringRunStatus.COMPLETED.value
    assert stored_fingerprint == fingerprints["legacy"]


def test_scoring_service_finishes_pending_legacy_fingerprint_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response(), _scoring_response()])
    service = _service(repository, provider)
    fingerprints = _capture_request_fingerprints(monkeypatch)

    service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="warm-key",
        max_retries=0,
    )
    repository.insert_scoring_run_if_absent(
        ScoringRunRecord(
            run_id="score-legacy-pending",
            project_id="project-001",
            document_id="doc-001",
            requirement_run_id="reqrun-001",
            operation_name=SCORING_EXTRACTION_OPERATION,
            idempotency_key="legacy-pending-key",
            request_fingerprint=fingerprints["legacy"],
            status=ScoringRunStatus.PENDING,
        )
    )

    result = service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="legacy-pending-key",
        max_retries=0,
    )

    assert result["scoring_run_id"] == "score-legacy-pending"
    assert result["status"] == ScoringResultStatus.OK.value
    assert len(provider.requests) == 2
    run_id, status, stored_fingerprint = _stored_scoring_run_row(
        repository,
        idempotency_key="legacy-pending-key",
    )
    assert run_id == "score-legacy-pending"
    assert status == ScoringRunStatus.COMPLETED.value
    assert stored_fingerprint == fingerprints["legacy"]


def test_scoring_service_rejects_different_request_against_legacy_fingerprint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    provider = FakeLLMProvider(responses=[_scoring_response()])
    service = _service(repository, provider)
    fingerprints = _capture_request_fingerprints(monkeypatch)

    service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )
    _rewrite_scoring_run_to_legacy_format(
        repository,
        idempotency_key="score-key",
        legacy_fingerprint=fingerprints["legacy"],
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

    assert len(provider.requests) == 1


_REQUIREMENT_QUOTE = "投标人应提供三年质保"


def _requirement_llm_response() -> LLMResponse:
    return LLMResponse(
        model_name="req-model",
        content=json.dumps(
            {
                "requirements": [
                    {
                        "requirement_text": _REQUIREMENT_QUOTE,
                        "requirement_type": RequirementType.service.value,
                        "source_refs": [
                            {
                                "document_id": "doc-001",
                                "page_number": 1,
                                "block_id": "block-001",
                                "quote": _REQUIREMENT_QUOTE,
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


def _real_chain_api(
    repository: DocumentRepository,
    tmp_path: Path,
    *,
    requirement_provider: LLMProvider,
    scoring_provider: LLMProvider,
) -> DocumentApi:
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
    requirement_service = RequirementExtractionService(
        document_repository=repository,
        provider_registry=ProviderRegistry(
            public_llm=requirement_provider,
            private_llm=requirement_provider,
        ),
        runtime_security_config=_runtime_security_config(),
        dns_resolver=_resolver,
    )
    return DocumentApi(
        service=document_service,
        requirement_service=requirement_service,
        scoring_service=_service(repository, scoring_provider),
    )


def _run_real_requirement_extraction(api: DocumentApi) -> str:
    api.extract_requirements(
        project_id="project-001",
        document_id="doc-001",
        execution_context=_execution_context(),
        model_name="req-model",
        prompt_version="req-v1",
        idempotency_key="req-key",
        max_retries=0,
    )
    run = api.get_latest_requirement_run(project_id="project-001", document_id="doc-001")
    assert run.status is RequirementRunStatus.COMPLETED
    return run.run_id


def _real_chain(
    tmp_path: Path,
    *,
    scoring_responses: Sequence[LLMResponse | Exception],
) -> tuple[DocumentApi, str, FakeLLMProvider]:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    scoring_provider = FakeLLMProvider(responses=list(scoring_responses))
    api = _real_chain_api(
        repository,
        tmp_path,
        requirement_provider=FakeLLMProvider(responses=[_requirement_llm_response()]),
        scoring_provider=scoring_provider,
    )
    return api, _run_real_requirement_extraction(api), scoring_provider


def _assert_no_internal_leakage(*payloads: object, forbidden: Sequence[str] = ()) -> None:
    text = json.dumps(payloads, ensure_ascii=False, default=str)
    for marker in ("Traceback", 'File "', "Do not invent max_score", *forbidden):
        assert marker not in text


def test_real_chain_completed_requirement_run_flows_into_scoring(tmp_path: Path) -> None:
    api, requirement_run_id, scoring_provider = _real_chain(
        tmp_path,
        scoring_responses=[_scoring_response()],
    )

    result = api.extract_scoring(
        project_id="project-001",
        requirement_run_id=requirement_run_id,
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    assert result["status"] == "ok"
    scoring_result = ScoringResult.model_validate(result)
    assert scoring_result.requirement_run_id == requirement_run_id
    assert scoring_result.document_id == "doc-001"
    assert scoring_result.summary.item_count == 1
    assert scoring_result.summary.total_score == 20
    assert scoring_result.rubric_version == SCORING_RUBRIC_VERSION
    assert scoring_result.items[0].status is ScoringResultItemStatus.VALID
    assert scoring_result.items[0].source_refs[0].block_id == "block-001"
    assert len(scoring_provider.requests) == 1
    assert "满分20分" in scoring_provider.requests[0].user_prompt

    run = api.get_scoring_run(project_id="project-001", run_id=scoring_result.scoring_run_id)
    by_run_id = api.get_scoring_result(
        project_id="project-001",
        run_id=scoring_result.scoring_run_id,
    )
    by_requirement = api.get_latest_scoring_result_for_requirement(
        project_id="project-001",
        requirement_run_id=requirement_run_id,
    )

    assert run.status is ScoringRunStatus.COMPLETED
    assert by_run_id.status is ScoringRunStatus.COMPLETED
    assert by_run_id.result_json == result
    assert by_requirement.result_json == result
    assert by_requirement.scoring_run_id == scoring_result.scoring_run_id
    assert json.loads(json.dumps(by_run_id.result_json, ensure_ascii=False)) == result
    assert json.loads(json.dumps(by_requirement.model_dump(mode="json"), ensure_ascii=False))


class _ScoringNodeDelta(BaseModel):
    """The node delta the scoring service accepts, returned as a Pydantic model."""

    scoring_items: list[ScoreItem]
    scoring_status: AgentScoringRunStatus
    scoring_error_code: ScoringAgentErrorCode | None = None
    scoring_validation_errors: list[str] = Field(default_factory=list)
    scoring_run_metadata: ScoringRunMetadata


def _agent_metadata(status: AgentScoringRunStatus) -> ScoringRunMetadata:
    return ScoringRunMetadata(
        model_name="score-model",
        prompt_version="score-v1",
        status=status,
    )


def test_real_chain_accepts_pydantic_workflow_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, requirement_run_id, scoring_provider = _real_chain(tmp_path, scoring_responses=[])

    def _model_node(state: dict[str, object], **kwargs: object) -> _ScoringNodeDelta:
        return _ScoringNodeDelta(
            scoring_items=[ScoreItem.model_validate(_score_item())],
            scoring_status=AgentScoringRunStatus.OK,
            scoring_run_metadata=_agent_metadata(AgentScoringRunStatus.OK),
        )

    monkeypatch.setattr("workflow.extract_scoring_node", _model_node)

    result = api.extract_scoring(
        project_id="project-001",
        requirement_run_id=requirement_run_id,
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    scoring_result = ScoringResult.model_validate(result)
    assert scoring_result.status is ScoringResultStatus.OK
    assert scoring_result.requirement_run_id == requirement_run_id
    assert scoring_result.summary.item_count == 1
    assert scoring_result.summary.total_score == 20
    assert scoring_result.rubric_version == SCORING_RUBRIC_VERSION
    assert scoring_provider.requests == []

    view = api.get_scoring_result(project_id="project-001", run_id=scoring_result.scoring_run_id)
    assert view.status is ScoringRunStatus.COMPLETED
    assert view.result_json == result
    assert json.loads(json.dumps(view.result_json, ensure_ascii=False)) == result


def test_real_chain_rejects_unsupported_workflow_model_and_replays_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, requirement_run_id, scoring_provider = _real_chain(tmp_path, scoring_responses=[])

    def _agent_result_node(state: dict[str, object], **kwargs: object) -> ScoringAgentResult:
        return ScoringAgentResult(
            items=[ScoreItem.model_validate(_score_item())],
            metadata=_agent_metadata(AgentScoringRunStatus.OK),
        )

    monkeypatch.setattr("workflow.extract_scoring_node", _agent_result_node)

    with pytest.raises(ScoringExtractionError) as exc_info:
        api.extract_scoring(
            project_id="project-001",
            requirement_run_id=requirement_run_id,
            execution_context=_execution_context(),
            model_name="score-model",
            prompt_version="score-v1",
            idempotency_key="score-key",
            max_retries=0,
        )

    assert exc_info.value.error_code == "scoring_invalid_result"

    replay = api.extract_scoring(
        project_id="project-001",
        requirement_run_id=requirement_run_id,
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    replayed = ScoringResult.model_validate(replay)
    assert replayed.status is ScoringResultStatus.FAILED
    assert replayed.error_code == "scoring_invalid_result"
    assert replayed.error_message == "Scoring extraction returned an invalid result."
    assert replayed.items == []
    assert replayed.summary.item_count == 0
    assert replayed.summary.total_score == 0
    assert scoring_provider.requests == []

    view = api.get_latest_scoring_result_for_requirement(
        project_id="project-001",
        requirement_run_id=requirement_run_id,
    )
    assert view.status is ScoringRunStatus.FAILED
    assert view.result_json == replay
    _assert_no_internal_leakage(
        replay,
        view.model_dump(mode="json"),
        forbidden=("商务响应", "ScoringAgentResult"),
    )


def _raw_scoring_response(content: str) -> LLMResponse:
    return LLMResponse(
        model_name="score-model",
        content=content,
        prompt_tokens=3,
        completion_tokens=5,
        total_tokens=8,
        latency_ms=4,
    )


_RETRY_EXHAUSTED_MESSAGE = "Scoring extraction retries were exhausted."
_FAILED_VALIDATION_MESSAGE = "Scoring extraction failed validation."
_INVALID_SCHEMA_MESSAGE = "Scoring extraction response failed schema validation."


@pytest.mark.parametrize(
    ("scoring_response", "expected_error_code", "expected_error_message", "secret"),
    [
        pytest.param(
            ProviderError("provider-boom-secret"),
            "PROVIDER_UNAVAILABLE",
            _RETRY_EXHAUSTED_MESSAGE,
            "provider-boom-secret",
            id="provider-error",
        ),
        pytest.param(
            ProviderTimeoutError("provider-timeout-secret"),
            "TIMEOUT",
            _RETRY_EXHAUSTED_MESSAGE,
            "provider-timeout-secret",
            id="provider-timeout",
        ),
        pytest.param(
            _raw_scoring_response("not-json-secret"),
            "INVALID_JSON",
            "Scoring extraction response was invalid JSON.",
            "not-json-secret",
            id="invalid-json",
        ),
        pytest.param(
            _scoring_response_with([_score_item(max_score="twenty-secret")]),
            "INVALID_SCHEMA",
            _INVALID_SCHEMA_MESSAGE,
            "twenty-secret",
            id="non-numeric-score",
        ),
        pytest.param(
            _scoring_response_with([_score_item(item_name="零分项-secret", max_score=0)]),
            "INVALID_SCHEMA",
            _INVALID_SCHEMA_MESSAGE,
            "零分项-secret",
            id="non-positive-score",
        ),
        pytest.param(
            _scoring_response_with(
                [_score_item(item_name="伪造引用-secret", block_id="block-999")]
            ),
            "INVALID_REFERENCE",
            _FAILED_VALIDATION_MESSAGE,
            "伪造引用-secret",
            id="forged-reference",
        ),
        pytest.param(
            _scoring_response_with([_score_item(item_name="未命中分值-secret", max_score=25)]),
            "MISSING_SCORE",
            _FAILED_VALIDATION_MESSAGE,
            "未命中分值-secret",
            id="score-absent-from-source",
        ),
    ],
)
def test_real_chain_failure_matrix_persists_failed_run_and_replays(
    tmp_path: Path,
    scoring_response: LLMResponse | Exception,
    expected_error_code: str,
    expected_error_message: str,
    secret: str,
) -> None:
    api, requirement_run_id, scoring_provider = _real_chain(
        tmp_path,
        scoring_responses=[scoring_response],
    )

    first = api.extract_scoring(
        project_id="project-001",
        requirement_run_id=requirement_run_id,
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    failed = ScoringResult.model_validate(first)
    assert failed.status is ScoringResultStatus.FAILED
    assert failed.error_code == expected_error_code
    assert failed.error_message == expected_error_message
    assert failed.items == []
    assert failed.summary.item_count == 0
    assert failed.summary.total_score == 0
    assert failed.requirement_run_id == requirement_run_id
    assert failed.document_id == "doc-001"
    assert len(scoring_provider.requests) == 1

    replay = api.extract_scoring(
        project_id="project-001",
        requirement_run_id=requirement_run_id,
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    assert replay == first
    assert len(scoring_provider.requests) == 1

    run = api.get_scoring_run(project_id="project-001", run_id=failed.scoring_run_id)
    view = api.get_scoring_result(project_id="project-001", run_id=failed.scoring_run_id)
    latest = api.get_latest_scoring_result_for_requirement(
        project_id="project-001",
        requirement_run_id=requirement_run_id,
    )

    assert run.status is ScoringRunStatus.FAILED
    assert run.error_code == expected_error_code
    assert run.error_message == expected_error_message
    assert view.status is ScoringRunStatus.FAILED
    assert view.result_json == first
    assert latest.result_json == first
    assert json.loads(json.dumps(first, ensure_ascii=False)) == first
    _assert_no_internal_leakage(
        first,
        replay,
        run.model_dump(mode="json"),
        view.model_dump(mode="json"),
        latest.model_dump(mode="json"),
        forbidden=(secret,),
    )


def test_real_chain_duplicate_item_is_deduped_into_partial_completed_run(
    tmp_path: Path,
) -> None:
    api, requirement_run_id, scoring_provider = _real_chain(
        tmp_path,
        scoring_responses=[_scoring_response_with([_score_item(), _score_item()])],
    )

    first = api.extract_scoring(
        project_id="project-001",
        requirement_run_id=requirement_run_id,
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    partial = ScoringResult.model_validate(first)
    assert partial.status is ScoringResultStatus.PARTIAL
    assert partial.error_code == "DUPLICATE_ITEM"
    assert partial.error_message == "Scoring extraction completed with validation issues."
    assert partial.summary.item_count == 1
    assert partial.summary.total_score == 20
    assert len(partial.items) == 1
    assert len(scoring_provider.requests) == 1

    replay = api.extract_scoring(
        project_id="project-001",
        requirement_run_id=requirement_run_id,
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )

    assert replay == first
    assert len(scoring_provider.requests) == 1

    run = api.get_scoring_run(project_id="project-001", run_id=partial.scoring_run_id)
    view = api.get_scoring_result(project_id="project-001", run_id=partial.scoring_run_id)

    assert run.status is ScoringRunStatus.COMPLETED
    assert view.result_json == first
    assert json.loads(json.dumps(first, ensure_ascii=False)) == first
    _assert_no_internal_leakage(
        first,
        replay,
        run.model_dump(mode="json"),
        view.model_dump(mode="json"),
        forbidden=("duplicate scoring item",),
    )


_LEASE_KEY = "lease-key"
_LEASE_FINGERPRINT = "lease-fingerprint"
_LEASE_RUN_ID = "score-lease"


class _FirstCallBlockingLLMProvider:
    """Blocks only its first call so a second worker can finish while the first hangs."""

    def __init__(self, *, response: LLMResponse, started: Event, release: Event) -> None:
        self._response = response
        self._started = started
        self._release = release
        self._lock = Lock()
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


def _recovery_service(
    repository: DocumentRepository,
    provider: LLMProvider,
    *,
    lease_seconds: int,
    max_attempts: int,
) -> ScoringExtractionService:
    return ScoringExtractionService(
        document_repository=repository,
        provider_registry=ProviderRegistry(public_llm=provider, private_llm=provider),
        runtime_security_config=_runtime_security_config(),
        dns_resolver=_resolver,
        lease_seconds=lease_seconds,
        max_attempts=max_attempts,
    )


def _seed_pending_scoring_run(
    repository: DocumentRepository,
    *,
    project_id: str = "project-001",
    document_id: str = "doc-001",
    run_id: str = _LEASE_RUN_ID,
) -> None:
    repository.insert_scoring_run_if_absent(
        ScoringRunRecord(
            run_id=run_id,
            project_id=project_id,
            document_id=document_id,
            requirement_run_id="reqrun-001",
            operation_name=SCORING_EXTRACTION_OPERATION,
            idempotency_key=_LEASE_KEY,
            request_fingerprint=_LEASE_FINGERPRINT,
            status=ScoringRunStatus.PENDING,
        )
    )


def _scoring_lease_row(
    repository: DocumentRepository,
    *,
    idempotency_key: str = _LEASE_KEY,
) -> tuple[str, str | None, str | None, int]:
    with sqlite3.connect(repository.db_path) as connection:
        row = connection.execute(
            """
            SELECT status, lease_owner, lease_expires_at, attempt_count
            FROM scoring_runs
            WHERE idempotency_key = ?
            """,
            (idempotency_key,),
        ).fetchone()
    assert row is not None
    return (str(row[0]), row[1], row[2], int(row[3]))


def _lease_result_json(
    *,
    status: ScoringResultStatus = ScoringResultStatus.OK,
    error_code: str | None = None,
    error_message: str | None = None,
) -> dict[str, object]:
    items = [_domain_item()] if status is ScoringResultStatus.OK else []
    return _domain_result(
        status=status,
        items=items,
        error_code=error_code,
        error_message=error_message,
    ).model_dump(mode="json")


class _ScoringLeaseKeys(TypedDict):
    """Idempotency coordinates shared by every lease call in these tests."""

    project_id: str
    operation_name: str
    idempotency_key: str
    request_fingerprint: str


def _lease_keys(*, project_id: str = "project-001") -> _ScoringLeaseKeys:
    return {
        "project_id": project_id,
        "operation_name": SCORING_EXTRACTION_OPERATION,
        "idempotency_key": _LEASE_KEY,
        "request_fingerprint": _LEASE_FINGERPRINT,
    }


def _set_document_status(repository: DocumentRepository, status: DocumentStatus) -> None:
    with sqlite3.connect(repository.db_path) as connection:
        connection.execute(
            "UPDATE documents SET status = ? WHERE document_id = ?",
            (status.value, "doc-001"),
        )


def _stored_lease_run(repository: DocumentRepository) -> ScoringRunRecord | None:
    return repository.get_scoring_run(
        project_id="project-001",
        operation_name=SCORING_EXTRACTION_OPERATION,
        idempotency_key=_LEASE_KEY,
    )


def _extract_lease_scoring(service: ScoringExtractionService) -> dict[str, object]:
    return service.extract_scoring(
        project_id="project-001",
        requirement_run_id="reqrun-001",
        execution_context=_execution_context(),
        model_name="score-model",
        prompt_version="score-v1",
        idempotency_key="score-key",
        max_retries=0,
    )


def test_running_scoring_lease_is_not_taken_over_before_expiry(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    _seed_pending_scoring_run(repository)

    assert repository.claim_scoring_run(
        **_lease_keys(),
        lease_owner="worker-a",
        lease_seconds=300,
    )
    assert not repository.takeover_scoring_run(
        **_lease_keys(),
        lease_owner="worker-b",
        lease_seconds=300,
        max_attempts=3,
    )
    assert not repository.fail_scoring_run_after_exhausted_recovery(
        **_lease_keys(),
        error_code=SCORING_RECOVERY_EXHAUSTED_ERROR_CODE,
        error_message="unused",
        max_attempts=1,
    )

    status, lease_owner, lease_expires_at, attempt_count = _scoring_lease_row(repository)
    assert status == ScoringRunStatus.RUNNING.value
    assert lease_owner == "worker-a"
    assert lease_expires_at is not None
    assert attempt_count == 1


def test_expired_scoring_lease_is_taken_over_by_exactly_one_worker(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    _seed_pending_scoring_run(repository)
    assert repository.claim_scoring_run(
        **_lease_keys(),
        lease_owner="worker-a",
        lease_seconds=0,
    )
    contenders = ["worker-b", "worker-c", "worker-d", "worker-e"]

    with ThreadPoolExecutor(max_workers=len(contenders)) as executor:
        results = list(
            executor.map(
                lambda owner: repository.takeover_scoring_run(
                    **_lease_keys(),
                    lease_owner=owner,
                    lease_seconds=300,
                    max_attempts=3,
                ),
                contenders,
            )
        )

    assert results.count(True) == 1
    status, lease_owner, lease_expires_at, attempt_count = _scoring_lease_row(repository)
    assert status == ScoringRunStatus.RUNNING.value
    assert lease_owner in contenders
    assert lease_expires_at is not None
    assert attempt_count == 2


def test_stale_scoring_worker_cannot_overwrite_after_takeover(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    _seed_pending_scoring_run(repository)
    assert repository.claim_scoring_run(
        **_lease_keys(),
        lease_owner="worker-a",
        lease_seconds=0,
    )
    assert repository.takeover_scoring_run(
        **_lease_keys(),
        lease_owner="worker-b",
        lease_seconds=300,
        max_attempts=3,
    )

    with pytest.raises(RunLeaseLostError):
        repository.mark_scoring_run_completed(
            **_lease_keys(),
            result_json=_lease_result_json(),
            lease_owner="worker-a",
        )
    with pytest.raises(RunLeaseLostError):
        repository.mark_scoring_run_failed(
            **_lease_keys(),
            error_code="stale_worker",
            error_message="stale worker must not overwrite",
            lease_owner="worker-a",
        )

    status, lease_owner, _, attempt_count = _scoring_lease_row(repository)
    assert status == ScoringRunStatus.RUNNING.value
    assert lease_owner == "worker-b"
    assert attempt_count == 2
    stored = repository.get_scoring_run(
        project_id="project-001",
        operation_name=SCORING_EXTRACTION_OPERATION,
        idempotency_key=_LEASE_KEY,
    )
    assert stored is not None
    assert stored.result_json is None
    assert stored.error_code is None


def test_scoring_run_replays_stable_result_after_takeover(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    _seed_pending_scoring_run(repository)
    assert repository.claim_scoring_run(**_lease_keys(), lease_owner="worker-a", lease_seconds=0)
    assert repository.takeover_scoring_run(
        **_lease_keys(),
        lease_owner="worker-b",
        lease_seconds=300,
        max_attempts=3,
    )
    expected = _lease_result_json()

    repository.mark_scoring_run_completed(
        **_lease_keys(),
        result_json=expected,
        lease_owner="worker-b",
    )

    status, lease_owner, lease_expires_at, attempt_count = _scoring_lease_row(repository)
    assert status == ScoringRunStatus.COMPLETED.value
    assert lease_owner is None
    assert lease_expires_at is None
    assert attempt_count == 2
    for _ in range(2):
        stored = repository.get_scoring_run(
            project_id="project-001",
            operation_name=SCORING_EXTRACTION_OPERATION,
            idempotency_key=_LEASE_KEY,
        )
        assert stored is not None
        assert stored.status is ScoringRunStatus.COMPLETED
        assert stored.result_json == expected


def test_exhausted_scoring_recovery_fails_once_and_replays(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    _seed_pending_scoring_run(repository)
    assert repository.claim_scoring_run(**_lease_keys(), lease_owner="worker-a", lease_seconds=0)
    failure_payload = _lease_result_json(
        status=ScoringResultStatus.FAILED,
        error_code=SCORING_RECOVERY_EXHAUSTED_ERROR_CODE,
        error_message="recovery attempts exhausted",
    )

    assert repository.fail_scoring_run_after_exhausted_recovery(
        **_lease_keys(),
        error_code=SCORING_RECOVERY_EXHAUSTED_ERROR_CODE,
        error_message="recovery attempts exhausted",
        result_json=failure_payload,
        max_attempts=1,
    )
    assert not repository.fail_scoring_run_after_exhausted_recovery(
        **_lease_keys(),
        error_code=SCORING_RECOVERY_EXHAUSTED_ERROR_CODE,
        error_message="second attempt must not rewrite",
        max_attempts=1,
    )

    status, lease_owner, lease_expires_at, attempt_count = _scoring_lease_row(repository)
    assert status == ScoringRunStatus.FAILED.value
    assert lease_owner is None
    assert lease_expires_at is None
    assert attempt_count == 1
    stored = repository.get_scoring_run(
        project_id="project-001",
        operation_name=SCORING_EXTRACTION_OPERATION,
        idempotency_key=_LEASE_KEY,
    )
    assert stored is not None
    assert stored.error_code == SCORING_RECOVERY_EXHAUSTED_ERROR_CODE
    assert stored.error_message == "recovery attempts exhausted"
    assert stored.result_json == failure_payload


def test_scoring_lease_keeps_project_and_soft_delete_semantics(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    _seed_pending_scoring_run(repository)
    assert repository.claim_scoring_run(**_lease_keys(), lease_owner="worker-a", lease_seconds=0)

    assert not repository.takeover_scoring_run(
        **_lease_keys(project_id="project-002"),
        lease_owner="worker-b",
        lease_seconds=300,
        max_attempts=3,
    )

    _set_document_status(repository, DocumentStatus.DELETED)
    assert repository.takeover_scoring_run(
        **_lease_keys(),
        lease_owner="worker-b",
        lease_seconds=0,
        max_attempts=3,
    )
    assert (
        repository.get_scoring_run_by_run_id(project_id="project-001", run_id=_LEASE_RUN_ID) is None
    )
    assert _stored_lease_run(repository) is not None
    assert repository.delete_document(project_id="project-001", document_id="doc-001") is None

    _set_document_status(repository, DocumentStatus.PARSED)
    assert repository.delete_document(project_id="project-001", document_id="doc-001") is not None
    assert _stored_lease_run(repository) is None
    assert not repository.takeover_scoring_run(
        **_lease_keys(),
        lease_owner="worker-c",
        lease_seconds=300,
        max_attempts=3,
    )


def test_scoring_service_recovers_expired_lease_and_fences_stale_worker(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    started = Event()
    release = Event()
    provider = _FirstCallBlockingLLMProvider(
        response=_scoring_response(),
        started=started,
        release=release,
    )
    service = _recovery_service(repository, provider, lease_seconds=0, max_attempts=3)

    with ThreadPoolExecutor(max_workers=1) as executor:
        stale_future = executor.submit(_extract_lease_scoring, service)
        assert started.wait(5), "stale worker did not start"
        recovered = _extract_lease_scoring(service)
        release.set()
        with pytest.raises(RunLeaseLostError):
            stale_future.result(timeout=5)

    assert recovered["status"] == ScoringResultStatus.OK.value
    assert len(provider.requests) == 2
    replayed = _extract_lease_scoring(service)
    assert replayed == recovered
    assert len(provider.requests) == 2


def test_scoring_service_fails_stably_when_recovery_attempts_are_exhausted(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    started = Event()
    release = Event()
    provider = _FirstCallBlockingLLMProvider(
        response=_scoring_response(),
        started=started,
        release=release,
    )
    service = _recovery_service(repository, provider, lease_seconds=0, max_attempts=1)

    with ThreadPoolExecutor(max_workers=1) as executor:
        stale_future = executor.submit(_extract_lease_scoring, service)
        assert started.wait(5), "stale worker did not start"
        exhausted = _extract_lease_scoring(service)
        release.set()
        with pytest.raises(RunLeaseLostError):
            stale_future.result(timeout=5)

    assert exhausted["status"] == ScoringResultStatus.FAILED.value
    assert exhausted["error_code"] == SCORING_RECOVERY_EXHAUSTED_ERROR_CODE
    assert len(provider.requests) == 1
    replayed = _extract_lease_scoring(service)
    assert replayed == exhausted
    assert len(provider.requests) == 1
    _assert_no_internal_leakage(exhausted)


def _expected_failed_scoring_json(
    *,
    scoring_run_id: str,
    error_code: str,
    error_message: str,
) -> dict[str, object]:
    return ScoringResult(
        scoring_run_id=scoring_run_id,
        requirement_run_id="reqrun-001",
        document_id="doc-001",
        status=ScoringResultStatus.FAILED,
        items=[],
        summary=ScoringResultSummary(item_count=0, total_score=0),
        error_code=error_code,
        error_message=error_message,
    ).model_dump(mode="json")


def _normal_provider_failure_scoring_json(tmp_path: Path) -> dict[str, object]:
    """Produce the stored result payload of an ordinary provider failure."""
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    service = _service(repository, FakeLLMProvider(responses=[RuntimeError("synthetic failure")]))

    with pytest.raises(ScoringExtractionError):
        _extract_lease_scoring(service)

    run = service.get_latest_scoring_run_for_requirement(
        project_id="project-001",
        requirement_run_id="reqrun-001",
    )
    assert run.result_json is not None
    return run.result_json


def test_exhausted_scoring_recovery_matches_the_normal_failure_contract(tmp_path: Path) -> None:
    repository = _repository(tmp_path / "recovery")
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    started = Event()
    release = Event()
    provider = _FirstCallBlockingLLMProvider(
        response=_scoring_response(),
        started=started,
        release=release,
    )
    service = _recovery_service(repository, provider, lease_seconds=0, max_attempts=1)

    with ThreadPoolExecutor(max_workers=1) as executor:
        stale_future = executor.submit(_extract_lease_scoring, service)
        assert started.wait(5), "stale worker did not start"
        exhausted = _extract_lease_scoring(service)
        # Repeating the same four idempotency keys while recovery is still in flight
        # must replay the identical payload without touching the provider again.
        assert _extract_lease_scoring(service) == exhausted
        release.set()
        with pytest.raises(RunLeaseLostError):
            stale_future.result(timeout=5)

    stored = repository.get_scoring_run(
        project_id="project-001",
        operation_name=SCORING_EXTRACTION_OPERATION,
        idempotency_key="score-key",
    )
    assert stored is not None
    assert stored.status is ScoringRunStatus.FAILED
    assert stored.error_code == SCORING_RECOVERY_EXHAUSTED_ERROR_CODE
    assert stored.error_message == SCORING_RECOVERY_EXHAUSTED_MESSAGE
    assert stored.result_json == exhausted
    assert exhausted == _expected_failed_scoring_json(
        scoring_run_id=stored.run_id,
        error_code=SCORING_RECOVERY_EXHAUSTED_ERROR_CODE,
        error_message=SCORING_RECOVERY_EXHAUSTED_MESSAGE,
    )
    assert exhausted["items"] == []
    assert exhausted["summary"] == {"item_count": 0, "total_score": 0}
    # The scoring contract exposes no token or latency counters at all, so there is
    # nothing for a recovery failure to report but also nothing that can leak.
    assert not {"run_metadata", "prompt_tokens", "total_tokens", "latency_ms"} & set(exhausted)
    normal_failure = _normal_provider_failure_scoring_json(tmp_path / "normal")
    assert sorted(exhausted) == sorted(normal_failure)
    assert exhausted["result_version"] == normal_failure["result_version"]
    assert exhausted["rubric_version"] == normal_failure["rubric_version"]
    assert len(provider.requests) == 1
    assert _extract_lease_scoring(service) == exhausted
    assert len(provider.requests) == 1
    _assert_no_internal_leakage(exhausted)


class _FirstCallBlockingFailingLLMProvider:
    """Blocks its first call and then fails it, while later calls succeed."""

    def __init__(self, *, response: LLMResponse, started: Event, release: Event) -> None:
        self._response = response
        self._started = started
        self._release = release
        self._lock = Lock()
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


def test_failing_stale_scoring_worker_keeps_its_error_and_spares_the_new_owner(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(repository, tmp_path)
    _seed_requirement_run(repository)
    started = Event()
    release = Event()
    provider = _FirstCallBlockingFailingLLMProvider(
        response=_scoring_response(),
        started=started,
        release=release,
    )
    service = _recovery_service(repository, provider, lease_seconds=0, max_attempts=3)

    with ThreadPoolExecutor(max_workers=1) as executor:
        stale_future = executor.submit(_extract_lease_scoring, service)
        assert started.wait(5), "stale worker did not start"
        recovered = _extract_lease_scoring(service)
        release.set()
        # The stale worker lost its lease, but its own business failure is what the
        # caller must see: RunLeaseLostError is swallowed by the failure path.
        with pytest.raises(ScoringExtractionError) as excinfo:
            stale_future.result(timeout=5)

    assert not isinstance(excinfo.value, RunLeaseLostError)
    assert excinfo.value.error_code == "scoring_extraction_failed"
    assert recovered["status"] == ScoringResultStatus.OK.value
    stored = _stored_completed_scoring_run(repository)
    assert stored.status is ScoringRunStatus.COMPLETED
    assert stored.error_code is None
    assert stored.error_message is None
    assert stored.result_json == recovered
    assert len(provider.requests) == 2
    assert _extract_lease_scoring(service) == recovered
    assert len(provider.requests) == 2


def _stored_completed_scoring_run(repository: DocumentRepository) -> ScoringRunRecord:
    run = repository.get_scoring_run(
        project_id="project-001",
        operation_name=SCORING_EXTRACTION_OPERATION,
        idempotency_key="score-key",
    )
    assert run is not None
    return run
