"""Provider interfaces and registries."""

from .document_parser import DocumentParserError, LocalDocumentParserProvider
from .embedding import LocalHashEmbeddingProvider
from .fake import FakeOCRProvider, FakeOCRRequest, FakeOCRResponse
from .fake_contract import (
    FakeEmbeddingContractProvider,
    FakeLLMContractProvider,
    FakeOCRContractProvider,
    FakeProviderBehavior,
    FakeProviderRegistry,
)
from .interfaces import (
    DocumentParserProvider,
    EmbeddingProvider,
    EmbeddingRequest,
    EmbeddingResponse,
    KeywordSearchProvider,
    LLMProvider,
    LLMRequest,
    LLMResponse,
    OCRProvider,
    ProviderError,
    ProviderRegistry,
    ProviderTimeoutError,
    TraceEvent,
    TraceProvider,
    VectorIndexNotConfiguredError,
    VectorStoreProvider,
)
from .ocr_adapter import (
    HttpOCRProviderAdapter,
    OCRProviderConfig,
    OCRProviderError,
    OCRProviderErrorCode,
    OCRRecognitionRequest,
    build_ocr_provider_from_environment,
)
from .requirement_llm import (
    DETERMINISTIC_REQUIREMENT_PROVIDER_ENDPOINT,
    DETERMINISTIC_REQUIREMENT_PROVIDER_NAME,
    DeterministicRequirementLLMProvider,
    build_requirement_llm_provider_from_environment,
)
from .scoring_llm import (
    DETERMINISTIC_SCORING_PROVIDER_ENDPOINT,
    DETERMINISTIC_SCORING_PROVIDER_NAME,
    DeterministicScoringLLMProvider,
    build_scoring_llm_provider_from_environment,
)
from .technical_parameter_llm import (
    DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT,
    DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_NAME,
    DeterministicTechnicalParameterLLMProvider,
    build_technical_parameter_llm_provider_from_environment,
)
from .trace import InMemoryTraceProvider, LoggingTraceProvider, NoopTraceProvider, TraceEventSummary
from .vector_store import InMemoryVectorStoreProvider

__all__ = [
    "DETERMINISTIC_REQUIREMENT_PROVIDER_ENDPOINT",
    "DETERMINISTIC_REQUIREMENT_PROVIDER_NAME",
    "DETERMINISTIC_SCORING_PROVIDER_ENDPOINT",
    "DETERMINISTIC_SCORING_PROVIDER_NAME",
    "DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_ENDPOINT",
    "DETERMINISTIC_TECHNICAL_PARAMETER_PROVIDER_NAME",
    "DeterministicRequirementLLMProvider",
    "DeterministicScoringLLMProvider",
    "DeterministicTechnicalParameterLLMProvider",
    "DocumentParserError",
    "DocumentParserProvider",
    "EmbeddingProvider",
    "EmbeddingRequest",
    "EmbeddingResponse",
    "FakeOCRProvider",
    "FakeOCRRequest",
    "FakeOCRResponse",
    "FakeEmbeddingContractProvider",
    "FakeLLMContractProvider",
    "FakeOCRContractProvider",
    "FakeProviderBehavior",
    "FakeProviderRegistry",
    "HttpOCRProviderAdapter",
    "InMemoryTraceProvider",
    "InMemoryVectorStoreProvider",
    "KeywordSearchProvider",
    "LLMProvider",
    "LLMRequest",
    "LLMResponse",
    "OCRProvider",
    "OCRProviderConfig",
    "OCRProviderError",
    "OCRProviderErrorCode",
    "OCRRecognitionRequest",
    "LocalDocumentParserProvider",
    "LocalHashEmbeddingProvider",
    "LoggingTraceProvider",
    "NoopTraceProvider",
    "ProviderError",
    "ProviderRegistry",
    "ProviderTimeoutError",
    "TraceEvent",
    "TraceEventSummary",
    "TraceProvider",
    "build_ocr_provider_from_environment",
    "build_requirement_llm_provider_from_environment",
    "build_scoring_llm_provider_from_environment",
    "build_technical_parameter_llm_provider_from_environment",
    "VectorIndexNotConfiguredError",
    "VectorStoreProvider",
]
