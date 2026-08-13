"""Local deterministic embedding provider.

This provider is a current-environment fallback for tests and local demos. It performs no
network access and does not claim vendor embedding quality.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass

from .interfaces import EmbeddingRequest, EmbeddingResponse


@dataclass(frozen=True, slots=True)
class LocalHashEmbeddingProvider:
    model_name: str = "local-hash-embedding-v1"
    endpoint: str = "local://embedding"
    dimensions: int = 32

    def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        vectors = tuple(
            _embed_text(text, dimensions=self.dimensions) for text in request.input_texts
        )
        return EmbeddingResponse(
            model_name=self.model_name,
            vectors=vectors,
            input_tokens=sum(len(text.split()) for text in request.input_texts),
        )


def _embed_text(text: str, *, dimensions: int) -> tuple[float, ...]:
    if dimensions <= 0:
        raise ValueError("dimensions must be positive")
    vector = [0.0] * dimensions
    for token in _embedding_tokens(text):
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % dimensions
        sign = 1.0 if digest[4] % 2 == 0 else -1.0
        vector[index] += sign
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        return tuple(0.0 for _ in vector)
    return tuple(value / norm for value in vector)


def _embedding_tokens(text: str) -> tuple[str, ...]:
    normalized = text.strip().lower()
    if not normalized:
        return ()
    tokens: list[str] = []
    current = []
    for char in normalized:
        if char.isascii() and char.isalnum():
            current.append(char)
            continue
        if current:
            tokens.append("".join(current))
            current.clear()
        if not char.isspace():
            tokens.append(char)
    if current:
        tokens.append("".join(current))
    tokens.extend(
        normalized[index : index + 2]
        for index in range(len(normalized) - 1)
        if not normalized[index].isspace() and not normalized[index + 1].isspace()
    )
    return tuple(tokens)
