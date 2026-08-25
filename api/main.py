"""FastAPI application for the HTTP backend."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, cast
from uuid import uuid4

from fastapi import FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.responses import Response

from api import DocumentApi
from application import (
    DataRetention,
    DeploymentScope,
    DocumentParsingService,
    DocumentRetrievalService,
    DocumentServiceConfig,
    DocumentServiceError,
    NetworkAllowlist,
    OcrTaskWorker,
    OcrWorkerConfig,
    ParsedDocumentView,
    ProjectService,
    ProviderEndpointConfig,
    RuntimeSecurityConfig,
    ScoringExtractionError,
    ScoringExtractionService,
)
from domain import (
    DataLevel,
    DeploymentMode,
    ExecutionContext,
    PolicyEngine,
    ProjectRecord,
    ProviderKind,
    RetrievalQuery,
    RetrievalResult,
)
from domain.document import (
    DocumentRecord,
    OcrPageText,
    OcrTaskStatus,
    OcrTaskView,
    ParsedDocumentBlock,
    ParsedTable,
    ParsedTableCell,
    ParseErrorType,
    ParseTaskRecord,
    ParseTaskStatus,
    ScoringResultView,
)
from infrastructure import DocumentRepository, ProjectRepository
from providers.document_parser import LocalDocumentParserProvider
from providers.fake import FakeOCRProvider
from providers.interfaces import OCRProvider
from providers.ocr_adapter import build_ocr_provider_from_environment


class ProjectCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    data_level: DataLevel
    deployment_mode: DeploymentMode | None = None


class ProjectSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    top_k: int = Field(default=10, ge=1, le=50)

    @field_validator("query")
    @classmethod
    def _clean_query(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("query must not be blank")
        return normalized


class ScoringRunCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requirement_run_id: str = Field(min_length=1)
    model_name: str = Field(min_length=1, max_length=200)
    prompt_version: str = Field(min_length=1, max_length=200)
    timeout_seconds: float = Field(default=30.0, gt=0, le=120.0)
    max_retries: int = Field(default=2, ge=0, le=5)

    @field_validator("requirement_run_id", "model_name", "prompt_version")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("must not be blank")
        return normalized


class OcrPageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_number: int = Field(ge=1)
    text: str

    @field_validator("text")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        return value.strip()


class OcrTaskCompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pages: list[OcrPageRequest] = Field(min_length=1)


class OcrTaskFailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error_code: str = Field(min_length=1, max_length=200)
    error_message: str = Field(min_length=1)
    retryable: bool = False

    @field_validator("error_code", "error_message")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("must not be blank")
        return normalized


class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    request_id: str
    details: dict[str, object] | None = None


DEFAULT_DATA_DIR = ".bid-agent-data"
DATABASE_FILENAME = "app.sqlite3"


def resolve_data_root(data_dir: Path | str | None) -> Path:
    """Resolve the deployment data directory shared by the API, worker and migrations."""
    return Path(data_dir or DEFAULT_DATA_DIR).expanduser().resolve()


def resolve_database_path(data_dir: Path | str | None) -> Path:
    """Resolve the SQLite database path for a given data directory."""
    return resolve_data_root(data_dir) / DATABASE_FILENAME


@dataclass(frozen=True, slots=True)
class AppBundle:
    project_repository: ProjectRepository
    document_repository: DocumentRepository
    retrieval_service: DocumentRetrievalService
    project_service: ProjectService
    document_service_config: DocumentServiceConfig
    document_parser: LocalDocumentParserProvider
    ocr_provider: OCRProvider
    policy_engine: PolicyEngine
    scoring_service: ScoringExtractionService | None = None


def create_app(
    *,
    data_dir: Path | None = None,
    ocr_provider: OCRProvider | None = None,
    scoring_service: ScoringExtractionService | None = None,
    enable_ocr_worker: bool = False,
    ocr_worker_poll_interval_seconds: float = 1.0,
) -> FastAPI:
    root = resolve_data_root(data_dir)
    root.mkdir(parents=True, exist_ok=True)

    selected_ocr_provider = ocr_provider or build_ocr_provider_from_environment()

    database_path = root / DATABASE_FILENAME
    project_repository = ProjectRepository(database_path)
    document_repository = DocumentRepository(database_path)
    retrieval_service = DocumentRetrievalService(repository=document_repository)
    policy_engine = PolicyEngine()
    project_service = ProjectService(repository=project_repository, policy_engine=policy_engine)
    document_parser = LocalDocumentParserProvider()
    document_service_config = DocumentServiceConfig(
        storage_root=root / "documents",
        temp_root=root / "tmp",
        ocr_provider_name=selected_ocr_provider.provider_name,
        ocr_provider_version=selected_ocr_provider.provider_version,
    )

    def _build_ocr_worker() -> OcrTaskWorker:
        return OcrTaskWorker(
            document_repository=document_repository,
            project_repository=project_repository,
            policy_engine=policy_engine,
            document_service_config=document_service_config,
            document_parser=document_parser,
            ocr_provider=selected_ocr_provider,
            config=OcrWorkerConfig(poll_interval_seconds=ocr_worker_poll_interval_seconds),
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if enable_ocr_worker:
            worker = cast(OcrTaskWorker | None, app.state.ocr_worker)
            if worker is None:
                worker = _build_ocr_worker()
                app.state.ocr_worker = worker
            worker.start()
        try:
            yield
        finally:
            worker = cast(OcrTaskWorker | None, app.state.ocr_worker)
            if worker is not None:
                worker.stop()

    app = FastAPI(title="bid-policy-engine", version="0.1.0", lifespan=lifespan)
    app.state.bundle = AppBundle(
        project_repository=project_repository,
        document_repository=document_repository,
        retrieval_service=retrieval_service,
        project_service=project_service,
        document_service_config=document_service_config,
        document_parser=document_parser,
        ocr_provider=selected_ocr_provider,
        policy_engine=policy_engine,
        scoring_service=scoring_service,
    )
    app.state.ocr_worker = None

    @app.middleware("http")
    async def assign_request_id(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request.state.request_id = request.headers.get("x-request-id") or uuid4().hex
        response = await call_next(request)
        response.headers["x-request-id"] = request.state.request_id
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        payload = ErrorResponse(
            code=exc.code,
            message=exc.message,
            request_id=request.state.request_id,
            details=exc.details,
        )
        return JSONResponse(status_code=exc.status_code, content=payload.model_dump(mode="json"))

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        payload = ErrorResponse(
            code="VALIDATION_ERROR",
            message="request validation failed",
            request_id=request.state.request_id,
            details={"errors": _scrub_validation_errors(jsonable_encoder(exc.errors()))},
        )
        return JSONResponse(status_code=422, content=payload.model_dump(mode="json"))

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        details = detail if isinstance(detail, dict) else None
        message = (
            detail.get("message", "request failed") if isinstance(detail, dict) else str(detail)
        )
        code = detail.get("code", "HTTP_ERROR") if isinstance(detail, dict) else "HTTP_ERROR"
        payload = ErrorResponse(
            code=code,
            message=message,
            request_id=request.state.request_id,
            details=details,
        )
        return JSONResponse(status_code=exc.status_code, content=payload.model_dump(mode="json"))

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    def ready(request: Request) -> dict[str, object]:
        worker = cast(OcrTaskWorker | None, request.app.state.ocr_worker)
        worker_status = worker.runtime_status() if worker is not None else None
        if worker_status is None:
            worker_payload: dict[str, object] = {
                "enabled": False,
                "running": False,
                "thread_alive": False,
                "stop_requested": False,
                "last_error_type": None,
            }
        else:
            worker_payload = {
                "enabled": True,
                "running": worker_status.running,
                "thread_alive": worker_status.thread_alive,
                "stop_requested": worker_status.stop_requested,
                "last_error_type": worker_status.last_error_type,
            }
        return {
            "status": "ready",
            "database": "ok",
            "ocr_worker": worker_payload,
        }

    @app.post("/v1/projects")
    def create_project(payload: ProjectCreateRequest, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        try:
            project = bundle.project_service.create_project(
                name=payload.name,
                data_level=payload.data_level,
                deployment_mode=payload.deployment_mode,
            )
        except ValueError as exc:
            raise _project_service_http_error(exc) from exc
        return _project_payload(project)

    @app.get("/v1/projects/{project_id}")
    def get_project(project_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        return _project_payload(project)

    @app.get("/v1/projects")
    def list_projects(request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        projects = bundle.project_repository.list_projects()
        return cast(
            dict[str, object],
            jsonable_encoder(
                {
                    "projects": [_project_payload(project) for project in projects],
                    "total": len(projects),
                }
            ),
        )

    @app.post("/v1/projects/{project_id}/search")
    def search_project_blocks(
        project_id: str,
        payload: ProjectSearchRequest,
        request: Request,
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        query = RetrievalQuery(
            project_id=project.project_id,
            query_text=payload.query,
            top_k=payload.top_k,
        )
        document_api = _document_api(bundle=bundle, project=project)
        try:
            result = document_api.search_blocks(query=query)
        except sqlite3.Error as exc:
            raise ApiError(503, "RETRIEVAL_STORAGE_ERROR", "retrieval store unavailable") from exc
        return _retrieval_result_payload(result)

    @app.post("/v1/projects/{project_id}/scoring-runs")
    def create_scoring_run(
        project_id: str,
        payload: ScoringRunCreateRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        context = _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        try:
            result = document_api.extract_scoring(
                project_id=project.project_id,
                requirement_run_id=payload.requirement_run_id,
                execution_context=context,
                model_name=payload.model_name,
                prompt_version=payload.prompt_version,
                idempotency_key=idempotency_key,
                timeout_seconds=payload.timeout_seconds,
                max_retries=payload.max_retries,
            )
            scoring_run_id = cast(str, result["scoring_run_id"])
            view = document_api.get_scoring_result(
                project_id=project.project_id,
                run_id=scoring_run_id,
            )
        except ScoringExtractionError as exc:
            raise _scoring_service_http_error(exc) from exc
        except ValueError as exc:
            raise _scoring_value_http_error(exc) from exc
        except RuntimeError as exc:
            raise ApiError(503, "SCORING_SERVICE_ERROR", str(exc)) from exc
        except sqlite3.Error as exc:
            raise ApiError(503, "SCORING_STORAGE_ERROR", "scoring store unavailable") from exc
        return _scoring_result_view_payload(view)

    @app.get("/v1/scoring-runs/{run_id}")
    def get_scoring_run(
        run_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_scoring_run_scope_or_404(
            bundle=bundle,
            run_id=run_id,
            project_id=project_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        try:
            view = document_api.get_scoring_result(
                project_id=project.project_id,
                run_id=run_id,
            )
        except ValueError as exc:
            raise _scoring_value_http_error(exc) from exc
        except RuntimeError as exc:
            raise ApiError(503, "SCORING_SERVICE_ERROR", str(exc)) from exc
        except sqlite3.Error as exc:
            raise ApiError(503, "SCORING_STORAGE_ERROR", "scoring store unavailable") from exc
        return _scoring_result_view_payload(view)

    @app.post("/v1/projects/{project_id}/documents")
    async def upload_document(
        project_id: str,
        request: Request,
        file: Annotated[UploadFile, File()],
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        context = _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        content = await file.read()
        try:
            document = document_api.upload_document(
                project_id=project_id,
                filename=file.filename or "",
                mime_type=file.content_type or "application/octet-stream",
                content=content,
                idempotency_key=idempotency_key,
                execution_context=context,
            )
        except DocumentServiceError as exc:
            raise _document_service_http_error(exc) from exc
        return {"document": _document_payload(document)}

    @app.get("/v1/projects/{project_id}/documents")
    def list_documents(project_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        documents = bundle.document_repository.list_documents(project_id=project.project_id)
        return cast(
            dict[str, object],
            jsonable_encoder(
                {
                    "project": _project_payload(project),
                    "documents": [_document_payload(document) for document in documents],
                    "total": len(documents),
                }
            ),
        )

    @app.post("/v1/documents/{document_id}/parse")
    def parse_document(
        document_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project, document = _get_document_scope_or_404(
            bundle=bundle,
            document_id=document_id,
            project_id=project_id,
        )
        context = _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        parse_key = idempotency_key or f"parse:{document_id}"
        try:
            task = document_api.create_parse_task(
                project_id=project.project_id,
                document_id=document.document_id,
                idempotency_key=parse_key,
                execution_context=context,
            )
            completed = task
            if task.status is not ParseTaskStatus.SUCCEEDED:
                completed = document_api.run_parse_task(
                    project_id=project.project_id,
                    task_id=task.task_id,
                    execution_context=context,
                )
        except DocumentServiceError as exc:
            raise _document_service_http_error(exc) from exc
        parsed_document_record = bundle.document_repository.get_document(
            project_id=project.project_id,
            document_id=document.document_id,
        )
        if parsed_document_record is None:
            raise ApiError(404, "DOCUMENT_NOT_FOUND", "document was not found")
        parsed_document = None
        if completed.status is ParseTaskStatus.SUCCEEDED:
            parsed_document = document_api.get_parsed_document(
                project_id=project.project_id,
                document_id=document.document_id,
            )
        return {
            "document": _document_payload(parsed_document_record),
            "parse_task": _parse_task_payload(completed),
            "parsed_document": (
                _parsed_document_payload(parsed_document) if parsed_document is not None else None
            ),
        }

    @app.post("/v1/documents/{document_id}/ocr-tasks")
    def create_ocr_task(
        document_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project, document = _get_document_scope_or_404(
            bundle=bundle,
            document_id=document_id,
            project_id=project_id,
        )
        context = _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        create_key = idempotency_key or f"ocr:{document_id}"
        try:
            task = document_api.create_ocr_task(
                project_id=project.project_id,
                document_id=document.document_id,
                idempotency_key=create_key,
                execution_context=context,
            )
        except DocumentServiceError as exc:
            raise _document_service_http_error(exc) from exc
        latest_parse_task = bundle.document_repository.get_latest_parse_task(
            project_id=project.project_id,
            document_id=document.document_id,
        )
        return {
            "document": _document_payload(
                bundle.document_repository.get_document(
                    project_id=project.project_id,
                    document_id=document.document_id,
                )
                or document
            ),
            "parse_task": _parse_task_payload(latest_parse_task) if latest_parse_task else None,
            "ocr_task": _ocr_task_payload(task),
            "parsed_document": None,
        }

    @app.get("/v1/ocr-tasks/{task_id}")
    def get_ocr_task(
        task_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project, task = _get_ocr_task_scope_or_404(
            bundle=bundle,
            task_id=task_id,
            project_id=project_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        document = bundle.document_repository.get_document(
            project_id=project.project_id,
            document_id=task.document_id,
        )
        parsed_document = None
        if task.status is OcrTaskStatus.SUCCEEDED:
            parsed_document = document_api.get_parsed_document(
                project_id=project.project_id,
                document_id=task.document_id,
            )
        return {
            "document": _document_payload(document) if document is not None else None,
            "ocr_task": _ocr_task_payload(task),
            "parsed_document": (
                _parsed_document_payload(parsed_document) if parsed_document is not None else None
            ),
        }

    @app.post("/v1/ocr-tasks/{task_id}:start")
    def start_ocr_task(
        task_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project, task = _get_ocr_task_scope_or_404(
            bundle=bundle,
            task_id=task_id,
            project_id=project_id,
        )
        context = _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        try:
            started = document_api.start_ocr_task(
                project_id=project.project_id,
                task_id=task.task_id,
                execution_context=context,
            )
        except DocumentServiceError as exc:
            raise _document_service_http_error(exc) from exc
        return {"ocr_task": _ocr_task_payload(started)}

    @app.post("/v1/ocr-tasks/{task_id}:complete")
    def complete_ocr_task(
        task_id: str,
        body: OcrTaskCompleteRequest,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project, task = _get_ocr_task_scope_or_404(
            bundle=bundle,
            task_id=task_id,
            project_id=project_id,
        )
        context = _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        try:
            completed = document_api.complete_ocr_task(
                project_id=project.project_id,
                task_id=task.task_id,
                execution_context=context,
                pages=[
                    OcrPageText(page_number=page.page_number, text=page.text) for page in body.pages
                ],
            )
        except DocumentServiceError as exc:
            raise _document_service_http_error(exc) from exc
        document = bundle.document_repository.get_document(
            project_id=project.project_id,
            document_id=task.document_id,
        )
        if document is None:
            raise ApiError(404, "DOCUMENT_NOT_FOUND", "document was not found")
        parsed_document = document_api.get_parsed_document(
            project_id=project.project_id,
            document_id=task.document_id,
        )
        return {
            "document": _document_payload(document),
            "ocr_task": _ocr_task_payload(completed),
            "parsed_document": _parsed_document_payload(parsed_document),
        }

    @app.post("/v1/ocr-tasks/{task_id}:fail")
    def fail_ocr_task(
        task_id: str,
        body: OcrTaskFailRequest,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project, task = _get_ocr_task_scope_or_404(
            bundle=bundle,
            task_id=task_id,
            project_id=project_id,
        )
        context = _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        try:
            failed = document_api.fail_ocr_task(
                project_id=project.project_id,
                task_id=task.task_id,
                execution_context=context,
                error_code=body.error_code,
                error_message=body.error_message,
                retryable=body.retryable,
            )
        except DocumentServiceError as exc:
            raise _document_service_http_error(exc) from exc
        document = bundle.document_repository.get_document(
            project_id=project.project_id,
            document_id=task.document_id,
        )
        return {
            "document": _document_payload(document) if document is not None else None,
            "ocr_task": _ocr_task_payload(failed),
            "parsed_document": None,
        }

    @app.post("/v1/ocr-tasks/{task_id}:retry")
    def retry_ocr_task(
        task_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project, task = _get_ocr_task_scope_or_404(
            bundle=bundle,
            task_id=task_id,
            project_id=project_id,
        )
        context = _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        try:
            retried = document_api.retry_ocr_task(
                project_id=project.project_id,
                task_id=task.task_id,
                execution_context=context,
            )
        except DocumentServiceError as exc:
            raise _document_service_http_error(exc) from exc
        document = bundle.document_repository.get_document(
            project_id=project.project_id,
            document_id=task.document_id,
        )
        return {
            "document": _document_payload(document) if document is not None else None,
            "ocr_task": _ocr_task_payload(retried),
            "parsed_document": None,
        }

    @app.get("/v1/documents/{document_id}/blocks")
    def list_blocks(
        document_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project, _document = _get_document_scope_or_404(
            bundle=bundle,
            document_id=document_id,
            project_id=project_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        view = document_api.get_parsed_document(
            project_id=project.project_id,
            document_id=document_id,
        )
        return {
            "document": _document_payload(view.document),
            "blocks": [_block_payload(block) for block in view.blocks],
        }

    @app.get("/v1/documents/{document_id}/tables")
    def list_tables(
        document_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project, _document = _get_document_scope_or_404(
            bundle=bundle,
            document_id=document_id,
            project_id=project_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        view = document_api.get_parsed_document(
            project_id=project.project_id,
            document_id=document_id,
        )
        return {
            "document": _document_payload(view.document),
            "tables": [_table_payload(table) for table in view.tables],
        }

    @app.delete("/v1/documents/{document_id}")
    def delete_document(
        document_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project, _document = _get_document_scope_or_404(
            bundle=bundle,
            document_id=document_id,
            project_id=project_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        deleted = document_api.delete_document(
            project_id=project.project_id,
            document_id=document_id,
        )
        if not deleted:
            raise ApiError(404, "DOCUMENT_NOT_FOUND", "document was not found")
        return {"deleted": True, "document_id": document_id, "project_id": project.project_id}

    return app


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


def _get_project_or_404(*, bundle: AppBundle, project_id: str) -> ProjectRecord:
    project = bundle.project_repository.get_project(project_id=project_id)
    if project is None:
        raise ApiError(404, "PROJECT_NOT_FOUND", "project was not found")
    return project


def _project_payload(project: ProjectRecord) -> dict[str, object]:
    return cast(
        dict[str, object],
        jsonable_encoder(
            {
                "project_id": project.project_id,
                "name": project.name,
                "data_level": project.data_level,
                "deployment_mode": project.deployment_mode,
                "status": project.status,
                "created_at": project.created_at,
                "updated_at": project.updated_at,
            }
        ),
    )


def _scrub_validation_errors(errors: object) -> object:
    if isinstance(errors, list):
        return [_scrub_validation_errors(error) for error in errors]
    if isinstance(errors, dict):
        return {
            str(key): _scrub_validation_errors(value)
            for key, value in errors.items()
            if key != "input"
        }
    return errors


def _document_api(*, bundle: AppBundle, project: ProjectRecord) -> DocumentApi:
    return DocumentApi(
        service=_document_service(bundle=bundle, project=project),
        retrieval_service=bundle.retrieval_service,
        scoring_service=bundle.scoring_service,
    )


def _document_service(*, bundle: AppBundle, project: ProjectRecord) -> DocumentParsingService:
    runtime_config = RuntimeSecurityConfig(
        mode=project.deployment_mode,
        providers=(
            ProviderEndpointConfig(
                kind=ProviderKind.DOCUMENT_PARSER,
                name=bundle.document_parser.parser_name,
                endpoint=bundle.document_parser.endpoint,
                deployment_scope=DeploymentScope.PRIVATE,
                data_retention=DataRetention.NONE,
                telemetry_enabled=False,
            ),
            ProviderEndpointConfig(
                kind=ProviderKind.OCR,
                name=bundle.ocr_provider.provider_name,
                endpoint=bundle.ocr_provider.endpoint,
                deployment_scope=DeploymentScope.PRIVATE,
                data_retention=DataRetention.NONE,
                telemetry_enabled=False,
            ),
        ),
        private_allowlist=NetworkAllowlist(),
        environment={},
    )
    return DocumentParsingService(
        repository=bundle.document_repository,
        parser_provider=bundle.document_parser,
        ocr_provider=bundle.ocr_provider,
        runtime_security_config=runtime_config,
        config=bundle.document_service_config,
        policy_engine=bundle.policy_engine,
    )


def _build_execution_context(
    *,
    policy_engine: PolicyEngine,
    project: ProjectRecord,
    request_id: str,
) -> ExecutionContext:
    decision = policy_engine.build_execution_context(
        project_id=project.project_id,
        request_id=request_id,
        data_level=project.data_level,
        requested_mode=project.deployment_mode,
    )
    if not decision.allowed or decision.value is None:
        error = decision.error
        if error is None:
            raise ApiError(500, "POLICY_ERROR", "policy decision was denied")
        raise ApiError(403, error.code.value, error.message)
    return decision.value


def _get_document_scope_or_404(
    *,
    bundle: AppBundle,
    document_id: str,
    project_id: str | None,
) -> tuple[ProjectRecord, DocumentRecord]:
    actual_project_id = bundle.document_repository.get_document_project_id(document_id=document_id)
    if actual_project_id is None:
        raise ApiError(404, "DOCUMENT_NOT_FOUND", "document was not found")
    if project_id is not None and project_id != actual_project_id:
        raise ApiError(404, "DOCUMENT_NOT_FOUND", "document was not found")
    project = _get_project_or_404(bundle=bundle, project_id=actual_project_id)
    document = bundle.document_repository.get_document(
        project_id=actual_project_id,
        document_id=document_id,
    )
    if document is None:
        raise ApiError(404, "DOCUMENT_NOT_FOUND", "document was not found")
    return project, document


def _get_scoring_run_scope_or_404(
    *,
    bundle: AppBundle,
    run_id: str,
    project_id: str | None,
) -> ProjectRecord:
    actual_project_id = bundle.document_repository.get_scoring_run_project_id(run_id=run_id)
    if actual_project_id is None:
        raise ApiError(404, "SCORING_RUN_NOT_FOUND", "scoring run was not found")
    if project_id is not None and project_id != actual_project_id:
        raise ApiError(404, "SCORING_RUN_NOT_FOUND", "scoring run was not found")
    return _get_project_or_404(bundle=bundle, project_id=actual_project_id)


def _get_ocr_task_scope_or_404(
    *,
    bundle: AppBundle,
    task_id: str,
    project_id: str | None,
) -> tuple[ProjectRecord, OcrTaskView]:
    actual_project_id = bundle.document_repository.get_ocr_task_project_id(task_id=task_id)
    if actual_project_id is None:
        raise ApiError(404, "OCR_TASK_NOT_FOUND", "ocr task was not found")
    if project_id is not None and project_id != actual_project_id:
        raise ApiError(404, "OCR_TASK_NOT_FOUND", "ocr task was not found")
    project = _get_project_or_404(bundle=bundle, project_id=actual_project_id)
    task = bundle.document_repository.get_ocr_task(
        project_id=actual_project_id,
        task_id=task_id,
    )
    if task is None:
        raise ApiError(404, "OCR_TASK_NOT_FOUND", "ocr task was not found")
    return project, task


def _parse_task_payload(task: ParseTaskRecord) -> dict[str, object]:
    return cast(
        dict[str, object],
        jsonable_encoder(
            {
                "task_id": task.task_id,
                "document_id": task.document_id,
                "project_id": task.project_id,
                "status": task.status,
                "idempotency_key": task.idempotency_key,
                "attempt_count": task.attempt_count,
                "error_type": task.error_type,
                "error_message": task.error_message,
                "retryable": task.retryable,
                "parser_name": task.parser_name,
                "parser_version": task.parser_version,
            }
        ),
    )


def _ocr_task_payload(task: OcrTaskView) -> dict[str, object]:
    return cast(
        dict[str, object],
        jsonable_encoder(
            {
                "task_id": task.task_id,
                "document_id": task.document_id,
                "project_id": task.project_id,
                "source_parse_task_id": task.source_parse_task_id,
                "status": task.status,
                "idempotency_key": task.idempotency_key,
                "attempt_count": task.attempt_count,
                "error_code": task.error_code,
                "error_message": task.error_message,
                "retryable": task.retryable,
                "provider_name": task.provider_name,
                "provider_version": task.provider_version,
                "created_at": task.created_at,
                "updated_at": task.updated_at,
                "result_json": task.result_json,
            }
        ),
    )


def _parsed_document_payload(view: ParsedDocumentView) -> dict[str, object]:
    parsed = view
    return cast(
        dict[str, object],
        jsonable_encoder(
            {
                "document": _document_payload(parsed.document),
                "blocks": [_block_payload(block) for block in parsed.blocks],
                "tables": [_table_payload(table) for table in parsed.tables],
            }
        ),
    )


def _document_payload(document: DocumentRecord) -> dict[str, object]:
    return cast(
        dict[str, object],
        jsonable_encoder(
            {
                "document_id": document.document_id,
                "project_id": document.project_id,
                "filename": document.filename,
                "mime_type": document.mime_type,
                "file_type": document.file_type,
                "checksum": document.checksum,
                "size_bytes": document.size_bytes,
                "status": document.status,
                "page_count": document.page_count,
                "parser_name": document.parser_name,
                "parser_version": document.parser_version,
            }
        ),
    )


def _block_payload(block: ParsedDocumentBlock) -> dict[str, object]:
    return cast(
        dict[str, object],
        jsonable_encoder(
            {
                "document_id": block.document_id,
                "page_number": block.page_number,
                "block_id": block.block_id,
                "block_type": block.block_type,
                "text": block.text,
                "bounding_box": block.bounding_box,
                "parser_name": block.parser_name,
                "parser_version": block.parser_version,
                "metadata": block.metadata,
            }
        ),
    )


def _table_payload(table: ParsedTable) -> dict[str, object]:
    return cast(
        dict[str, object],
        jsonable_encoder(
            {
                "table_id": table.table_id,
                "page_number": table.page_number,
                "rows": table.rows,
                "cells": [_table_cell_payload(cell) for cell in table.cells],
                "bounding_box": table.bounding_box,
            }
        ),
    )


def _table_cell_payload(cell: ParsedTableCell) -> dict[str, object]:
    return cast(
        dict[str, object],
        jsonable_encoder(
            {
                "row_index": cell.row_index,
                "column_index": cell.column_index,
                "text": cell.text,
                "row_span": cell.row_span,
                "column_span": cell.column_span,
                "bounding_box": cell.bounding_box,
            }
        ),
    )


def _document_service_http_error(exc: DocumentServiceError) -> ApiError:
    error_type = exc.error_type
    message = str(exc)
    if error_type in {ParseErrorType.POLICY_DENIED, ParseErrorType.SECURITY_CHECK_FAILED}:
        return ApiError(403, error_type.value, message)
    if error_type in {
        ParseErrorType.PARSER_UNAVAILABLE,
        ParseErrorType.PARSER_ERROR,
    }:
        return ApiError(503, error_type.value, message)
    if error_type in {ParseErrorType.OCR_REQUIRED, ParseErrorType.NO_TEXT_EXTRACTED}:
        return ApiError(422, error_type.value, message)
    if error_type in {
        ParseErrorType.EMPTY_FILE,
        ParseErrorType.FILE_TOO_LARGE,
        ParseErrorType.UNSUPPORTED_FILE_TYPE,
        ParseErrorType.VALIDATION_ERROR,
    }:
        if "not found" in message:
            return ApiError(404, "DOCUMENT_NOT_FOUND", message)
        return ApiError(400, error_type.value, message)
    return ApiError(400, error_type.value, message)


def _project_service_http_error(exc: ValueError) -> ApiError:
    message = str(exc)
    if ": " in message:
        code, detail = message.split(": ", 1)
        return ApiError(403, code, detail)
    return ApiError(400, "PROJECT_REQUEST_INVALID", message)


def _scoring_service_http_error(exc: ScoringExtractionError) -> ApiError:
    return ApiError(503, exc.error_code.upper(), str(exc))


def _scoring_value_http_error(exc: ValueError) -> ApiError:
    message = str(exc)
    if "not found" in message:
        return ApiError(404, "REQUIREMENT_RUN_NOT_FOUND", message)
    if "must be completed" in message:
        return ApiError(409, "REQUIREMENT_RUN_NOT_COMPLETED", message)
    if "idempotency_key" in message:
        return ApiError(409, "IDEMPOTENCY_KEY_CONFLICT", message)
    return ApiError(400, "SCORING_REQUEST_INVALID", message)


def _retrieval_result_payload(result: RetrievalResult) -> dict[str, object]:
    return cast(dict[str, object], jsonable_encoder(result.model_dump(mode="json")))


def _scoring_result_view_payload(view: ScoringResultView) -> dict[str, object]:
    return cast(dict[str, object], jsonable_encoder(view.model_dump(mode="json")))


app = create_app(ocr_provider=FakeOCRProvider(responses=[]))
