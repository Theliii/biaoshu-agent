"""Project-scoped retrieval over parsed document blocks."""

from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from application.security_validation import RuntimeSecurityConfig, validate_task_security
from domain import (
    ExecutionContext,
    ParsedDocumentBlock,
    PolicyEngine,
    ProviderKind,
    RetrievalCandidate,
    RetrievalMethod,
    RetrievalQuery,
    RetrievalResult,
)
from infrastructure.document_repository import DocumentRepository
from providers import (
    EmbeddingRequest,
    ProviderError,
    ProviderRegistry,
    VectorIndexNotConfiguredError,
)


class RetrievalConfigurationError(RuntimeError):
    """Raised when vector retrieval dependencies are not configured."""


class RetrievalProviderError(RuntimeError):
    """Raised when an injected retrieval provider fails."""


class RetrievalSecurityError(RuntimeError):
    """Raised when policy or runtime security denies retrieval."""


class KeywordRetrievalService(Protocol):
    def search(self, *, query: RetrievalQuery) -> RetrievalResult:
        """Return keyword-ranked retrieval results for the given query."""


class HybridSearchService(Protocol):
    def search(
        self,
        *,
        query: RetrievalQuery,
        execution_context: ExecutionContext,
    ) -> RetrievalResult:
        """Return hybrid retrieval results for the given query."""


class HybridFailurePolicy(StrEnum):
    """Failure behavior when one side of hybrid retrieval fails."""

    FAIL_FAST = "fail_fast"
    ALLOW_PARTIAL = "allow_partial"


@dataclass(frozen=True, slots=True)
class HybridRetrievalConfig:
    """Configuration for deterministic hybrid score fusion."""

    keyword_weight: float = 0.5
    vector_weight: float = 0.5
    failure_policy: HybridFailurePolicy = HybridFailurePolicy.FAIL_FAST

    def __post_init__(self) -> None:
        if not math.isfinite(self.keyword_weight) or self.keyword_weight < 0.0:
            raise ValueError("keyword_weight must be a finite non-negative number")
        if not math.isfinite(self.vector_weight) or self.vector_weight < 0.0:
            raise ValueError("vector_weight must be a finite non-negative number")
        if self.keyword_weight == 0.0 and self.vector_weight == 0.0:
            raise ValueError("at least one hybrid retrieval weight must be greater than zero")
        if self.failure_policy not in (
            HybridFailurePolicy.FAIL_FAST,
            HybridFailurePolicy.ALLOW_PARTIAL,
        ):
            raise ValueError("failure_policy must be a supported HybridFailurePolicy")


@dataclass(frozen=True, slots=True)
class DocumentRetrievalService:
    repository: DocumentRepository

    def search(self, *, query: RetrievalQuery) -> RetrievalResult:
        blocks = self.repository.list_blocks(
            project_id=query.project_id,
            document_id=query.document_id,
            page_number=query.page_number,
            block_type=query.block_type,
        )
        normalized_query = _normalize_text(query.query_text)
        matched_candidates = [
            _candidate_from_block(
                project_id=query.project_id,
                block=block,
                query_text=normalized_query,
            )
            for block in blocks
            if normalized_query in _normalize_text(block.text)
        ]
        matched_candidates.sort(
            key=lambda candidate: (
                -candidate.fused_score,
                candidate.page_number,
                candidate.block_id,
            )
        )
        limited_candidates = matched_candidates[: query.top_k]
        return RetrievalResult(
            query=query,
            candidates=limited_candidates,
            total_candidates=len(matched_candidates),
        )


@dataclass(frozen=True, slots=True)
class VectorRetrievalService:
    repository: DocumentRepository
    provider_registry: ProviderRegistry
    runtime_security_config: RuntimeSecurityConfig
    policy_engine: PolicyEngine = field(default_factory=PolicyEngine)

    def search(
        self,
        *,
        query: RetrievalQuery,
        execution_context: ExecutionContext,
    ) -> RetrievalResult:
        if query.project_id != execution_context.project_id:
            raise RetrievalSecurityError("query project_id must match execution context project_id")
        try:
            embedding_provider = self.provider_registry.embedding_for(execution_context)
            vector_store = self.provider_registry.vector_store_for(execution_context)
        except ProviderError as exc:
            raise RetrievalConfigurationError(str(exc)) from exc
        self._authorize_vector_retrieval(
            execution_context,
            embedding_endpoint=embedding_provider.endpoint,
            vector_store_endpoint=vector_store.endpoint,
        )
        try:
            embedding_response = embedding_provider.embed(
                EmbeddingRequest(
                    execution_context=execution_context,
                    input_texts=(query.query_text,),
                    model_name=embedding_provider.model_name,
                )
            )
        except (ProviderError, RuntimeError, ValueError) as exc:
            raise RetrievalProviderError("embedding provider failed") from exc
        if len(embedding_response.vectors) != 1:
            raise RetrievalProviderError("embedding provider returned an invalid vector count")
        query_vector = embedding_response.vectors[0]
        if not query_vector:
            raise RetrievalProviderError("embedding provider returned an empty query vector")
        try:
            raw_result = vector_store.search(
                request=query,
                execution_context=execution_context,
                query_vector=query_vector,
            )
        except VectorIndexNotConfiguredError as exc:
            raise RetrievalConfigurationError("vector index is not configured") from exc
        except ProviderError as exc:
            raise RetrievalProviderError("vector store provider failed") from exc
        candidates = [
            candidate
            for raw_candidate in raw_result.candidates
            if (candidate := self._validated_vector_candidate(query, raw_candidate)) is not None
        ]
        candidates.sort(
            key=lambda candidate: (
                -candidate.vector_score,
                candidate.page_number,
                candidate.block_id,
            )
        )
        limited_candidates = candidates[: query.top_k]
        return RetrievalResult(
            query=query,
            candidates=limited_candidates,
            total_candidates=len(candidates),
        )

    def _authorize_vector_retrieval(
        self,
        execution_context: ExecutionContext,
        *,
        embedding_endpoint: str,
        vector_store_endpoint: str,
    ) -> None:
        result = validate_task_security(
            config=self.runtime_security_config,
            context=execution_context,
        )
        if not result.allowed:
            codes = ",".join(violation.code.value for violation in result.violations)
            raise RetrievalSecurityError(codes)
        for provider_kind, endpoint in (
            (ProviderKind.EMBEDDING, embedding_endpoint),
            (ProviderKind.VECTOR_STORE, vector_store_endpoint),
        ):
            decision = self.policy_engine.authorize_provider(
                context=execution_context,
                provider_kind=provider_kind,
            )
            if not decision.allowed:
                code = decision.error.code.value if decision.error is not None else "POLICY_DENIED"
                raise RetrievalSecurityError(code)
            if not endpoint.strip():
                raise RetrievalConfigurationError("vector retrieval provider endpoint is missing")
            if endpoint not in self._configured_provider_endpoints(provider_kind):
                raise RetrievalConfigurationError(
                    "vector retrieval provider endpoint is not configured for runtime security"
                )

    def _configured_provider_endpoints(self, provider_kind: ProviderKind) -> set[str]:
        return {
            provider.endpoint
            for provider in self.runtime_security_config.providers
            if provider.kind is provider_kind
        }

    def _validated_vector_candidate(
        self,
        query: RetrievalQuery,
        candidate: RetrievalCandidate,
    ) -> RetrievalCandidate | None:
        if candidate.project_id != query.project_id:
            return None
        if query.document_id is not None and candidate.document_id != query.document_id:
            return None
        if query.page_number is not None and candidate.page_number != query.page_number:
            return None
        block = self.repository.get_block(
            project_id=query.project_id,
            document_id=candidate.document_id,
            page_number=candidate.page_number,
            block_id=candidate.block_id,
        )
        if block is None:
            return None
        if query.block_type is not None and block.block_type != query.block_type:
            return None
        return RetrievalCandidate(
            project_id=query.project_id,
            document_id=block.document_id,
            page_number=block.page_number,
            block_id=block.block_id,
            text=block.text,
            block_type=block.block_type,
            keyword_score=0.0,
            vector_score=candidate.vector_score,
            fused_score=candidate.vector_score,
            retrieval_method=RetrievalMethod.VECTOR,
        )


@dataclass(frozen=True, slots=True)
class HybridRetrievalService:
    keyword_retrieval_service: KeywordRetrievalService
    vector_retrieval_service: VectorRetrievalService
    config: HybridRetrievalConfig = field(default_factory=HybridRetrievalConfig)

    def search(
        self,
        *,
        query: RetrievalQuery,
        execution_context: ExecutionContext,
    ) -> RetrievalResult:
        if query.project_id != execution_context.project_id:
            raise RetrievalSecurityError("query project_id must match execution context project_id")
        keyword_result = self._search_keyword(query=query)
        vector_result = self._search_vector(query=query, execution_context=execution_context)
        merged_candidates = self._merge_candidates(
            query=query,
            keyword_candidates=keyword_result.candidates if keyword_result is not None else [],
            vector_candidates=vector_result.candidates if vector_result is not None else [],
        )
        merged_candidates.sort(
            key=lambda candidate: (
                -candidate.fused_score,
                candidate.page_number,
                candidate.block_id,
            )
        )
        return RetrievalResult(
            query=query,
            candidates=merged_candidates[: query.top_k],
            total_candidates=len(merged_candidates),
        )

    def _search_keyword(self, *, query: RetrievalQuery) -> RetrievalResult | None:
        try:
            return self.keyword_retrieval_service.search(query=query)
        except sqlite3.Error as exc:
            if self.config.failure_policy is HybridFailurePolicy.ALLOW_PARTIAL:
                return None
            raise RetrievalProviderError("keyword retrieval failed") from exc

    def _search_vector(
        self,
        *,
        query: RetrievalQuery,
        execution_context: ExecutionContext,
    ) -> RetrievalResult | None:
        try:
            return self.vector_retrieval_service.search(
                query=query,
                execution_context=execution_context,
            )
        except (RetrievalConfigurationError, RetrievalProviderError):
            if self.config.failure_policy is HybridFailurePolicy.ALLOW_PARTIAL:
                return None
            raise

    def _merge_candidates(
        self,
        *,
        query: RetrievalQuery,
        keyword_candidates: list[RetrievalCandidate],
        vector_candidates: list[RetrievalCandidate],
    ) -> list[RetrievalCandidate]:
        by_block_id: dict[str, RetrievalCandidate] = {}
        for candidate in keyword_candidates:
            if candidate.project_id == query.project_id:
                by_block_id[candidate.block_id] = self._fused_candidate(
                    query=query,
                    keyword_candidate=candidate,
                    vector_candidate=None,
                )
        for candidate in vector_candidates:
            if candidate.project_id != query.project_id:
                continue
            keyword_candidate = by_block_id.get(candidate.block_id)
            by_block_id[candidate.block_id] = self._fused_candidate(
                query=query,
                keyword_candidate=keyword_candidate,
                vector_candidate=candidate,
            )
        return list(by_block_id.values())

    def _fused_candidate(
        self,
        *,
        query: RetrievalQuery,
        keyword_candidate: RetrievalCandidate | None,
        vector_candidate: RetrievalCandidate | None,
    ) -> RetrievalCandidate:
        source = vector_candidate if vector_candidate is not None else keyword_candidate
        if source is None:
            raise RetrievalProviderError("hybrid retrieval candidate is missing")
        keyword_score = keyword_candidate.keyword_score if keyword_candidate is not None else 0.0
        vector_score = vector_candidate.vector_score if vector_candidate is not None else 0.0
        fused_score = (
            self.config.keyword_weight * keyword_score + self.config.vector_weight * vector_score
        )
        retrieval_method = _hybrid_method(
            has_keyword=keyword_candidate is not None,
            has_vector=vector_candidate is not None,
        )
        return RetrievalCandidate(
            project_id=query.project_id,
            document_id=source.document_id,
            page_number=source.page_number,
            block_id=source.block_id,
            text=source.text,
            block_type=source.block_type,
            keyword_score=keyword_score,
            vector_score=vector_score,
            fused_score=fused_score,
            retrieval_method=retrieval_method,
        )


def _hybrid_method(*, has_keyword: bool, has_vector: bool) -> RetrievalMethod:
    if has_keyword and has_vector:
        return RetrievalMethod.HYBRID
    if has_vector:
        return RetrievalMethod.VECTOR
    return RetrievalMethod.KEYWORD


def _candidate_from_block(
    *,
    project_id: str,
    block: ParsedDocumentBlock,
    query_text: str,
) -> RetrievalCandidate:
    keyword_score = _keyword_score(query_text=query_text, text=block.text)
    return RetrievalCandidate(
        project_id=project_id,
        document_id=block.document_id,
        page_number=block.page_number,
        block_id=block.block_id,
        text=block.text,
        block_type=block.block_type,
        keyword_score=keyword_score,
        vector_score=0.0,
        fused_score=keyword_score,
        retrieval_method=RetrievalMethod.KEYWORD,
    )


def _keyword_score(*, query_text: str, text: str) -> float:
    if not query_text:
        return 0.0
    return 1.0 if query_text in _normalize_text(text) else 0.0


def _normalize_text(value: str) -> str:
    normalized = re.sub(r"\s+", " ", value.strip().lower())
    return normalized
