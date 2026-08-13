from __future__ import annotations

import pytest
from pydantic import ValidationError

from domain import RetrievalCandidate, RetrievalMethod, RetrievalQuery, RetrievalResult


def test_retrieval_query_strips_and_validates_query_text() -> None:
    query = RetrievalQuery(project_id="project-a", query_text="  投标保证金  ")

    assert query.query_text == "投标保证金"

    with pytest.raises(ValidationError):
        RetrievalQuery(project_id="project-a", query_text="   ")


def test_retrieval_query_rejects_invalid_top_k() -> None:
    with pytest.raises(ValidationError):
        RetrievalQuery(project_id="project-a", query_text="投标保证金", top_k=0)

    with pytest.raises(ValidationError):
        RetrievalQuery(project_id="project-a", query_text="投标保证金", top_k=51)


def test_retrieval_candidate_requires_valid_page_number() -> None:
    with pytest.raises(ValidationError):
        RetrievalCandidate(
            project_id="project-a",
            document_id="doc-a",
            page_number=0,
            block_id="p0-b1",
            text="投标保证金",
            block_type="text",
            keyword_score=1.0,
            vector_score=0.0,
            fused_score=1.0,
            retrieval_method=RetrievalMethod.KEYWORD,
        )


def test_retrieval_result_defaults_candidates() -> None:
    query = RetrievalQuery(project_id="project-a", query_text="投标保证金")
    result = RetrievalResult(query=query)

    assert result.candidates == []
    assert result.total_candidates == 0
