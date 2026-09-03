"""Provider contracts for model-backed workflow steps."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from domain import DeploymentMode, ExecutionContext
from domain.document import ParseDocumentRequest, ParseDocumentResult
from domain.retrieval import RetrievalCandidate, RetrievalQuery, RetrievalResult


@dataclass(frozen=True, slots=True)
class EmbeddingRequest:
    execution_context: ExecutionContext
    input_texts: tuple[str, ...]
    model_name: str

    @property
    def texts(self) -> tuple[str, ...]:
        return self.input_texts


@dataclass(frozen=True, slots=True)
class EmbeddingResponse:
    model_name: str
    vectors: tuple[tuple[float, ...], ...]
    input_tokens: int = 0
    latency_ms: int = 0


@dataclass(frozen=True, slots=True)
class TraceEvent:
    execution_context: ExecutionContext
    name: str
    attributes: dict[str, str | int | bool] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LLMRequest:
    execution_context: ExecutionContext
    system_prompt: str
    user_prompt: str
    model_name: str
    response_schema: dict[str, Any] = field(default_factory=dict)
    prompt_version: str = ""
    response_schema_name: str = ""
    response_schema_json: dict[str, Any] | None = None
    temperature: float = 0.0
    timeout_seconds: float = 30.0
    max_output_tokens: int = 4096


@dataclass(frozen=True, slots=True)
class LLMResponse:
    content: str
    model_name: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int = 0


class EmbeddingProvider(Protocol):
    """Protocol for model-backed embedding providers."""

    @property
    def model_name(self) -> str:
        """Stable embedding model name for audit metadata."""

    @property
    def endpoint(self) -> str:
        """Provider endpoint used for network policy validation."""

    def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        """Return one embedding vector per input text."""


class LLMProvider(Protocol):
    """Protocol implemented by public or private LLM providers."""

    @property
    def provider_name(self) -> str:
        """Stable provider name for audit metadata."""

    def generate(self, request: LLMRequest) -> LLMResponse:
        """Run a structured completion request."""


class KeywordSearchProvider(Protocol):
    """Protocol for project-scoped lexical search providers."""

    def search(self, *, query: RetrievalQuery) -> list[RetrievalCandidate]:
        """Return keyword-scored candidates for a project query."""


class VectorStoreProvider(Protocol):
    """Protocol for project-scoped vector retrieval providers."""

    @property
    def endpoint(self) -> str:
        """Vector store endpoint used for network policy validation."""

    def search(
        self,
        *,
        request: RetrievalQuery,
        execution_context: ExecutionContext,
        query_vector: tuple[float, ...],
    ) -> RetrievalResult:
        """Return vector-scored candidates for a project query."""


class TraceProvider(Protocol):
    """Protocol for metadata-only trace providers."""

    @property
    def provider_name(self) -> str:
        """Stable trace provider name for audit metadata."""

    @property
    def endpoint(self) -> str:
        """Trace endpoint used for startup security validation."""

    def emit(self, event: TraceEvent) -> None:
        """Record a metadata-only trace event without affecting the business path."""


class DocumentParserProvider(Protocol):
    """Protocol for local or private document parsing providers."""

    @property
    def parser_name(self) -> str:
        """Stable parser implementation name for audit metadata."""

    @property
    def parser_version(self) -> str:
        """Stable parser implementation version for audit metadata."""

    @property
    def endpoint(self) -> str:
        """Configured provider endpoint used by security validation."""

    def parse(
        self,
        *,
        request: ParseDocumentRequest,
        execution_context: ExecutionContext,
    ) -> ParseDocumentResult:
        """Parse a document into page blocks and tables."""


class OCRProvider(Protocol):
    """Protocol for OCR providers that produce structured page text."""

    @property
    def provider_name(self) -> str:
        """Stable provider name for audit metadata."""

    @property
    def provider_version(self) -> str:
        """Stable provider version for audit metadata."""

    @property
    def endpoint(self) -> str:
        """Configured provider endpoint used by security validation."""

    def recognize(
        self,
        *,
        request: Any,
        execution_context: ExecutionContext,
    ) -> Any:
        """Return OCR text or layout metadata in a serializable shape."""


class ProviderError(RuntimeError):
    """Base exception for provider failures."""


class ProviderTimeoutError(ProviderError):
    """Raised when a provider call exceeds the configured timeout."""


class VectorIndexNotConfiguredError(ProviderError):
    """Raised when a vector store has no usable index for the query."""


@dataclass(frozen=True, slots=True)
class ProviderRegistry:
    """Startup-injected provider registry."""

    public_llm: LLMProvider
    private_llm: LLMProvider | None = None
    public_embedding: EmbeddingProvider | None = None
    private_embedding: EmbeddingProvider | None = None
    public_vector_store: VectorStoreProvider | None = None
    private_vector_store: VectorStoreProvider | None = None
    public_trace: TraceProvider | None = None
    private_trace: TraceProvider | None = None
    public_document_parser: DocumentParserProvider | None = None
    private_document_parser: DocumentParserProvider | None = None
    public_ocr: OCRProvider | None = None
    private_ocr: OCRProvider | None = None
    embedding: EmbeddingProvider | None = None
    vector_store: VectorStoreProvider | None = None
    trace: TraceProvider | None = None
    document_parser: DocumentParserProvider | None = None
    ocr: OCRProvider | None = None

    def llm_for(self, context: ExecutionContext) -> LLMProvider:
        if context.mode == DeploymentMode.PRIVATE:
            if self.private_llm is None:
                raise ProviderError("private LLM provider is required for PRIVATE execution mode")
            return self.private_llm
        return self.public_llm

    def embedding_for(self, context: ExecutionContext) -> EmbeddingProvider:
        if context.mode == DeploymentMode.PRIVATE:
            if self.private_embedding is not None:
                return self.private_embedding
        else:
            if self.public_embedding is not None:
                return self.public_embedding
        if self.embedding is not None:
            return self.embedding
        raise ProviderError("embedding provider is required for retrieval")

    def vector_store_for(self, context: ExecutionContext) -> VectorStoreProvider:
        if context.mode == DeploymentMode.PRIVATE:
            if self.private_vector_store is not None:
                return self.private_vector_store
        else:
            if self.public_vector_store is not None:
                return self.public_vector_store
        if self.vector_store is not None:
            return self.vector_store
        raise ProviderError("vector store provider is required for retrieval")

    def trace_for(self, context: ExecutionContext) -> TraceProvider:
        if context.mode == DeploymentMode.PRIVATE:
            if self.private_trace is not None:
                return self.private_trace
        else:
            if self.public_trace is not None:
                return self.public_trace
        if self.trace is not None:
            return self.trace
        raise ProviderError("trace provider is not configured")

    def document_parser_for(self, context: ExecutionContext) -> DocumentParserProvider:
        if context.mode == DeploymentMode.PRIVATE:
            if self.private_document_parser is not None:
                return self.private_document_parser
        else:
            if self.public_document_parser is not None:
                return self.public_document_parser
        if self.document_parser is not None:
            return self.document_parser
        raise ProviderError("document parser provider is required for document parsing")

    def ocr_for(self, context: ExecutionContext) -> OCRProvider:
        if context.mode == DeploymentMode.PRIVATE:
            if self.private_ocr is not None:
                return self.private_ocr
        else:
            if self.public_ocr is not None:
                return self.public_ocr
        if self.ocr is not None:
            return self.ocr
        raise ProviderError("ocr provider is required for OCR execution")
