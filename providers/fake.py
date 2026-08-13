"""Fake provider implementations for tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock

from .interfaces import EmbeddingRequest, EmbeddingResponse, LLMRequest, LLMResponse


@dataclass(slots=True)
class FakeLLMProvider:
    responses: list[LLMResponse | Exception]
    provider_name: str = "fake-llm"
    requests: list[LLMRequest] = field(default_factory=list)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _index: int = field(default=0, init=False, repr=False)

    def complete(self, request: LLMRequest) -> LLMResponse:
        with self._lock:
            self.requests.append(request)
            if self._index >= len(self.responses):
                raise RuntimeError("FakeLLMProvider has no more responses")
            response = self.responses[self._index]
            self._index += 1

        if isinstance(response, Exception):
            raise response
        return response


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
