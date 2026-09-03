from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from pydantic import ValidationError

from application import (
    DataRetention,
    DeploymentScope,
    DocumentRetrievalService,
    HybridFailurePolicy,
    HybridRetrievalConfig,
    HybridRetrievalService,
    ProviderEndpointConfig,
    RetrievalConfigurationError,
    RetrievalProviderError,
    RuntimeSecurityConfig,
    VectorRetrievalService,
)
from domain import (
    DataLevel,
    DeploymentMode,
    DocumentFileType,
    DocumentRecord,
    DocumentStatus,
    ExecutionContext,
    ExportApprovalPolicy,
    NetworkEgressPolicy,
    ParsedDocumentBlock,
    ParseTaskRecord,
    ParseTaskStatus,
    ProviderKind,
    RetentionPolicy,
    RetrievalCandidate,
    RetrievalMethod,
    RetrievalQuery,
    RetrievalResult,
    TracingPolicy,
)
from infrastructure import DocumentRepository
from providers import (
    EmbeddingRequest,
    EmbeddingResponse,
    InMemoryVectorStoreProvider,
    LocalHashEmbeddingProvider,
    ProviderError,
    ProviderRegistry,
    VectorIndexNotConfiguredError,
)
from providers.fake import FakeEmbeddingProvider, FakeLLMProvider


def _repository(tmp_path: Path) -> DocumentRepository:
    return DocumentRepository(tmp_path / "db.sqlite3")


def _document(
    *,
    project_id: str,
    document_id: str,
    checksum: str,
    storage_path: str,
) -> DocumentRecord:
    return DocumentRecord(
        document_id=document_id,
        project_id=project_id,
        filename=f"{document_id}.pdf",
        mime_type="application/pdf",
        file_type=DocumentFileType.PDF,
        storage_path=storage_path,
        checksum=checksum,
        size_bytes=128,
        status=DocumentStatus.UPLOADED,
    )


def _task(*, project_id: str, document_id: str, task_id: str) -> ParseTaskRecord:
    return ParseTaskRecord(
        task_id=task_id,
        document_id=document_id,
        project_id=project_id,
        status=ParseTaskStatus.PENDING,
        idempotency_key=f"parse-{task_id}",
        attempt_count=0,
    )


def _block(
    *,
    document_id: str,
    page_number: int,
    block_id: str,
    block_type: str,
    text: str,
) -> ParsedDocumentBlock:
    return ParsedDocumentBlock(
        document_id=document_id,
        page_number=page_number,
        block_id=block_id,
        block_type=block_type,
        text=text,
        parser_name="local-parser",
        parser_version="1",
    )


def _seed_document(
    repository: DocumentRepository,
    *,
    project_id: str,
    document_id: str,
    task_id: str,
    checksum: str,
    blocks: list[ParsedDocumentBlock],
) -> None:
    repository.insert_document_if_absent(
        _document(
            project_id=project_id,
            document_id=document_id,
            checksum=checksum,
            storage_path=f"/tmp/{project_id}/{document_id}.pdf",
        )
    )
    repository.insert_parse_task_if_absent(
        _task(project_id=project_id, document_id=document_id, task_id=task_id)
    )
    repository.replace_parse_result(
        project_id=project_id,
        task_id=task_id,
        document_id=document_id,
        page_count=max(block.page_number for block in blocks),
        parser_name="local-parser",
        parser_version="1",
        blocks=blocks,
        tables=[],
    )


@dataclass
class FakeVectorStoreProvider:
    result: RetrievalResult | None = None
    error: Exception | None = None
    endpoint: str = "local://fake-vector-store"
    requests: list[tuple[RetrievalQuery, ExecutionContext, tuple[float, ...]]] = field(
        default_factory=list
    )

    def search(
        self,
        request: RetrievalQuery,
        execution_context: ExecutionContext,
        query_vector: tuple[float, ...],
    ) -> RetrievalResult:
        self.requests.append((request, execution_context, query_vector))
        if self.error is not None:
            raise self.error
        if self.result is None:
            raise RuntimeError("FakeVectorStoreProvider has no result")
        return self.result


@dataclass
class FakeKeywordRetrievalService:
    result: RetrievalResult | None = None
    error: Exception | None = None
    requests: list[RetrievalQuery] = field(default_factory=list)

    def search(self, *, query: RetrievalQuery) -> RetrievalResult:
        self.requests.append(query)
        if self.error is not None:
            raise self.error
        if self.result is None:
            raise RuntimeError("FakeKeywordRetrievalService has no result")
        return self.result


@dataclass
class FakeHybridRetrievalService:
    result: RetrievalResult | None = None
    error: Exception | None = None
    requests: list[tuple[RetrievalQuery, ExecutionContext]] = field(default_factory=list)

    def search(
        self,
        *,
        query: RetrievalQuery,
        execution_context: ExecutionContext,
    ) -> RetrievalResult:
        self.requests.append((query, execution_context))
        if self.error is not None:
            raise self.error
        if self.result is None:
            raise RuntimeError("FakeHybridRetrievalService has no result")
        return self.result


def _private_execution_context(*, project_id: str = "project-a") -> ExecutionContext:
    return ExecutionContext(
        project_id=project_id,
        request_id="request-001",
        mode=DeploymentMode.PRIVATE,
        data_level=DataLevel.INTERNAL,
        allowed_providers=(
            ProviderKind.EMBEDDING,
            ProviderKind.VECTOR_STORE,
        ),
        network_egress_policy=NetworkEgressPolicy.INTERNAL_ONLY,
        tracing_policy=TracingPolicy.INTERNAL_ONLY,
        export_approval_policy=ExportApprovalPolicy.REQUIRED,
        retention_policy=RetentionPolicy(days=30),
    )


def _private_runtime_security_config(
    *,
    embedding_endpoint: str = "local://fake-embedding",
    vector_store_endpoint: str = "local://fake-vector-store",
) -> RuntimeSecurityConfig:
    return RuntimeSecurityConfig(
        mode=DeploymentMode.PRIVATE,
        providers=(
            ProviderEndpointConfig(
                kind=ProviderKind.EMBEDDING,
                name="fake-embedding",
                endpoint=embedding_endpoint,
                deployment_scope=DeploymentScope.PRIVATE,
                data_retention=DataRetention.ENTERPRISE_CONTROLLED,
                telemetry_enabled=False,
            ),
            ProviderEndpointConfig(
                kind=ProviderKind.VECTOR_STORE,
                name="fake-vector-store",
                endpoint=vector_store_endpoint,
                deployment_scope=DeploymentScope.PRIVATE,
                data_retention=DataRetention.ENTERPRISE_CONTROLLED,
                telemetry_enabled=False,
            ),
        ),
    )


def test_search_blocks_stays_within_project_and_returns_candidates(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(
        repository,
        project_id="project-a",
        document_id="doc-a",
        task_id="task-a",
        checksum="checksum-a",
        blocks=[
            _block(
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                block_type="text",
                text="投标文件递交截止时间为2026年6月30日10时00分",
            )
        ],
    )
    _seed_document(
        repository,
        project_id="project-b",
        document_id="doc-b",
        task_id="task-b",
        checksum="checksum-b",
        blocks=[
            _block(
                document_id="doc-b",
                page_number=1,
                block_id="p1-b1",
                block_type="text",
                text="投标文件递交截止时间为2026年6月30日10时00分",
            )
        ],
    )

    service = DocumentRetrievalService(repository=repository)
    result = service.search(
        query=RetrievalQuery(
            project_id="project-a",
            query_text="投标文件递交截止时间为2026年6月30日10时00分",
            top_k=1,
        )
    )

    assert result.total_candidates == 1
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert isinstance(candidate, RetrievalCandidate)
    assert candidate.document_id == "doc-a"
    assert candidate.page_number == 1
    assert candidate.block_id == "p1-b1"
    assert candidate.text == "投标文件递交截止时间为2026年6月30日10时00分"
    assert candidate.keyword_score == 1.0
    assert candidate.vector_score == 0.0
    assert candidate.fused_score == 1.0


@pytest.mark.parametrize(
    ("document_id", "page_number", "block_type", "expected_block_id"),
    [
        ("doc-a", None, None, "p1-b1"),
        ("doc-a", 2, None, "p2-b1"),
        ("doc-a", 2, "table", "p2-b2"),
    ],
)
def test_search_blocks_applies_optional_filters(
    tmp_path: Path,
    document_id: str | None,
    page_number: int | None,
    block_type: str | None,
    expected_block_id: str,
) -> None:
    repository = _repository(tmp_path)
    _seed_document(
        repository,
        project_id="project-a",
        document_id="doc-a",
        task_id="task-a",
        checksum="checksum-a",
        blocks=[
            _block(
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                block_type="text",
                text="投标保证金为人民币10万元",
            ),
            _block(
                document_id="doc-a",
                page_number=2,
                block_id="p2-b1",
                block_type="text",
                text="投标保证金为人民币10万元",
            ),
            _block(
                document_id="doc-a",
                page_number=2,
                block_id="p2-b2",
                block_type="table",
                text="投标保证金为人民币10万元",
            ),
        ],
    )

    service = DocumentRetrievalService(repository=repository)
    result = service.search(
        query=RetrievalQuery(
            project_id="project-a",
            query_text="投标保证金为人民币10万元",
            document_id=document_id,
            page_number=page_number,
            block_type=block_type,
            top_k=1,
        )
    )

    assert [candidate.block_id for candidate in result.candidates] == [expected_block_id]
    assert result.total_candidates >= 1


def test_search_blocks_returns_empty_list_when_no_match(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(
        repository,
        project_id="project-a",
        document_id="doc-a",
        task_id="task-a",
        checksum="checksum-a",
        blocks=[
            _block(
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                block_type="text",
                text="投标文件递交截止时间为2026年6月30日10时00分",
            )
        ],
    )

    service = DocumentRetrievalService(repository=repository)
    result = service.search(query=RetrievalQuery(project_id="project-a", query_text="不存在的短语"))

    assert result.candidates == []
    assert result.total_candidates == 0


@pytest.mark.parametrize(
    "query_text",
    ["", "   "],
)
def test_search_blocks_rejects_empty_query(query_text: str) -> None:
    with pytest.raises(ValidationError):
        RetrievalQuery(project_id="project-a", query_text=query_text)


def test_search_blocks_rejects_invalid_top_k() -> None:
    with pytest.raises(ValidationError):
        RetrievalQuery(project_id="project-a", query_text="投标", top_k=0)


def test_in_memory_vector_store_searches_repository_blocks(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(
        repository,
        project_id="project-a",
        document_id="doc-a",
        task_id="task-a",
        checksum="checksum-a",
        blocks=[
            _block(
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                block_type="text",
                text="质保期不少于三年",
            )
        ],
    )
    embedding_provider = LocalHashEmbeddingProvider(dimensions=8)
    query = RetrievalQuery(project_id="project-a", query_text="质保期不少于三年")
    query_vector = embedding_provider.embed(
        request=EmbeddingRequest(
            execution_context=_private_execution_context(),
            input_texts=(query.query_text,),
            model_name=embedding_provider.model_name,
        )
    ).vectors[0]
    vector_store = InMemoryVectorStoreProvider(
        repository=repository,
        embedding_provider=embedding_provider,
        dimensions=8,
    )

    result = vector_store.search(
        request=query,
        execution_context=_private_execution_context(),
        query_vector=query_vector,
    )

    assert result.total_candidates == 1
    assert [candidate.block_id for candidate in result.candidates] == ["p1-b1"]
    assert result.candidates[0].retrieval_method is RetrievalMethod.VECTOR


def test_in_memory_vector_store_rejects_query_dimension_mismatch(tmp_path: Path) -> None:
    vector_store = InMemoryVectorStoreProvider(
        repository=_repository(tmp_path),
        embedding_provider=LocalHashEmbeddingProvider(dimensions=8),
        dimensions=8,
    )

    with pytest.raises(ProviderError, match="query vector dimension"):
        vector_store.search(
            request=RetrievalQuery(project_id="project-a", query_text="质保期"),
            execution_context=_private_execution_context(),
            query_vector=(0.1, 0.2),
        )


def test_vector_search_returns_repository_backed_recall(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(
        repository,
        project_id="project-a",
        document_id="doc-a",
        task_id="task-a",
        checksum="checksum-a",
        blocks=[
            _block(
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                block_type="text",
                text="投标保证金为人民币10万元",
            ),
        ],
    )
    query = RetrievalQuery(project_id="project-a", query_text="投标保证金")
    embedding_provider = FakeEmbeddingProvider(
        responses=[EmbeddingResponse(model_name="fake-embedding", vectors=((0.1, 0.2, 0.3),))]
    )
    vector_result = RetrievalResult(
        query=query,
        candidates=[
            RetrievalCandidate(
                project_id="project-a",
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                text="ignored",
                block_type="text",
                keyword_score=0.0,
                vector_score=0.91,
                fused_score=0.91,
                retrieval_method=RetrievalMethod.VECTOR,
            )
        ],
        total_candidates=1,
    )
    vector_store = FakeVectorStoreProvider(result=vector_result)
    runtime_config = _private_runtime_security_config()
    service = VectorRetrievalService(
        repository=repository,
        provider_registry=ProviderRegistry(
            public_llm=FakeLLMProvider(responses=[]),
            private_llm=FakeLLMProvider(responses=[]),
            public_embedding=FakeEmbeddingProvider(responses=[]),
            private_embedding=embedding_provider,
            public_vector_store=vector_store,
            private_vector_store=vector_store,
        ),
        runtime_security_config=runtime_config,
    )

    result = service.search(
        query=query,
        execution_context=_private_execution_context(),
    )

    assert result.total_candidates == 1
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.project_id == "project-a"
    assert candidate.document_id == "doc-a"
    assert candidate.page_number == 1
    assert candidate.block_id == "p1-b1"
    assert candidate.text == "投标保证金为人民币10万元"
    assert candidate.vector_score == 0.91
    assert candidate.fused_score == 0.91
    assert candidate.retrieval_method is RetrievalMethod.VECTOR
    assert embedding_provider.requests[0].input_texts == ("投标保证金",)
    assert vector_store.requests[0][0] == query
    assert vector_store.requests[0][1].project_id == "project-a"
    assert vector_store.requests[0][2] == (0.1, 0.2, 0.3)


def test_vector_search_enforces_cross_project_isolation(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(
        repository,
        project_id="project-a",
        document_id="doc-a",
        task_id="task-a",
        checksum="checksum-a",
        blocks=[
            _block(
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                block_type="text",
                text="投标保证金为人民币10万元",
            ),
        ],
    )
    query = RetrievalQuery(project_id="project-a", query_text="投标保证金")
    embedding_provider = FakeEmbeddingProvider(
        responses=[EmbeddingResponse(model_name="fake-embedding", vectors=((0.1, 0.2, 0.3),))]
    )
    vector_store = FakeVectorStoreProvider(
        result=RetrievalResult(
            query=query,
            candidates=[
                RetrievalCandidate(
                    project_id="project-b",
                    document_id="doc-b",
                    page_number=1,
                    block_id="p1-b1",
                    text="wrong project",
                    block_type="text",
                    keyword_score=0.0,
                    vector_score=0.99,
                    fused_score=0.99,
                    retrieval_method=RetrievalMethod.VECTOR,
                ),
                RetrievalCandidate(
                    project_id="project-a",
                    document_id="doc-a",
                    page_number=1,
                    block_id="p1-b1",
                    text="wrong text",
                    block_type="text",
                    keyword_score=0.0,
                    vector_score=0.88,
                    fused_score=0.88,
                    retrieval_method=RetrievalMethod.VECTOR,
                ),
            ],
            total_candidates=2,
        )
    )
    service = VectorRetrievalService(
        repository=repository,
        provider_registry=ProviderRegistry(
            public_llm=FakeLLMProvider(responses=[]),
            private_llm=FakeLLMProvider(responses=[]),
            public_embedding=FakeEmbeddingProvider(responses=[]),
            private_embedding=embedding_provider,
            public_vector_store=vector_store,
            private_vector_store=vector_store,
        ),
        runtime_security_config=_private_runtime_security_config(),
    )

    result = service.search(query=query, execution_context=_private_execution_context())

    assert [candidate.project_id for candidate in result.candidates] == ["project-a"]
    assert [candidate.text for candidate in result.candidates] == ["投标保证金为人民币10万元"]
    assert result.total_candidates == 1


def test_vector_search_raises_when_embedding_provider_fails(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    query = RetrievalQuery(project_id="project-a", query_text="投标保证金")
    provider_error = ProviderError("embedding exploded")
    embedding_provider = FakeEmbeddingProvider(responses=[provider_error])
    service = VectorRetrievalService(
        repository=repository,
        provider_registry=ProviderRegistry(
            public_llm=FakeLLMProvider(responses=[]),
            private_llm=FakeLLMProvider(responses=[]),
            public_embedding=FakeEmbeddingProvider(responses=[]),
            private_embedding=embedding_provider,
            public_vector_store=FakeVectorStoreProvider(),
            private_vector_store=FakeVectorStoreProvider(),
        ),
        runtime_security_config=_private_runtime_security_config(),
    )

    with pytest.raises(RetrievalProviderError, match="embedding provider failed"):
        service.search(query=query, execution_context=_private_execution_context())


def test_vector_search_raises_when_vector_index_is_missing(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    query = RetrievalQuery(project_id="project-a", query_text="投标保证金")
    embedding_provider = FakeEmbeddingProvider(
        responses=[EmbeddingResponse(model_name="fake-embedding", vectors=((0.1, 0.2, 0.3),))]
    )
    service = VectorRetrievalService(
        repository=repository,
        provider_registry=ProviderRegistry(
            public_llm=FakeLLMProvider(responses=[]),
            private_llm=FakeLLMProvider(responses=[]),
            public_embedding=FakeEmbeddingProvider(responses=[]),
            private_embedding=embedding_provider,
            public_vector_store=FakeVectorStoreProvider(
                error=VectorIndexNotConfiguredError("missing")
            ),
            private_vector_store=FakeVectorStoreProvider(
                error=VectorIndexNotConfiguredError("missing")
            ),
        ),
        runtime_security_config=_private_runtime_security_config(),
    )

    with pytest.raises(RetrievalConfigurationError, match="vector index is not configured"):
        service.search(query=query, execution_context=_private_execution_context())


def test_hybrid_search_fuses_keyword_and_vector_candidates(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(
        repository,
        project_id="project-a",
        document_id="doc-a",
        task_id="task-a",
        checksum="checksum-a",
        blocks=[
            _block(
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                block_type="text",
                text="投标保证金为人民币10万元",
            ),
            _block(
                document_id="doc-a",
                page_number=2,
                block_id="p2-b1",
                block_type="text",
                text="投标保证金为人民币10万元",
            ),
        ],
    )
    query = RetrievalQuery(project_id="project-a", query_text="投标保证金", top_k=10)
    keyword_result = RetrievalResult(
        query=query,
        candidates=[
            RetrievalCandidate(
                project_id="project-a",
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                text="投标保证金为人民币10万元",
                block_type="text",
                keyword_score=1.0,
                vector_score=0.0,
                fused_score=1.0,
                retrieval_method=RetrievalMethod.KEYWORD,
            ),
            RetrievalCandidate(
                project_id="project-a",
                document_id="doc-a",
                page_number=2,
                block_id="p2-b1",
                text="投标保证金为人民币10万元",
                block_type="text",
                keyword_score=1.0,
                vector_score=0.0,
                fused_score=1.0,
                retrieval_method=RetrievalMethod.KEYWORD,
            ),
        ],
        total_candidates=2,
    )
    vector_result = RetrievalResult(
        query=query,
        candidates=[
            RetrievalCandidate(
                project_id="project-a",
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                text="投标保证金为人民币10万元",
                block_type="text",
                keyword_score=0.0,
                vector_score=0.8,
                fused_score=0.8,
                retrieval_method=RetrievalMethod.VECTOR,
            )
        ],
        total_candidates=1,
    )
    hybrid_service = HybridRetrievalService(
        keyword_retrieval_service=FakeKeywordRetrievalService(result=keyword_result),
        vector_retrieval_service=VectorRetrievalService(
            repository=repository,
            provider_registry=ProviderRegistry(
                public_llm=FakeLLMProvider(responses=[]),
                private_llm=FakeLLMProvider(responses=[]),
                public_embedding=FakeEmbeddingProvider(responses=[]),
                private_embedding=FakeEmbeddingProvider(
                    responses=[
                        EmbeddingResponse(
                            model_name="fake-embedding",
                            vectors=((0.1, 0.2, 0.3),),
                        )
                    ]
                ),
                public_vector_store=FakeVectorStoreProvider(result=vector_result),
                private_vector_store=FakeVectorStoreProvider(result=vector_result),
            ),
            runtime_security_config=_private_runtime_security_config(),
        ),
        config=HybridRetrievalConfig(keyword_weight=0.6, vector_weight=0.4),
    )

    result = hybrid_service.search(query=query, execution_context=_private_execution_context())

    assert [candidate.block_id for candidate in result.candidates] == ["p1-b1", "p2-b1"]
    first = result.candidates[0]
    assert first.retrieval_method is RetrievalMethod.HYBRID
    assert first.keyword_score == 1.0
    assert first.vector_score == 0.8
    assert first.fused_score == pytest.approx(0.92)
    assert result.total_candidates == 2


def test_hybrid_search_defaults_to_fail_fast_on_keyword_failure(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(
        repository,
        project_id="project-a",
        document_id="doc-a",
        task_id="task-a",
        checksum="checksum-a",
        blocks=[
            _block(
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                block_type="text",
                text="投标保证金为人民币10万元",
            ),
        ],
    )
    query = RetrievalQuery(project_id="project-a", query_text="投标保证金")
    keyword_error = sqlite3.OperationalError("keyword index offline")
    keyword_service = FakeKeywordRetrievalService(error=keyword_error)
    vector_result = RetrievalResult(
        query=query,
        candidates=[
            RetrievalCandidate(
                project_id="project-a",
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                text="投标保证金为人民币10万元",
                block_type="text",
                keyword_score=0.0,
                vector_score=0.77,
                fused_score=0.77,
                retrieval_method=RetrievalMethod.VECTOR,
            )
        ],
        total_candidates=1,
    )
    hybrid_service = HybridRetrievalService(
        keyword_retrieval_service=keyword_service,
        vector_retrieval_service=VectorRetrievalService(
            repository=repository,
            provider_registry=ProviderRegistry(
                public_llm=FakeLLMProvider(responses=[]),
                private_llm=FakeLLMProvider(responses=[]),
                public_embedding=FakeEmbeddingProvider(responses=[]),
                private_embedding=FakeEmbeddingProvider(
                    responses=[
                        EmbeddingResponse(
                            model_name="fake-embedding",
                            vectors=((0.1, 0.2, 0.3),),
                        )
                    ]
                ),
                public_vector_store=FakeVectorStoreProvider(result=vector_result),
                private_vector_store=FakeVectorStoreProvider(result=vector_result),
            ),
            runtime_security_config=_private_runtime_security_config(),
        ),
    )

    with pytest.raises(RetrievalProviderError, match="keyword retrieval failed"):
        hybrid_service.search(query=query, execution_context=_private_execution_context())


def test_hybrid_search_allows_partial_when_keyword_side_fails(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _seed_document(
        repository,
        project_id="project-a",
        document_id="doc-a",
        task_id="task-a",
        checksum="checksum-a",
        blocks=[
            _block(
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                block_type="text",
                text="投标保证金为人民币10万元",
            ),
        ],
    )
    query = RetrievalQuery(project_id="project-a", query_text="投标保证金")
    keyword_service = FakeKeywordRetrievalService(
        error=sqlite3.OperationalError("keyword index offline")
    )
    vector_result = RetrievalResult(
        query=query,
        candidates=[
            RetrievalCandidate(
                project_id="project-a",
                document_id="doc-a",
                page_number=1,
                block_id="p1-b1",
                text="投标保证金为人民币10万元",
                block_type="text",
                keyword_score=0.0,
                vector_score=0.77,
                fused_score=0.77,
                retrieval_method=RetrievalMethod.VECTOR,
            )
        ],
        total_candidates=1,
    )
    hybrid_service = HybridRetrievalService(
        keyword_retrieval_service=keyword_service,
        vector_retrieval_service=VectorRetrievalService(
            repository=repository,
            provider_registry=ProviderRegistry(
                public_llm=FakeLLMProvider(responses=[]),
                private_llm=FakeLLMProvider(responses=[]),
                public_embedding=FakeEmbeddingProvider(responses=[]),
                private_embedding=FakeEmbeddingProvider(
                    responses=[
                        EmbeddingResponse(
                            model_name="fake-embedding",
                            vectors=((0.1, 0.2, 0.3),),
                        )
                    ]
                ),
                public_vector_store=FakeVectorStoreProvider(result=vector_result),
                private_vector_store=FakeVectorStoreProvider(result=vector_result),
            ),
            runtime_security_config=_private_runtime_security_config(),
        ),
        config=HybridRetrievalConfig(
            keyword_weight=0.5,
            vector_weight=0.5,
            failure_policy=HybridFailurePolicy.ALLOW_PARTIAL,
        ),
    )

    result = hybrid_service.search(query=query, execution_context=_private_execution_context())

    assert [candidate.block_id for candidate in result.candidates] == ["p1-b1"]
    candidate = result.candidates[0]
    assert candidate.retrieval_method is RetrievalMethod.VECTOR
    assert candidate.keyword_score == 0.0
    assert candidate.vector_score == 0.77
    assert candidate.fused_score == pytest.approx(0.385)


def _hybrid_candidate(
    *,
    block_id: str,
    text: str,
    project_id: str = "project-a",
    document_id: str = "doc-a",
    page_number: int = 1,
    keyword_score: float = 0.0,
    vector_score: float = 0.0,
    fused_score: float = 0.0,
) -> RetrievalCandidate:
    return RetrievalCandidate(
        project_id=project_id,
        document_id=document_id,
        page_number=page_number,
        block_id=block_id,
        text=text,
        block_type="text",
        keyword_score=keyword_score,
        vector_score=vector_score,
        fused_score=fused_score,
        retrieval_method=RetrievalMethod.HYBRID,
    )
