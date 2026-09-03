"""Local vector store providers for retrieval wiring."""

from __future__ import annotations

import math
from dataclasses import dataclass

from domain import ExecutionContext
from domain.retrieval import RetrievalCandidate, RetrievalMethod, RetrievalQuery, RetrievalResult
from infrastructure import DocumentRepository

from .interfaces import EmbeddingProvider, EmbeddingRequest, ProviderError


@dataclass(frozen=True, slots=True)
class InMemoryVectorStoreProvider:
    """Development/test vector store backed by parsed blocks in SQLite."""

    repository: DocumentRepository
    embedding_provider: EmbeddingProvider
    dimensions: int
    endpoint: str = "local://in-memory-vector-store"

    def __post_init__(self) -> None:
        if self.dimensions <= 0:
            raise ValueError("dimensions must be positive")

    def search(
        self,
        *,
        request: RetrievalQuery,
        execution_context: ExecutionContext,
        query_vector: tuple[float, ...],
    ) -> RetrievalResult:
        if len(query_vector) != self.dimensions:
            raise ProviderError("query vector dimension does not match vector store dimension")
        blocks = self.repository.list_blocks(
            project_id=request.project_id,
            document_id=request.document_id,
            page_number=request.page_number,
            block_type=request.block_type,
        )
        block_texts = tuple(block.text for block in blocks)
        if not block_texts:
            return RetrievalResult(query=request, candidates=[], total_candidates=0)
        embeddings = self.embedding_provider.embed(
            EmbeddingRequest(
                execution_context=execution_context,
                input_texts=block_texts,
                model_name=self.embedding_provider.model_name,
            )
        )
        if len(embeddings.vectors) != len(blocks):
            raise ProviderError("embedding provider returned an invalid vector count")
        candidates: list[RetrievalCandidate] = []
        for block, vector in zip(blocks, embeddings.vectors, strict=True):
            if len(vector) != self.dimensions:
                raise ProviderError(
                    "indexed vector dimension does not match vector store dimension"
                )
            score = _cosine_similarity(query_vector, vector)
            candidates.append(
                RetrievalCandidate(
                    project_id=request.project_id,
                    document_id=block.document_id,
                    page_number=block.page_number,
                    block_id=block.block_id,
                    text=block.text,
                    block_type=block.block_type,
                    keyword_score=0.0,
                    vector_score=score,
                    fused_score=score,
                    retrieval_method=RetrievalMethod.VECTOR,
                )
            )
        candidates.sort(
            key=lambda candidate: (
                -candidate.vector_score,
                candidate.page_number,
                candidate.block_id,
            )
        )
        return RetrievalResult(
            query=request,
            candidates=candidates[: request.top_k],
            total_candidates=len(candidates),
        )


def _cosine_similarity(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return sum(
        left_value * right_value for left_value, right_value in zip(left, right, strict=True)
    ) / (left_norm * right_norm)
