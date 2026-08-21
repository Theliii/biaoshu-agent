"""Fake provider implementations for tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock

from domain import ExecutionContext
from domain.document import OcrPageText
from domain.retrieval import RetrievalQuery, RetrievalResult

from .interfaces import EmbeddingRequest, EmbeddingResponse, LLMRequest, LLMResponse


@dataclass(frozen=True, slots=True)
class FakeOCRRequest:
    document_id: str


@dataclass(frozen=True, slots=True)
class FakeOCRResponse:
    pages: tuple[OcrPageText, ...]


@dataclass(slots=True)
class FakeLLMProvider:
    responses: list[LLMResponse | Exception]
    provider_name: str = "fake-llm"
    repeat_last: bool = False
    requests: list[LLMRequest] = field(default_factory=list)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _index: int = field(default=0, init=False, repr=False)

    def generate(self, request: LLMRequest) -> LLMResponse:
        with self._lock:
            self.requests.append(request)
            if self._index >= len(self.responses):
                if self.repeat_last and self.responses:
                    response = self.responses[-1]
                else:
                    raise RuntimeError("FakeLLMProvider has no more responses")
            else:
                response = self.responses[self._index]
                self._index += 1
        if isinstance(response, Exception):
            raise response
        return response


@dataclass(slots=True)
class FakeOCRProvider:
    responses: list[FakeOCRResponse | Exception]
    provider_name: str = "fake-ocr"
    provider_version: str = "test-only"
    endpoint: str = "local://fake-ocr"
    requests: list[tuple[FakeOCRRequest, ExecutionContext]] = field(default_factory=list)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _index: int = field(default=0, init=False, repr=False)

    def recognize(
        self,
        *,
        request: FakeOCRRequest,
        execution_context: ExecutionContext,
    ) -> FakeOCRResponse:
        with self._lock:
            self.requests.append((request, execution_context))
            if self._index >= len(self.responses):
                raise RuntimeError("FakeOCRProvider has no more responses")
            response = self.responses[self._index]
            self._index += 1
        if isinstance(response, Exception):
            raise response
        return response


@dataclass(slots=True)
class FakeVectorStoreProvider:
    result: RetrievalResult | None = None
    error: Exception | None = None
    endpoint: str = "local://fake-vector-store"
    requests: list[tuple[RetrievalQuery, ExecutionContext, tuple[float, ...]]] = field(
        default_factory=list
    )

    def search(
        self,
        *,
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


@dataclass(slots=True)
class FakeEmbeddingProvider:
    responses: list[EmbeddingResponse | Exception]
    model_name: str = "fake-embedding"
    endpoint: str = "local://fake-embedding"
    requests: list[EmbeddingRequest] = field(default_factory=list)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _index: int = field(default=0, init=False, repr=False)

    def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        with self._lock:
            self.requests.append(request)
            if self._index >= len(self.responses):
                raise RuntimeError("FakeEmbeddingProvider has no more responses")
            response = self.responses[self._index]
            self._index += 1

        if isinstance(response, Exception):
            raise response
        return response
