"""Provider interfaces and registries."""

from .document_parser import DocumentParserError, LocalDocumentParserProvider
from .embedding import LocalHashEmbeddingProvider
from .fake import FakeOCRProvider, FakeOCRRequest, FakeOCRResponse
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

__all__ = [
    "DocumentParserError",
    "DocumentParserProvider",
    "EmbeddingProvider",
    "EmbeddingRequest",
    "EmbeddingResponse",
    "FakeOCRProvider",
    "FakeOCRRequest",
    "FakeOCRResponse",
    "HttpOCRProviderAdapter",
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
    "ProviderError",
    "ProviderRegistry",
    "ProviderTimeoutError",
    "build_ocr_provider_from_environment",
    "VectorIndexNotConfiguredError",
    "VectorStoreProvider",
]
