"""Fake document parser provider for tests only."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from threading import Lock

from domain import ExecutionContext
from domain.document import ParseDocumentRequest, ParseDocumentResult

from .document_parser import DocumentParserError


@dataclass
class FakeParserProvider:
    responses: Sequence[ParseDocumentResult | DocumentParserError]
    parser_name: str = "fake-parser"
    parser_version: str = "test-only"
    endpoint: str = "local://fake-parser"
    repeat_last: bool = True
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        self.responses = tuple(self.responses)
        self.requests: list[ParseDocumentRequest] = []
        self._index = 0
        self._last_response: ParseDocumentResult | DocumentParserError | None = (
            self.responses[-1] if self.responses else None
        )

    def parse(
        self,
        *,
        request: ParseDocumentRequest,
        execution_context: ExecutionContext,
    ) -> ParseDocumentResult:
        with self._lock:
            self.requests.append(request)
            if self._index < len(self.responses):
                outcome = self.responses[self._index]
                self._index += 1
                self._last_response = outcome
            elif self.repeat_last and self._last_response is not None:
                outcome = self._last_response
            else:
                raise RuntimeError("FakeParserProvider has no more responses")
        if isinstance(outcome, DocumentParserError):
            raise outcome
        return outcome
