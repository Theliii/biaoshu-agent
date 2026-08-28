"""Deterministic, network-free providers for Contract-based task tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from threading import Lock

from domain import ProviderFailureClass
from domain.provider_contract import (
    ContractProvider,
    ProviderCallContext,
    ProviderContractError,
)


class FakeProviderBehavior(StrEnum):
    SUCCESS = "SUCCESS"
    TIMEOUT = "TIMEOUT"
    TRANSIENT_FAILURE = "TRANSIENT_FAILURE"
    PERMANENT_FAILURE = "PERMANENT_FAILURE"
    INVALID_RESPONSE = "INVALID_RESPONSE"
    POLICY_DENIED = "POLICY_DENIED"
    CANCELLED = "CANCELLED"


@dataclass(slots=True)
class _FakeContractProvider:
    behavior: FakeProviderBehavior = FakeProviderBehavior.SUCCESS
    provider_name: str = "fake-contract"
    endpoint: str = "local://fake-contract"
    calls: int = field(default=0, init=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    def _begin_call(self, context: ProviderCallContext) -> None:
        if context.timeout_seconds <= 0:
            raise ProviderContractError("PROVIDER_TIMEOUT", ProviderFailureClass.TIMEOUT)
        with self._lock:
            self.calls += 1
        failures = {
            FakeProviderBehavior.TIMEOUT: ("PROVIDER_TIMEOUT", ProviderFailureClass.TIMEOUT),
            FakeProviderBehavior.TRANSIENT_FAILURE: (
                "PROVIDER_UNAVAILABLE",
                ProviderFailureClass.TRANSIENT,
            ),
            FakeProviderBehavior.PERMANENT_FAILURE: (
                "PROVIDER_FAILED",
                ProviderFailureClass.PERMANENT,
            ),
            FakeProviderBehavior.POLICY_DENIED: (
                "PROVIDER_POLICY_DENIED",
                ProviderFailureClass.POLICY_DENIED,
            ),
            FakeProviderBehavior.CANCELLED: (
                "PROVIDER_CANCELLED",
                ProviderFailureClass.CANCELLED,
            ),
        }
        failure = failures.get(self.behavior)
        if failure is not None:
            raise ProviderContractError(failure[0], failure[1])

    def _invalid_response(self) -> ProviderContractError:
        return ProviderContractError(
            "PROVIDER_INVALID_RESPONSE",
            ProviderFailureClass.PERMANENT,
        )


@dataclass(slots=True)
class FakeOCRContractProvider(_FakeContractProvider):
    provider_name: str = "fake-ocr-contract"
    endpoint: str = "local://fake-ocr-contract"

    def call(
        self,
        *,
        payload: dict[str, object],
        context: ProviderCallContext,
    ) -> dict[str, object]:
        self._begin_call(context)
        if self.behavior is FakeProviderBehavior.INVALID_RESPONSE:
            raise self._invalid_response()
        document_id = payload.get("document_id")
        if not isinstance(document_id, str) or not document_id:
            raise ProviderContractError("PROVIDER_INVALID_INPUT", ProviderFailureClass.PERMANENT)
        return {
            "document_id": document_id,
            "pages": [
                {
                    "page_number": 1,
                    "blocks": [{"block_id": "fake-block-1", "text": "synthetic OCR text"}],
                }
            ],
        }


@dataclass(slots=True)
class FakeLLMContractProvider(_FakeContractProvider):
    provider_name: str = "fake-llm-contract"
    endpoint: str = "local://fake-llm-contract"
    result: dict[str, object] = field(default_factory=lambda: {"decision": "REVIEW_REQUIRED"})

    def call(
        self,
        *,
        payload: dict[str, object],
        context: ProviderCallContext,
    ) -> dict[str, object]:
        self._begin_call(context)
        if self.behavior is FakeProviderBehavior.INVALID_RESPONSE or not isinstance(
            self.result, dict
        ):
            raise self._invalid_response()
        return {"result": dict(self.result)}


@dataclass(slots=True)
class FakeEmbeddingContractProvider(_FakeContractProvider):
    provider_name: str = "fake-embedding-contract"
    endpoint: str = "local://fake-embedding-contract"
    dimension: int = 4

    def __post_init__(self) -> None:
        if self.dimension <= 0:
            raise ValueError("dimension must be positive")

    def call(
        self,
        *,
        payload: dict[str, object],
        context: ProviderCallContext,
    ) -> dict[str, object]:
        self._begin_call(context)
        texts = payload.get("texts")
        if not isinstance(texts, list) or not all(isinstance(text, str) for text in texts):
            raise ProviderContractError("PROVIDER_INVALID_INPUT", ProviderFailureClass.PERMANENT)
        if self.behavior is FakeProviderBehavior.INVALID_RESPONSE:
            raise self._invalid_response()
        vectors = [[0.0] * self.dimension for _ in texts]
        return {"dimension": self.dimension, "vectors": vectors}


@dataclass(frozen=True, slots=True)
class FakeProviderRegistry:
    ocr: ContractProvider = field(default_factory=FakeOCRContractProvider)
    llm: ContractProvider = field(default_factory=FakeLLMContractProvider)
    embedding: ContractProvider = field(default_factory=FakeEmbeddingContractProvider)

    def for_operation(self, operation: str) -> ContractProvider:
        providers: dict[str, ContractProvider] = {
            "ocr": self.ocr,
            "llm": self.llm,
            "embedding": self.embedding,
        }
        try:
            return providers[operation]
        except KeyError as exc:
            raise ProviderContractError(
                "PROVIDER_OPERATION_NOT_CONFIGURED",
                ProviderFailureClass.PERMANENT,
            ) from exc


__all__ = [
    "FakeEmbeddingContractProvider",
    "FakeLLMContractProvider",
    "FakeOCRContractProvider",
    "FakeProviderBehavior",
    "FakeProviderRegistry",
]
