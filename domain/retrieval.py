"""Retrieval query, candidate, and result models."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RetrievalMethod(StrEnum):
    KEYWORD = "keyword"
    VECTOR = "vector"
    HYBRID = "hybrid"


class RetrievalQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    query_text: str = Field(min_length=1)
    top_k: int = Field(default=10, ge=1, le=50)
    document_id: str | None = None
    page_number: int | None = None
    block_type: str | None = None
    document_ids: list[str] = Field(default_factory=list)
    block_types: list[str] = Field(default_factory=list)

    @field_validator("query_text")
    @classmethod
    def _query_text_not_blank(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("query_text must not be blank")
        return normalized


class RetrievalCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    document_id: str
    page_number: int = Field(ge=1)
    block_id: str
    text: str
    block_type: str
    keyword_score: float
    vector_score: float
    fused_score: float
    retrieval_method: RetrievalMethod


class RetrievalResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: RetrievalQuery
    candidates: list[RetrievalCandidate] = Field(default_factory=list)
    total_candidates: int = Field(default=0, ge=0)
