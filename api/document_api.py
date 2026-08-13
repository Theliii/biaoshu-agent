"""Formal document parsing API facade.

The current environment does not include FastAPI, so this module provides the versioned API
semantics as a test-callable facade. A future web router can delegate to the same methods.
"""

from __future__ import annotations

from dataclasses import dataclass

from application.document_service import DocumentParsingService, ParsedDocumentView
from application.retrieval_service import (
    DocumentRetrievalService,
    HybridSearchService,
    VectorRetrievalService,
)
from domain import ExecutionContext
from domain.document import (
    DocumentRecord,
    DocumentUploadInput,
    ParsedDocumentBlock,
    ParseTaskRecord,
)
from domain.retrieval import RetrievalQuery, RetrievalResult


@dataclass(frozen=True, slots=True)
class DocumentApi:
    service: DocumentParsingService
    retrieval_service: DocumentRetrievalService | None = None
    vector_retrieval_service: VectorRetrievalService | None = None
    hybrid_retrieval_service: HybridSearchService | None = None

    def upload_document(
        self,
        *,
        project_id: str,
        filename: str,
        mime_type: str,
        content: bytes,
        idempotency_key: str | None,
        execution_context: ExecutionContext,
    ) -> DocumentRecord:
        """POST /v1/projects/{project_id}/documents"""
        return self.service.upload_document(
            upload=DocumentUploadInput(
                project_id=project_id,
                filename=filename,
                mime_type=mime_type,
                content=content,
                idempotency_key=idempotency_key,
            ),
            execution_context=execution_context,
        )

    def create_parse_task(
        self,
        *,
        project_id: str,
        document_id: str,
        idempotency_key: str,
        execution_context: ExecutionContext,
    ) -> ParseTaskRecord:
        """POST /v1/projects/{project_id}/documents/{document_id}/parse-tasks"""
        return self.service.create_parse_task(
            project_id=project_id,
            document_id=document_id,
            idempotency_key=idempotency_key,
            execution_context=execution_context,
        )

    def run_parse_task(
        self,
        *,
        project_id: str,
        task_id: str,
        execution_context: ExecutionContext,
    ) -> ParseTaskRecord:
        """POST /v1/projects/{project_id}/parse-tasks/{task_id}:run"""
        return self.service.run_parse_task(
            project_id=project_id,
            task_id=task_id,
            execution_context=execution_context,
        )

    def get_parse_task(self, *, project_id: str, task_id: str) -> ParseTaskRecord:
        """GET /v1/projects/{project_id}/parse-tasks/{task_id}"""
        return self.service.get_parse_task(project_id=project_id, task_id=task_id)

    def get_parsed_document(self, *, project_id: str, document_id: str) -> ParsedDocumentView:
        """GET /v1/projects/{project_id}/documents/{document_id}/parsed-blocks"""
        return self.service.get_parsed_document(project_id=project_id, document_id=document_id)

    def get_parsed_block(
        self,
        *,
        project_id: str,
        document_id: str,
        page_number: int,
        block_id: str,
    ) -> ParsedDocumentBlock:
        """GET a parsed block by document, page, and block id."""
        return self.service.get_parsed_block(
            project_id=project_id,
            document_id=document_id,
            page_number=page_number,
            block_id=block_id,
        )

    def search_blocks(self, *, query: RetrievalQuery) -> RetrievalResult:
        """GET /v1/projects/{project_id}/retrieval/blocks"""
        if self.retrieval_service is None:
            raise RuntimeError("retrieval service is not configured")
        return self.retrieval_service.search(query=query)

    def search_vectors(
        self,
        *,
        query: RetrievalQuery,
        execution_context: ExecutionContext,
    ) -> RetrievalResult:
        """POST /v1/projects/{project_id}/retrieval/vector-search"""
        if self.vector_retrieval_service is None:
            raise RuntimeError("vector retrieval service is not configured")
        return self.vector_retrieval_service.search(
            query=query,
            execution_context=execution_context,
        )

    def search_hybrid(
        self,
        *,
        query: RetrievalQuery,
        execution_context: ExecutionContext,
    ) -> RetrievalResult:
        """POST /v1/projects/{project_id}/retrieval/hybrid-search"""
        if self.hybrid_retrieval_service is None:
            raise RuntimeError("hybrid retrieval service is not configured")
        return self.hybrid_retrieval_service.search(
            query=query,
            execution_context=execution_context,
        )

    def delete_document(self, *, project_id: str, document_id: str) -> bool:
        """DELETE /v1/projects/{project_id}/documents/{document_id}"""
        return self.service.delete_document(project_id=project_id, document_id=document_id)
