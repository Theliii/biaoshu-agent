"""FastAPI application for the HTTP backend."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, cast
from urllib.parse import quote
from uuid import uuid4

from fastapi import FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.responses import RedirectResponse, Response

from api import DocumentApi
from application import (
    EXPORT_APPROVAL_HEADER,
    REQUIREMENT_MODEL_NAME_DEFAULT,
    TECHNICAL_PARAMETER_MODEL_NAME_DEFAULT,
    AnalysisRunService,
    ArtifactMaintenanceWorker,
    ArtifactScanStatus,
    ArtifactSecurityScanner,
    AsyncTaskService,
    AuditableExportService,
    AuthConfig,
    AuthCredential,
    AuthenticationError,
    AuthenticationService,
    AuthMode,
    ConfiguredIdentityProvider,
    DataRetention,
    DeploymentScope,
    DocumentParsingService,
    DocumentRetrievalService,
    DocumentServiceConfig,
    DocumentServiceError,
    EvidenceSelection,
    EvidenceSourceNotFoundError,
    ExportApprovalConfig,
    ExportArtifactLifecycleService,
    ExportArtifactValidationError,
    ExportEligibilityError,
    HybridSearchService,
    NetworkAllowlist,
    OcrTaskWorker,
    OcrWorkerConfig,
    ParsedDocumentView,
    PermissionDeniedError,
    ProjectAuditUnavailableError,
    ProjectAuthorizationService,
    ProjectExportDeniedError,
    ProjectLifecycleService,
    ProjectNotVisibleError,
    ProjectService,
    ProviderEndpointConfig,
    RequirementExtractionService,
    ResponseMatrixItemNotFoundError,
    ResponseMatrixService,
    RetrievalConfigurationError,
    RetrievalProviderError,
    RetrievalSecurityError,
    ReviewAgentError,
    ReviewAgentService,
    ReviewNotAllowedError,
    RuntimeSecurityConfig,
    ScoringExtractionError,
    ScoringExtractionService,
    TaskWorker,
    TechnicalParameterExtractionError,
    TechnicalParameterExtractionService,
    VectorRetrievalService,
    build_export_approval_config_from_environment,
)
from domain import (
    REVIEW_COMMENT_MAX_LENGTH,
    AuditAction,
    AuditEventRecord,
    AuditResult,
    AuthenticationMethod,
    AuthPrincipal,
    DataLevel,
    DeploymentMode,
    ExecutionContext,
    ExportMode,
    ExportType,
    InvalidReviewTransitionError,
    Permission,
    PolicyEngine,
    ProjectRecord,
    ProjectRole,
    ProviderKind,
    RequirementReviewStatus,
    ResponseMatrixItem,
    ResponseMatrixReviewRecord,
    RetrievalQuery,
    RetrievalResult,
    ReviewAgentRunRecord,
    ReviewAgentRunView,
    ReviewSuggestionRecord,
    TaskType,
)
from domain.document import (
    AnalysisRunRecord,
    AnalysisRunView,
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
from infrastructure import (
    AUDIT_EVENT_PAGE_LIMIT,
    ArtifactStorageProvider,
    AuditRepository,
    AuditWriteError,
    DocumentRepository,
    ExportRepository,
    IdentityRepository,
    LocalArtifactStorageProvider,
    ProjectRepository,
    S3ArtifactStorageProvider,
    StorageError,
    TaskRepository,
)
from infrastructure.document_repository import ResponseMatrixVersionConflictError
from providers.document_parser import LocalDocumentParserProvider
from providers.fake import FakeOCRProvider
from providers.interfaces import LLMProvider, OCRProvider, ProviderRegistry
from providers.ocr_adapter import build_ocr_provider_from_environment
from providers.requirement_llm import build_requirement_llm_provider_from_environment
from providers.scoring_llm import build_scoring_llm_provider_from_environment
from providers.technical_parameter_llm import (
    build_technical_parameter_llm_provider_from_environment,
)

# The response body a bidder writes is prose, not a document dump; the cap keeps an
# uploaded chapter from being pasted straight back into the matrix.
RESPONSE_TEXT_MAX_LENGTH = 4000


class AsyncTaskCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_type: TaskType
    input_snapshot_id: str | None = None


class ProjectCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    data_level: DataLevel
    deployment_mode: DeploymentMode | None = None


class ProjectMemberUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, max_length=200)
    display_name: str = Field(min_length=1, max_length=200)
    role: ProjectRole


class ExportRunCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    export_type: ExportType
    export_mode: ExportMode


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
    """Body of a scoring extraction request.

    Provider, backend endpoint, model, prompt, token and tenant settings are resolved from
    startup assembly. The request only selects the completed requirement run and execution
    budget.
    """

    model_config = ConfigDict(extra="forbid")

    requirement_run_id: str = Field(min_length=1)
    timeout_seconds: float = Field(default=30.0, gt=0, le=120.0)
    max_retries: int = Field(default=2, ge=0, le=5)

    @field_validator("requirement_run_id")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("must not be blank")
        return normalized


class RequirementRunCreateRequest(BaseModel):
    """Body of a requirement extraction request.

    Only the document and the retry/timeout budget are accepted. Provider selection,
    model name, prompt version, data level, deployment mode and the network policy are
    resolved from the startup assembly and the PolicyEngine, so no request body can widen
    what a project's documents are sent to.
    """

    model_config = ConfigDict(extra="forbid")

    document_id: str = Field(min_length=1)
    timeout_seconds: float = Field(default=30.0, gt=0, le=60.0)
    max_retries: int = Field(default=2, ge=0, le=3)


class TechnicalParameterRunCreateRequest(BaseModel):
    """Body of a technical-parameter extraction request.

    Provider configuration is resolved at startup. The request only selects a parsed
    document and the execution budget.
    """

    model_config = ConfigDict(extra="forbid")

    document_id: str = Field(min_length=1)
    timeout_seconds: float = Field(default=30.0, gt=0, le=60.0)
    max_retries: int = Field(default=2, ge=0, le=3)


class AnalysisRunCreateRequest(BaseModel):
    """Body of a project analysis run request.

    Provider, model, prompt, mode and data-level choices are intentionally excluded.
    When ``document_id`` is omitted the run covers every parsed document in the project.
    """

    model_config = ConfigDict(extra="forbid")

    document_id: str | None = Field(default=None, min_length=1)
    timeout_seconds: float = Field(default=30.0, gt=0, le=60.0)
    max_retries: int = Field(default=2, ge=0, le=3)


class ReviewAgentRunCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str = Field(min_length=1)
    page_number: int = Field(ge=1)
    block_id: str = Field(min_length=1)


class ResponseMatrixUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    response_text: str | None = Field(default=None, max_length=RESPONSE_TEXT_MAX_LENGTH)
    evidence: list[EvidenceSelectionRequest] | None = Field(default=None, max_length=20)


class ResponseMatrixReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    review_status: RequirementReviewStatus
    expected_version: int = Field(ge=1)
    review_comment: str | None = Field(default=None, max_length=REVIEW_COMMENT_MAX_LENGTH)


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


def _project_id_from_request(request: Request) -> str | None:
    request_path = request.url.path
    path = request_path.strip("/").split("/")
    if len(path) >= 3 and path[0] == "v1" and path[1] == "projects":
        return path[2]
    if request_path.startswith(
        (
            "/v1/documents/",
            "/v1/ocr-tasks/",
            "/v1/requirement-runs/",
            "/v1/scoring-runs/",
            "/v1/technical-parameter-runs/",
            "/v1/analysis-runs/",
            "/v1/review-agent-runs/",
            "/v1/response-matrix/",
            "/v1/export-runs/",
            "/v1/export-artifacts/",
        )
    ):
        return None
    return request.query_params.get("project_id")


def _permission_for_request(request: Request) -> Permission | None:
    path = request.url.path
    method = request.method
    if path == "/v1/projects":
        return None
    if path.startswith("/v1/projects/") and method == "DELETE":
        return Permission.PROJECT_DELETE
    if path.endswith("/audit-events"):
        return Permission.AUDIT_READ
    if path.endswith("/export"):
        return Permission.EXPORT_DOWNLOAD
    if "/tasks" in path:
        return Permission.ANALYSIS_RUN
    if (
        "/export-runs" in path
        or "/export-artifacts/" in path
        or path.endswith("/export-artifacts:reconcile")
    ):
        if method in {"POST", "PUT", "PATCH"} and "/export-artifacts/" not in path:
            return Permission.EXPORT_CREATE
        return Permission.EXPORT_DOWNLOAD
    if "/response-matrix" in path:
        if path.endswith(":review"):
            return Permission.RESPONSE_MATRIX_REVIEW
        if path.endswith(":validate"):
            return None
        if method in {"POST", "PATCH"}:
            return Permission.RESPONSE_MATRIX_EDIT
        return Permission.PROJECT_READ
    if "/documents" in path or "/ocr-tasks" in path:
        if method == "DELETE":
            return Permission.DOCUMENT_DELETE
        if method == "POST" and "/ocr-tasks" in path:
            return Permission.ANALYSIS_RUN
        if method == "POST":
            return Permission.DOCUMENT_UPLOAD
        return Permission.PROJECT_READ
    if "/members" in path:
        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            return Permission.PROJECT_MANAGE_MEMBERS
        return Permission.PROJECT_READ
    if (
        "/analysis-runs" in path
        or "/review-agent-runs" in path
        or "/requirement-runs" in path
        or "/scoring-runs" in path
        or "/technical-parameter" in path
    ):
        return Permission.ANALYSIS_RUN if method == "POST" else Permission.PROJECT_READ
    if "/review-suggestions" in path:
        return Permission.PROJECT_READ
    if path.endswith("/search"):
        return Permission.PROJECT_READ
    return Permission.PROJECT_READ


@dataclass(frozen=True, slots=True)
class AppBundle:
    project_repository: ProjectRepository
    document_repository: DocumentRepository
    audit_repository: AuditRepository
    retrieval_service: DocumentRetrievalService
    retrieval_mode: str
    project_service: ProjectService
    project_lifecycle_service: ProjectLifecycleService
    document_service_config: DocumentServiceConfig
    document_parser: LocalDocumentParserProvider
    ocr_provider: OCRProvider
    policy_engine: PolicyEngine
    identity_repository: IdentityRepository
    authentication_service: AuthenticationService
    authorization_service: ProjectAuthorizationService
    export_service: AuditableExportService
    export_artifact_lifecycle: ExportArtifactLifecycleService
    artifact_storage: ArtifactStorageProvider
    artifact_scanner: ArtifactSecurityScanner
    artifact_maintenance: ArtifactMaintenanceWorker | None = None
    task_service: AsyncTaskService | None = None
    task_worker: TaskWorker | None = None
    vector_retrieval_service: VectorRetrievalService | None = None
    hybrid_retrieval_service: HybridSearchService | None = None
    scoring_service: ScoringExtractionService | None = None
    requirement_service: RequirementExtractionService | None = None
    technical_parameter_service: TechnicalParameterExtractionService | None = None
    response_matrix_service: ResponseMatrixService | None = None
    analysis_run_service: AnalysisRunService | None = None
    review_agent_service: ReviewAgentService | None = None


def create_app(
    *,
    data_dir: Path | None = None,
    ocr_provider: OCRProvider | None = None,
    scoring_service: ScoringExtractionService | None = None,
    requirement_service: RequirementExtractionService | None = None,
    technical_parameter_service: TechnicalParameterExtractionService | None = None,
    retrieval_mode: str = "keyword",
    vector_retrieval_service: VectorRetrievalService | None = None,
    hybrid_retrieval_service: HybridSearchService | None = None,
    enable_ocr_worker: bool = False,
    ocr_worker_poll_interval_seconds: float = 1.0,
    export_approval: ExportApprovalConfig | None = None,
    authentication_service: AuthenticationService | None = None,
    artifact_storage: ArtifactStorageProvider | None = None,
    artifact_scanner: ArtifactSecurityScanner | None = None,
    artifact_retention_days: int = 7,
    enable_artifact_maintenance: bool = False,
    artifact_maintenance_poll_interval_seconds: float = 300.0,
    task_worker: TaskWorker | None = None,
) -> FastAPI:
    root = resolve_data_root(data_dir)
    root.mkdir(parents=True, exist_ok=True)

    selected_ocr_provider = ocr_provider or build_ocr_provider_from_environment()

    database_path = root / DATABASE_FILENAME
    project_repository = ProjectRepository(database_path)
    document_repository = DocumentRepository(database_path)
    audit_repository = AuditRepository(database_path)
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
    selected_artifact_storage = artifact_storage or LocalArtifactStorageProvider(root)
    selected_artifact_scanner = artifact_scanner
    if selected_artifact_scanner is None:
        from application import NoopArtifactSecurityScanner

        selected_artifact_scanner = NoopArtifactSecurityScanner()
    project_lifecycle_service = ProjectLifecycleService(
        project_repository=project_repository,
        document_repository=document_repository,
        audit_repository=audit_repository,
        storage_root=document_service_config.storage_root,
        temp_root=document_service_config.temp_root,
        policy_engine=policy_engine,
        export_approval=(
            export_approval
            if export_approval is not None
            else build_export_approval_config_from_environment()
        ),
        artifact_storage=selected_artifact_storage,
    )
    response_matrix_service = ResponseMatrixService(repository=document_repository)
    identity_repository = IdentityRepository(database_path)
    export_repository = ExportRepository(database_path)
    export_service = AuditableExportService(
        repository=document_repository,
        export_repository=export_repository,
        artifact_retention_days=artifact_retention_days,
    )
    export_artifact_lifecycle = ExportArtifactLifecycleService(
        repository=export_repository,
        storage=selected_artifact_storage,
    )
    analysis_run_service = AnalysisRunService(
        document_repository=document_repository,
        requirement_service=requirement_service,
        scoring_service=scoring_service,
        technical_parameter_service=technical_parameter_service,
        response_matrix_service=response_matrix_service,
    )
    review_agent_service = ReviewAgentService(document_repository=document_repository)
    artifact_maintenance = (
        ArtifactMaintenanceWorker(
            lifecycle=export_artifact_lifecycle,
            poll_interval_seconds=artifact_maintenance_poll_interval_seconds,
        )
        if enable_artifact_maintenance
        else None
    )
    task_repository = TaskRepository(database_path)
    task_service = AsyncTaskService(repository=task_repository)
    selected_authentication_service = authentication_service or AuthenticationService(
        config=AuthConfig(AuthMode.DEVELOPMENT, DeploymentMode.PUBLIC_DEMO),
        provider=ConfiguredIdentityProvider(),
    )
    selected_authentication_service = replace(
        selected_authentication_service,
        user_directory=identity_repository,
    )
    authorization_service = ProjectAuthorizationService(
        project_repository=project_repository,
        identity_repository=identity_repository,
        auth_config=selected_authentication_service.config,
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
        if artifact_maintenance is not None:
            artifact_maintenance.start()
        if task_worker is not None:
            task_worker.start()
        try:
            yield
        finally:
            worker = cast(OcrTaskWorker | None, app.state.ocr_worker)
            if worker is not None:
                worker.stop()
            if artifact_maintenance is not None:
                artifact_maintenance.stop()
            if task_worker is not None:
                task_worker.stop()

    app = FastAPI(title="bid-policy-engine", version="0.1.0", lifespan=lifespan)
    app.state.bundle = AppBundle(
        project_repository=project_repository,
        document_repository=document_repository,
        audit_repository=audit_repository,
        retrieval_service=retrieval_service,
        retrieval_mode=retrieval_mode,
        project_service=project_service,
        project_lifecycle_service=project_lifecycle_service,
        document_service_config=document_service_config,
        document_parser=document_parser,
        ocr_provider=selected_ocr_provider,
        policy_engine=policy_engine,
        scoring_service=scoring_service,
        requirement_service=requirement_service,
        technical_parameter_service=technical_parameter_service,
        response_matrix_service=response_matrix_service,
        analysis_run_service=analysis_run_service,
        review_agent_service=review_agent_service,
        identity_repository=identity_repository,
        authentication_service=selected_authentication_service,
        authorization_service=authorization_service,
        export_service=export_service,
        export_artifact_lifecycle=export_artifact_lifecycle,
        artifact_storage=selected_artifact_storage,
        artifact_scanner=selected_artifact_scanner,
        artifact_maintenance=artifact_maintenance,
        task_service=task_service,
        task_worker=task_worker,
        vector_retrieval_service=vector_retrieval_service,
        hybrid_retrieval_service=hybrid_retrieval_service,
    )
    app.state.ocr_worker = None

    @app.middleware("http")
    async def assign_request_id(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request.state.request_id = request.headers.get("x-request-id") or uuid4().hex
        if request.url.path.startswith("/v1/"):
            authorization = request.headers.get("authorization")
            credential = None
            if authorization is not None:
                parts = authorization.split(" ", 1)
                if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
                    return JSONResponse(
                        status_code=401,
                        content={
                            "code": "INVALID_CREDENTIALS",
                            "message": "invalid credentials",
                            "request_id": request.state.request_id,
                        },
                    )
                credential = AuthCredential(parts[1].strip())
            try:
                request.state.principal = selected_authentication_service.authenticate(
                    credential=credential
                )
            except AuthenticationError as exc:
                return JSONResponse(
                    status_code=401,
                    content={
                        "code": exc.code,
                        "message": str(exc),
                        "request_id": request.state.request_id,
                    },
                )
            project_id = _project_id_from_request(request)
            permission = _permission_for_request(request)
            if request.url.path.startswith("/v1/operations/") and not (
                request.state.principal.is_authenticated
                or request.state.principal.is_local_development_identity
            ):
                return JSONResponse(
                    status_code=403,
                    content={
                        "code": "PERMISSION_DENIED",
                        "message": "operations access denied",
                        "request_id": request.state.request_id,
                    },
                )
            if project_id is not None and request.url.path.endswith(":validate"):
                permissions = (
                    Permission.RESPONSE_MATRIX_EDIT,
                    Permission.RESPONSE_MATRIX_REVIEW,
                )
                try:
                    for candidate in permissions:
                        try:
                            authorization_service.authorize(
                                principal=request.state.principal,
                                project_id=project_id,
                                permission=candidate,
                            )
                            break
                        except PermissionDeniedError:
                            continue
                    else:
                        raise PermissionDeniedError()
                except ProjectNotVisibleError:
                    return JSONResponse(
                        status_code=404,
                        content={
                            "code": "PROJECT_NOT_FOUND",
                            "message": "project was not found",
                            "request_id": request.state.request_id,
                        },
                    )
                except PermissionDeniedError:
                    return JSONResponse(
                        status_code=403,
                        content={
                            "code": "PERMISSION_DENIED",
                            "message": "permission denied",
                            "request_id": request.state.request_id,
                        },
                    )
            elif project_id is not None and permission is not None:
                try:
                    selected_authorization = authorization_service
                    selected_authorization.authorize(
                        principal=request.state.principal,
                        project_id=project_id,
                        permission=permission,
                    )
                except ProjectNotVisibleError:
                    return JSONResponse(
                        status_code=404,
                        content={
                            "code": "PROJECT_NOT_FOUND",
                            "message": "project was not found",
                            "request_id": request.state.request_id,
                        },
                    )
                except PermissionDeniedError:
                    return JSONResponse(
                        status_code=403,
                        content={
                            "code": "PERMISSION_DENIED",
                            "message": "permission denied",
                            "request_id": request.state.request_id,
                        },
                    )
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

    @app.post("/v1/projects/{project_id}/tasks")
    def create_async_task(
        project_id: str,
        payload: AsyncTaskCreateRequest,
        request: Request,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, object]:
        if not idempotency_key or not idempotency_key.strip():
            raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "Idempotency-Key is required")
        bundle = request.app.state.bundle
        if bundle.task_service is None:
            raise ApiError(503, "TASK_SERVICE_UNAVAILABLE", "task service is unavailable")
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        try:
            row = bundle.task_service.create(
                project_id=project_id,
                task_type=payload.task_type,
                requested_by=_request_actor(request),
                request_id=request.state.request_id,
                idempotency_key=idempotency_key.strip(),
                input_snapshot_id=payload.input_snapshot_id,
                execution_context=_build_execution_context(
                    policy_engine=bundle.policy_engine,
                    project=project,
                    request_id=request.state.request_id,
                ),
            )
        except ValueError as exc:
            if str(exc) == "IDEMPOTENCY_KEY_CONFLICT":
                raise ApiError(
                    409,
                    "IDEMPOTENCY_KEY_CONFLICT",
                    "idempotency key was already used for a different request",
                ) from exc
            raise
        return {"task": _task_payload(row)}

    @app.get("/v1/projects/{project_id}/tasks/{task_id}")
    def get_async_task(project_id: str, task_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        if bundle.task_service is None:
            raise ApiError(503, "TASK_SERVICE_UNAVAILABLE", "task service is unavailable")
        _get_project_or_404(bundle=bundle, project_id=project_id)
        row = bundle.task_service.repository.get(task_id=task_id, project_id=project_id)
        if row is None:
            raise ApiError(404, "TASK_NOT_FOUND", "task was not found")
        return {"task": _task_payload(row)}

    @app.get("/v1/projects/{project_id}/tasks")
    def list_async_tasks(project_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        if bundle.task_service is None:
            raise ApiError(503, "TASK_SERVICE_UNAVAILABLE", "task service is unavailable")
        _get_project_or_404(bundle=bundle, project_id=project_id)
        rows = bundle.task_service.repository.list(project_id=project_id)
        return {"project_id": project_id, "tasks": [_task_payload(row) for row in rows]}

    @app.post("/v1/projects/{project_id}/tasks/{task_id}:cancel")
    def cancel_async_task(project_id: str, task_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        if bundle.task_service is None:
            raise ApiError(503, "TASK_SERVICE_UNAVAILABLE", "task service is unavailable")
        _get_project_or_404(bundle=bundle, project_id=project_id)
        if not bundle.task_service.cancel(task_id=task_id, project_id=project_id):
            raise ApiError(404, "TASK_NOT_FOUND", "task was not found or is not cancellable")
        row = bundle.task_service.repository.get(task_id=task_id, project_id=project_id)
        return {"task": _task_payload(row)} if row is not None else {"task_id": task_id}

    @app.post("/v1/projects/{project_id}/tasks/{task_id}:recover")
    def recover_async_task(project_id: str, task_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        if bundle.task_service is None:
            raise ApiError(503, "TASK_SERVICE_UNAVAILABLE", "task service is unavailable")
        _get_project_or_404(bundle=bundle, project_id=project_id)
        if not bundle.task_service.recover(task_id=task_id, project_id=project_id):
            raise ApiError(409, "TASK_NOT_RECOVERABLE", "task is not recoverable")
        row = bundle.task_service.repository.get(task_id=task_id, project_id=project_id)
        return {"task": _task_payload(row)} if row is not None else {"task_id": task_id}

    @app.get("/v1/auth/session")
    def auth_session(request: Request) -> dict[str, object]:
        principal = _request_principal(request)
        return {
            "current_user": _current_user_payload(principal),
            "user_id": principal.user_id,
            "display_name": principal.display_name,
            "email": principal.email,
            "tenant_id": principal.tenant_id,
            "roles": list(principal.roles),
            "auth_mode": principal.auth_mode,
            "issuer": principal.issuer,
            "subject": principal.subject,
            "authentication_method": principal.authentication_method.value,
            "is_authenticated": principal.is_authenticated,
        }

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
        principal = _request_principal(request)
        if not principal.is_authenticated:
            raise ApiError(401, "AUTHENTICATION_REQUIRED", "authentication is required")
        try:
            project = bundle.project_service.create_project(
                name=payload.name,
                data_level=payload.data_level,
                deployment_mode=payload.deployment_mode,
            )
        except ValueError as exc:
            raise _project_service_http_error(exc) from exc
        bundle.identity_repository.upsert_user(
            user_id=principal.user_id,
            display_name=principal.display_name,
            email=principal.email,
        )
        bundle.identity_repository.set_project_member(
            project_id=project.project_id,
            user_id=principal.user_id,
            role=ProjectRole.OWNER,
        )
        return _project_payload(project)

    @app.get("/v1/projects/{project_id}")
    def get_project(project_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        return _project_payload(project)

    @app.get("/v1/projects")
    def list_projects(request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        principal = _request_principal(request)
        if principal.is_local_development_identity:
            projects = bundle.project_repository.list_projects()
        else:
            visible = bundle.identity_repository.list_project_ids_for_user(
                user_id=principal.user_id
            )
            projects = [
                project
                for project in bundle.project_repository.list_projects()
                if project.project_id in visible
            ]
        return cast(
            dict[str, object],
            jsonable_encoder(
                {
                    "projects": [_project_payload(project) for project in projects],
                    "total": len(projects),
                }
            ),
        )

    @app.get("/v1/projects/{project_id}/permissions")
    def project_permissions(project_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        principal = _request_principal(request)
        access = bundle.authorization_service.authorize(
            principal=principal, project_id=project_id, permission=Permission.PROJECT_READ
        )
        return {
            "project_id": project_id,
            "role": None if access.role is None else access.role.value,
            "permissions": sorted(permission.value for permission in access.permissions),
        }

    @app.get("/v1/projects/{project_id}/members")
    def list_project_members(project_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        principal = _request_principal(request)
        bundle.authorization_service.authorize(
            principal=principal, project_id=project_id, permission=Permission.PROJECT_READ
        )
        members = bundle.identity_repository.list_project_members(project_id=project_id)
        return {"project_id": project_id, "members": members, "total": len(members)}

    @app.put("/v1/projects/{project_id}/members")
    def upsert_project_member(
        project_id: str, payload: ProjectMemberUpsertRequest, request: Request
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        principal = _request_principal(request)
        bundle.authorization_service.authorize(
            principal=principal,
            project_id=project_id,
            permission=Permission.PROJECT_MANAGE_MEMBERS,
        )
        bundle.identity_repository.upsert_user(
            user_id=payload.user_id, display_name=payload.display_name
        )
        bundle.identity_repository.set_project_member(
            project_id=project_id, user_id=payload.user_id, role=payload.role
        )
        return {
            "project_id": project_id,
            "user_id": payload.user_id,
            "display_name": payload.display_name,
            "role": payload.role.value,
        }

    @app.delete("/v1/projects/{project_id}")
    def delete_project(project_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        context = _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        try:
            summary = bundle.project_lifecycle_service.delete_project(
                context=context, actor=_request_actor(request)
            )
        except ProjectAuditUnavailableError as exc:
            raise ApiError(
                503,
                "AUDIT_UNAVAILABLE",
                "project delete was refused because it could not be audited",
            ) from exc
        if summary is None:
            raise ApiError(404, "PROJECT_NOT_FOUND", "project was not found")
        return {
            "deleted": True,
            "project_id": summary.project_id,
            "purged": summary.as_payload(),
        }

    @app.get("/v1/projects/{project_id}/export")
    def export_project(
        project_id: str,
        request: Request,
        export_approval: Annotated[str | None, Header(alias=EXPORT_APPROVAL_HEADER)] = None,
    ) -> Response:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        context = _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        try:
            export = bundle.project_lifecycle_service.export_project(
                context=context,
                approval_token=export_approval,
                actor=_request_actor(request),
            )
        except ProjectExportDeniedError as exc:
            raise ApiError(403, exc.code, exc.message) from exc
        if export is None:
            raise ApiError(404, "PROJECT_NOT_FOUND", "project was not found")
        return Response(
            content=export.content,
            media_type=export.media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{export.filename}"',
                "x-request-id": request.state.request_id,
            },
        )

    @app.post("/v1/projects/{project_id}/export-runs")
    def create_export_run(
        project_id: str,
        payload: ExportRunCreateRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        export_approval: Annotated[str | None, Header(alias=EXPORT_APPROVAL_HEADER)] = None,
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        context = _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        try:
            bundle.project_lifecycle_service.authorize_export(
                context=context,
                approval_token=export_approval,
                actor=_request_actor(request),
            )
        except ProjectExportDeniedError as exc:
            raise ApiError(403, exc.code, exc.message) from exc
        if idempotency_key:
            existing = bundle.export_service.export_repository.get_by_idempotency(
                project_id=project_id, idempotency_key=idempotency_key
            )
            if existing is not None:
                if (
                    existing["export_type"] != payload.export_type.value
                    or existing["export_mode"] != payload.export_mode.value
                ):
                    raise ApiError(
                        409,
                        "EXPORT_IDEMPOTENCY_CONFLICT",
                        "idempotency key was already used with different export parameters",
                    )
                _record_export_audit(
                    bundle=bundle,
                    project=project,
                    request=request,
                    export_run_id=existing["export_run_id"],
                    export_type=existing["export_type"],
                    export_mode=existing["export_mode"],
                    reused=True,
                )
                return {"export_run": _export_run_payload(existing)}
        try:
            generated = bundle.export_service.create(
                project=project,
                export_type=payload.export_type,
                export_mode=payload.export_mode,
                requested_by=_request_actor(request),
                creator_identity=_principal_summary_payload(_request_principal(request)),
                idempotency_key=idempotency_key,
            )
        except ExportEligibilityError as exc:
            raise ApiError(
                409, exc.code, "export eligibility check failed", details={"items": exc.details}
            ) from exc
        suffix = generated.file_name.rsplit(".", 1)[-1]
        storage_key = f"exports/{project_id}/{generated.artifact_id}.{suffix}"
        try:
            stored = bundle.artifact_storage.put(
                storage_key=storage_key,
                content=generated.content,
            )
            if stored.size_bytes != len(generated.content) or stored.sha256 != generated.sha256:
                raise StorageError("stored artifact metadata mismatch")
            try:
                scan = bundle.artifact_scanner.scan(
                    artifact_id=generated.artifact_id,
                    content=generated.content,
                )
            except Exception as exc:
                raise StorageError("artifact security scan failed") from exc
            bundle.export_service.export_repository.update_scan(
                artifact_id=generated.artifact_id,
                scan_status=scan.status.value,
                scanner_name=scan.scanner_name,
                scanner_version=scan.scanner_version,
                scan_error_code=scan.error_code,
            )
            if scan.status is not ArtifactScanStatus.CLEAN:
                raise StorageError("artifact security scan did not pass")
            bundle.export_service.export_repository.complete_run(
                export_run_id=generated.export_run_id,
                artifact_id=generated.artifact_id,
            )
        except StorageError as exc:
            try:
                bundle.artifact_storage.delete(storage_key=storage_key)
            except StorageError:
                pass
            bundle.export_service.export_repository.fail_run(
                export_run_id=generated.export_run_id,
                safe_error_code="EXPORT_SERVICE_UNAVAILABLE",
            )
            raise ApiError(
                503, "EXPORT_SERVICE_UNAVAILABLE", "export artifact could not be stored"
            ) from exc
        row = bundle.export_service.export_repository.get_run(export_run_id=generated.export_run_id)
        if row is None:
            raise ApiError(503, "EXPORT_SERVICE_UNAVAILABLE", "export run could not be read")
        _record_export_audit(
            bundle=bundle,
            project=project,
            request=request,
            export_run_id=generated.export_run_id,
            export_type=payload.export_type.value,
            export_mode=payload.export_mode.value,
            reused=False,
        )
        return {"export_run": _export_run_payload(row)}

    @app.get("/v1/projects/{project_id}/export-runs")
    def list_export_runs(project_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        _get_project_or_404(bundle=bundle, project_id=project_id)
        rows = bundle.export_service.export_repository.list_runs(project_id=project_id)
        return {
            "project_id": project_id,
            "export_runs": [_export_run_payload(row) for row in rows],
            "total": len(rows),
        }

    @app.get("/v1/export-runs/{export_run_id}")
    def get_export_run(
        export_run_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project, row = _get_export_run_scope_or_404(
            bundle=bundle,
            export_run_id=export_run_id,
            project_id=project_id,
        )
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.EXPORT_DOWNLOAD,
            not_found_code="EXPORT_RUN_NOT_FOUND",
            not_found_message="export run was not found",
        )
        return {"export_run": _export_run_payload(row)}

    @app.get("/v1/export-artifacts/{artifact_id}/download")
    def download_export_artifact(
        artifact_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> Response:
        bundle = request.app.state.bundle
        project = _get_export_artifact_scope_or_404(
            bundle=bundle,
            artifact_id=artifact_id,
            project_id=project_id,
        )
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.EXPORT_DOWNLOAD,
            not_found_code="EXPORT_ARTIFACT_NOT_FOUND",
            not_found_message="export artifact was not found",
        )
        try:
            row, content = bundle.export_artifact_lifecycle.validate_download(
                artifact_id=artifact_id,
                project_id=project.project_id,
            )
        except ExportArtifactValidationError as exc:
            status = 404 if exc.code == "EXPORT_ARTIFACT_NOT_FOUND" else 409
            raise ApiError(status, exc.code, "export artifact is not available") from exc
        _record_export_audit(
            bundle=bundle,
            project=project,
            request=request,
            export_run_id=row["export_run_id"],
            export_type="ARTIFACT_DOWNLOAD",
            export_mode="DOWNLOAD",
            reused=False,
        )
        if isinstance(bundle.artifact_storage, S3ArtifactStorageProvider):
            try:
                download_url = bundle.artifact_storage.generate_download_url(
                    storage_key=str(row["storage_key"]),
                    expires_in=bundle.artifact_storage.presign_seconds,
                )
            except StorageError as exc:
                raise ApiError(
                    503,
                    "EXPORT_SERVICE_UNAVAILABLE",
                    "export artifact could not be prepared for download",
                ) from exc
            if download_url is None:
                raise ApiError(
                    503,
                    "EXPORT_SERVICE_UNAVAILABLE",
                    "export artifact could not be prepared for download",
                )
            return RedirectResponse(
                url=download_url,
                status_code=307,
                headers={"x-request-id": request.state.request_id},
            )
        file_name = str(row["file_name"])
        ascii_file_name = file_name.encode("ascii", "replace").decode("ascii").replace("?", "_")
        return Response(
            content=content,
            media_type=row["media_type"],
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{ascii_file_name}"; '
                    f"filename*=UTF-8''{quote(file_name)}"
                ),
                "x-request-id": request.state.request_id,
            },
        )

    @app.post("/v1/projects/{project_id}/export-artifacts:reconcile")
    def reconcile_export_artifacts(
        project_id: str,
        request: Request,
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        summary = bundle.export_artifact_lifecycle.reconcile(project_id=project_id)
        _record_export_audit(
            bundle=bundle,
            project=project,
            request=request,
            export_run_id="reconciliation",
            export_type="ARTIFACT_RECONCILIATION",
            export_mode="MAINTENANCE",
            reused=False,
        )
        return {"project_id": project_id, **summary.as_payload()}

    @app.post("/v1/operations/artifacts:reconcile")
    def reconcile_all_export_artifacts(request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        summary = bundle.export_artifact_lifecycle.reconcile_all()
        return {"scope": "all_projects", **summary.as_payload()}

    @app.get("/v1/operations/artifacts/metrics")
    def artifact_governance_metrics(request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        return {
            "scope": "all_projects",
            "artifacts": bundle.export_service.export_repository.artifact_governance_counts(),
        }

    @app.get("/v1/projects/{project_id}/audit-events")
    def list_project_audit_events(
        project_id: str,
        request: Request,
        limit: Annotated[int, Query(ge=1, le=AUDIT_EVENT_PAGE_LIMIT)] = AUDIT_EVENT_PAGE_LIMIT,
    ) -> dict[str, object]:
        # The trail deliberately outlives the project, so this route does not require the
        # project row to still exist: the record of a delete must stay readable afterwards.
        # Isolation comes from the path parameter, which is always part of the predicate,
        # and an unknown id simply yields an empty list instead of leaking existence.
        bundle = request.app.state.bundle
        events = bundle.audit_repository.list_events(project_id=project_id, limit=limit)
        return {
            "project_id": project_id,
            "events": [_audit_event_payload(event) for event in events],
            "total": len(events),
        }

    @app.post("/v1/projects/{project_id}/search")
    def search_project_blocks(
        project_id: str,
        payload: ProjectSearchRequest,
        request: Request,
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        context = _build_execution_context(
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
            if bundle.retrieval_mode == "vector":
                result = document_api.search_vectors(query=query, execution_context=context)
            elif bundle.retrieval_mode == "hybrid":
                result = document_api.search_hybrid(query=query, execution_context=context)
            else:
                result = document_api.search_blocks(query=query)
        except sqlite3.Error as exc:
            raise ApiError(503, "RETRIEVAL_STORAGE_ERROR", "retrieval store unavailable") from exc
        except RuntimeError as exc:
            raise _retrieval_runtime_error(exc) from exc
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
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.PROJECT_READ,
            not_found_code="SCORING_RUN_NOT_FOUND",
            not_found_message="scoring run was not found",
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

    @app.post("/v1/projects/{project_id}/requirement-runs")
    def create_requirement_run(
        project_id: str,
        payload: RequirementRunCreateRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        service = bundle.requirement_service
        if service is None:
            raise ApiError(
                503,
                "REQUIREMENT_SERVICE_UNAVAILABLE",
                "requirement extraction is not configured for this deployment",
            )
        context = _build_execution_context(
            policy_engine=bundle.policy_engine, project=project, request_id=request.state.request_id
        )
        try:
            result = _document_api(bundle=bundle, project=project).extract_requirements(
                project_id=project_id,
                document_id=payload.document_id,
                execution_context=context,
                model_name=service.model_name,
                prompt_version=service.prompt_version,
                idempotency_key=idempotency_key,
                timeout_seconds=payload.timeout_seconds,
                max_retries=payload.max_retries,
            )
        except DocumentServiceError as exc:
            raise _document_service_http_error(exc) from exc
        except TimeoutError as exc:
            raise ApiError(
                504,
                "REQUIREMENT_EXTRACTION_TIMEOUT",
                "requirement extraction is still running",
            ) from exc
        except ValueError as exc:
            raise _requirement_value_http_error(exc) from exc
        except RuntimeError as exc:
            raise ApiError(
                503,
                "REQUIREMENT_SERVICE_ERROR",
                "requirement extraction could not be completed",
            ) from exc
        except sqlite3.Error as exc:
            raise ApiError(
                503, "REQUIREMENT_STORAGE_ERROR", "requirement store unavailable"
            ) from exc
        # The run id is not part of the extraction result, and a client needs it to poll
        # GET /v1/requirement-runs/{run_id}, so the created run is returned alongside it.
        view = bundle.document_repository.get_latest_requirement_run(
            project_id=project.project_id, document_id=payload.document_id
        )
        return {
            "result": result,
            "requirement_run": None if view is None else view.model_dump(mode="json"),
        }

    @app.get("/v1/requirement-runs/{run_id}")
    def get_requirement_run(
        run_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_requirement_run_scope_or_404(
            bundle=bundle,
            run_id=run_id,
            project_id=project_id,
        )
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.PROJECT_READ,
            not_found_code="REQUIREMENT_RUN_NOT_FOUND",
            not_found_message="requirement run was not found",
        )
        view = bundle.document_repository.get_requirement_run_by_run_id(
            project_id=project.project_id, run_id=run_id
        )
        if view is None:
            raise ApiError(404, "REQUIREMENT_RUN_NOT_FOUND", "requirement run was not found")
        return {"requirement_run": view.model_dump(mode="json")}

    @app.post("/v1/projects/{project_id}/technical-parameter-runs")
    def create_technical_parameter_run(
        project_id: str,
        payload: TechnicalParameterRunCreateRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        service = bundle.technical_parameter_service
        if service is None:
            raise ApiError(
                503,
                "TECHNICAL_PARAMETER_SERVICE_UNAVAILABLE",
                "technical parameter extraction is not configured for this deployment",
            )
        context = _build_execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request.state.request_id,
        )
        document_api = _document_api(bundle=bundle, project=project)
        try:
            result = document_api.extract_technical_parameters(
                project_id=project_id,
                document_id=payload.document_id,
                execution_context=context,
                idempotency_key=idempotency_key,
                timeout_seconds=payload.timeout_seconds,
                max_retries=payload.max_retries,
            )
        except DocumentServiceError as exc:
            raise _document_service_http_error(exc) from exc
        except TechnicalParameterExtractionError as exc:
            raise _technical_parameter_service_http_error(exc) from exc
        except TimeoutError as exc:
            raise ApiError(
                504,
                "TECHNICAL_PARAMETER_EXTRACTION_TIMEOUT",
                "technical parameter extraction is still running",
            ) from exc
        except ValueError as exc:
            raise _technical_parameter_value_http_error(exc) from exc
        except RuntimeError as exc:
            raise ApiError(
                503,
                "TECHNICAL_PARAMETER_SERVICE_ERROR",
                "technical parameter extraction could not be completed",
            ) from exc
        except sqlite3.Error as exc:
            raise ApiError(
                503,
                "TECHNICAL_PARAMETER_STORAGE_ERROR",
                "technical parameter store unavailable",
            ) from exc
        view = bundle.document_repository.get_latest_technical_parameter_run(
            project_id=project.project_id,
            document_id=payload.document_id,
        )
        return {
            "result": result,
            "technical_parameter_run": None if view is None else view.model_dump(mode="json"),
        }

    @app.get("/v1/technical-parameter-runs/{run_id}")
    def get_technical_parameter_run(
        run_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_technical_parameter_run_scope_or_404(
            bundle=bundle,
            run_id=run_id,
            project_id=project_id,
        )
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.PROJECT_READ,
            not_found_code="TECHNICAL_PARAMETER_RUN_NOT_FOUND",
            not_found_message="technical parameter run was not found",
        )
        try:
            view = _document_api(bundle=bundle, project=project).get_technical_parameter_run(
                project_id=project.project_id,
                run_id=run_id,
            )
        except ValueError as exc:
            raise _technical_parameter_value_http_error(exc) from exc
        except RuntimeError as exc:
            raise ApiError(503, "TECHNICAL_PARAMETER_SERVICE_ERROR", str(exc)) from exc
        except sqlite3.Error as exc:
            raise ApiError(
                503,
                "TECHNICAL_PARAMETER_STORAGE_ERROR",
                "technical parameter store unavailable",
            ) from exc
        return {"technical_parameter_run": view.model_dump(mode="json")}

    @app.get("/v1/projects/{project_id}/technical-parameters")
    def list_technical_parameters(project_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        service = bundle.technical_parameter_service
        if service is None:
            raise ApiError(
                503,
                "TECHNICAL_PARAMETER_SERVICE_UNAVAILABLE",
                "technical parameter extraction is not configured for this deployment",
            )
        try:
            parameters = _document_api(bundle=bundle, project=project).list_technical_parameters(
                project_id=project.project_id
            )
        except RuntimeError as exc:
            raise ApiError(503, "TECHNICAL_PARAMETER_SERVICE_ERROR", str(exc)) from exc
        except sqlite3.Error as exc:
            raise ApiError(
                503,
                "TECHNICAL_PARAMETER_STORAGE_ERROR",
                "technical parameter store unavailable",
            ) from exc
        return {
            "project_id": project.project_id,
            "technical_parameters": [item.model_dump(mode="json") for item in parameters],
            "total": len(parameters),
        }

    @app.post("/v1/projects/{project_id}/analysis-runs")
    def create_analysis_run(
        project_id: str,
        payload: AnalysisRunCreateRequest,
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
        service = _analysis_run_service(bundle)
        try:
            run = service.run_analysis(
                document_api=_document_api(bundle=bundle, project=project),
                project_id=project.project_id,
                document_id=payload.document_id,
                execution_context=context,
                idempotency_key=idempotency_key,
                timeout_seconds=payload.timeout_seconds,
                max_retries=payload.max_retries,
            )
        except TimeoutError as exc:
            raise ApiError(504, "ANALYSIS_RUN_TIMEOUT", "analysis run is still running") from exc
        except ValueError as exc:
            raise _analysis_value_http_error(exc) from exc
        except RuntimeError as exc:
            raise ApiError(
                503,
                "ANALYSIS_RUN_SERVICE_ERROR",
                "analysis run could not be completed",
            ) from exc
        except sqlite3.Error as exc:
            raise ApiError(
                503,
                "ANALYSIS_RUN_STORAGE_ERROR",
                "analysis run store unavailable",
            ) from exc
        return {"analysis_run": _analysis_run_payload(run)}

    @app.get("/v1/analysis-runs/{run_id}")
    def get_analysis_run(
        run_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_analysis_run_scope_or_404(
            bundle=bundle,
            run_id=run_id,
            project_id=project_id,
        )
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.PROJECT_READ,
            not_found_code="ANALYSIS_RUN_NOT_FOUND",
            not_found_message="analysis run was not found",
        )
        try:
            run = _analysis_run_service(bundle).get_analysis_run(
                project_id=project.project_id,
                run_id=run_id,
            )
        except ValueError as exc:
            raise _analysis_value_http_error(exc) from exc
        except sqlite3.Error as exc:
            raise ApiError(
                503,
                "ANALYSIS_RUN_STORAGE_ERROR",
                "analysis run store unavailable",
            ) from exc
        return {"analysis_run": _analysis_run_payload(run)}

    @app.post("/v1/projects/{project_id}/review-agent-runs")
    def create_review_agent_run(
        project_id: str,
        payload: ReviewAgentRunCreateRequest,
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
        service = _review_agent_service(bundle)
        try:
            run, suggestions = service.run_review_agent(
                project_id=project_id,
                execution_context=context,
                idempotency_key=idempotency_key,
            )
        except ValueError as exc:
            raise _review_agent_value_http_error(exc) from exc
        except ReviewAgentError as exc:
            raise ApiError(503, exc.code.upper(), exc.message) from exc
        except sqlite3.Error as exc:
            raise ApiError(
                503,
                "REVIEW_AGENT_STORAGE_ERROR",
                "review agent store unavailable",
            ) from exc
        return {
            "review_agent_run": _review_agent_run_payload(run),
            "review_suggestions": [_review_suggestion_payload(item) for item in suggestions],
            "total": len(suggestions),
        }

    @app.get("/v1/review-agent-runs/{run_id}")
    def get_review_agent_run(
        run_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_review_agent_run_scope_or_404(
            bundle=bundle,
            run_id=run_id,
            project_id=project_id,
        )
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.PROJECT_READ,
            not_found_code="REVIEW_AGENT_RUN_NOT_FOUND",
            not_found_message="review agent run was not found",
        )
        try:
            run = _review_agent_service(bundle).get_review_agent_run(
                project_id=project.project_id,
                run_id=run_id,
            )
        except ValueError as exc:
            raise _review_agent_value_http_error(exc) from exc
        except sqlite3.Error as exc:
            raise ApiError(
                503,
                "REVIEW_AGENT_STORAGE_ERROR",
                "review agent store unavailable",
            ) from exc
        return {"review_agent_run": _review_agent_run_payload(run)}

    @app.get("/v1/projects/{project_id}/review-suggestions")
    def list_review_suggestions(project_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        _get_project_or_404(bundle=bundle, project_id=project_id)
        latest_run = bundle.document_repository.get_latest_completed_review_agent_run(
            project_id=project_id
        )
        if latest_run is None:
            return {
                "project_id": project_id,
                "review_agent_run_id": None,
                "review_suggestions": [],
                "total": 0,
            }
        try:
            suggestions = _review_agent_service(bundle).list_review_suggestions(
                project_id=project_id,
                review_agent_run_id=latest_run.run_id,
            )
        except sqlite3.Error as exc:
            raise ApiError(
                503,
                "REVIEW_AGENT_STORAGE_ERROR",
                "review agent store unavailable",
            ) from exc
        return {
            "project_id": project_id,
            "review_agent_run_id": latest_run.run_id,
            "review_suggestions": [_review_suggestion_payload(item) for item in suggestions],
            "total": len(suggestions),
        }

    @app.get("/v1/projects/{project_id}/requirements")
    def list_requirements(
        project_id: str,
        request: Request,
        requirement_type: str | None = Query(None),
        review_status: Annotated[RequirementReviewStatus | None, Query()] = None,
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        _get_project_or_404(bundle=bundle, project_id=project_id)
        items = bundle.document_repository.list_requirement_items(
            project_id=project_id,
            requirement_type=requirement_type,
            review_status=None if review_status is None else review_status.value,
        )
        return {
            "project_id": project_id,
            "requirements": [item.model_dump(mode="json") for item in items],
            "total": len(items),
        }

    @app.post("/v1/projects/{project_id}/response-matrix")
    def create_response_matrix(project_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        _get_project_or_404(bundle=bundle, project_id=project_id)
        service = _response_matrix_service(bundle)
        items = service.create_matrix(project_id=project_id)
        return _matrix_items_payload(project_id=project_id, items=items)

    @app.get("/v1/projects/{project_id}/response-matrix")
    def list_response_matrix(
        project_id: str,
        request: Request,
        review_status: Annotated[RequirementReviewStatus | None, Query()] = None,
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        _get_project_or_404(bundle=bundle, project_id=project_id)
        items = _response_matrix_service(bundle).list_items(
            project_id=project_id,
            review_status=None if review_status is None else review_status.value,
        )
        return _matrix_items_payload(project_id=project_id, items=items)

    @app.patch("/v1/response-matrix/{matrix_item_id}")
    def update_response_matrix(
        matrix_item_id: str,
        payload: ResponseMatrixUpdateRequest,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_response_matrix_scope_or_404(
            bundle=bundle,
            matrix_item_id=matrix_item_id,
            project_id=project_id,
        )
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.RESPONSE_MATRIX_EDIT,
            not_found_code="MATRIX_ITEM_NOT_FOUND",
            not_found_message="response matrix item was not found",
        )
        service = _response_matrix_service(bundle)
        try:
            item = service.update_response(
                project_id=project.project_id,
                matrix_item_id=matrix_item_id,
                expected_version=payload.expected_version,
                response_text=payload.response_text,
                evidence=(
                    None
                    if payload.evidence is None
                    else [
                        EvidenceSelection(
                            document_id=selection.document_id,
                            page_number=selection.page_number,
                            block_id=selection.block_id,
                        )
                        for selection in payload.evidence
                    ]
                ),
            )
        except _MATRIX_ERRORS as exc:
            raise _matrix_http_error(exc) from exc
        return {"item": item.model_dump(mode="json")}

    @app.post("/v1/projects/{project_id}/response-matrix:validate")
    def validate_response_matrix(project_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        _get_project_or_404(bundle=bundle, project_id=project_id)
        service = _response_matrix_service(bundle)
        try:
            items = service.validate(project_id=project_id)
        except _MATRIX_ERRORS as exc:
            raise _matrix_http_error(exc) from exc
        return _matrix_items_payload(project_id=project_id, items=items)

    @app.get("/v1/response-matrix/{matrix_item_id}/validation")
    def get_response_matrix_validation(
        matrix_item_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_response_matrix_scope_or_404(
            bundle=bundle,
            matrix_item_id=matrix_item_id,
            project_id=project_id,
        )
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.PROJECT_READ,
            not_found_code="MATRIX_ITEM_NOT_FOUND",
            not_found_message="response matrix item was not found",
        )
        service = _response_matrix_service(bundle)
        try:
            item = service.get_item(project_id=project.project_id, matrix_item_id=matrix_item_id)
        except _MATRIX_ERRORS as exc:
            raise _matrix_http_error(exc) from exc
        return {
            "project_id": project.project_id,
            "matrix_item_id": item.matrix_item_id,
            "validation_status": item.validation_status.value,
            "rule_results": [result.model_dump(mode="json") for result in item.rule_results],
            "version": item.version,
        }

    @app.post("/v1/response-matrix/{matrix_item_id}:review")
    def review_response_matrix(
        matrix_item_id: str,
        payload: ResponseMatrixReviewRequest,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_response_matrix_scope_or_404(
            bundle=bundle,
            matrix_item_id=matrix_item_id,
            project_id=project_id,
        )
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.RESPONSE_MATRIX_REVIEW,
            not_found_code="MATRIX_ITEM_NOT_FOUND",
            not_found_message="response matrix item was not found",
        )
        service = _response_matrix_service(bundle)
        principal = _request_principal(request)
        try:
            current_item = service.get_item(
                project_id=project.project_id,
                matrix_item_id=matrix_item_id,
            )
        except _MATRIX_ERRORS as exc:
            raise _matrix_http_error(exc) from exc
        audit_event = _record_response_matrix_review_audit(
            bundle=bundle,
            project=project,
            request=request,
            matrix_item_id=matrix_item_id,
            previous_status=current_item.review_status,
            new_status=payload.review_status,
            actor=principal.user_id,
        )
        try:
            item, review = service.review(
                project_id=project.project_id,
                matrix_item_id=matrix_item_id,
                review_status=payload.review_status,
                expected_version=payload.expected_version,
                request_id=request.state.request_id,
                review_comment=payload.review_comment,
                reviewer_id=principal.user_id,
            )
        except _MATRIX_ERRORS as exc:
            _complete_response_matrix_review_audit(
                bundle=bundle,
                event_id=audit_event.event_id,
                result=AuditResult.FAILED,
                matrix_item_id=matrix_item_id,
                previous_status=current_item.review_status,
                new_status=payload.review_status,
            )
            raise _matrix_http_error(exc) from exc
        _complete_response_matrix_review_audit(
            bundle=bundle,
            event_id=audit_event.event_id,
            result=AuditResult.SUCCEEDED,
            matrix_item_id=review.matrix_item_id,
            previous_status=review.previous_status,
            new_status=review.new_status,
        )
        return {
            "item": item.model_dump(mode="json"),
            "review": _response_matrix_review_payload(bundle=bundle, review=review),
        }

    @app.get("/v1/response-matrix/{matrix_item_id}/review-history")
    def get_response_matrix_review_history(
        matrix_item_id: str,
        request: Request,
        project_id: str | None = Query(default=None),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_response_matrix_scope_or_404(
            bundle=bundle,
            matrix_item_id=matrix_item_id,
            project_id=project_id,
        )
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.PROJECT_READ,
            not_found_code="MATRIX_ITEM_NOT_FOUND",
            not_found_message="response matrix item was not found",
        )
        service = _response_matrix_service(bundle)
        try:
            history = service.list_review_history(
                project_id=project.project_id, matrix_item_id=matrix_item_id
            )
        except _MATRIX_ERRORS as exc:
            raise _matrix_http_error(exc) from exc
        return {
            "project_id": project.project_id,
            "matrix_item_id": matrix_item_id,
            "reviews": [
                _response_matrix_review_payload(bundle=bundle, review=record) for record in history
            ],
            "total": len(history),
        }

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
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.ANALYSIS_RUN,
            not_found_code="DOCUMENT_NOT_FOUND",
            not_found_message="document was not found",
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
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.ANALYSIS_RUN,
            not_found_code="DOCUMENT_NOT_FOUND",
            not_found_message="document was not found",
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
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.PROJECT_READ,
            not_found_code="OCR_TASK_NOT_FOUND",
            not_found_message="ocr task was not found",
        )
        document_api = _document_api(bundle=bundle, project=project)
        document = bundle.document_repository.get_document(
            project_id=project.project_id,
            document_id=task.document_id,
        )
        latest_parse_task = bundle.document_repository.get_latest_parse_task(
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
            "parse_task": _parse_task_payload(latest_parse_task) if latest_parse_task else None,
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
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.ANALYSIS_RUN,
            not_found_code="OCR_TASK_NOT_FOUND",
            not_found_message="ocr task was not found",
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
        document = bundle.document_repository.get_document(
            project_id=project.project_id,
            document_id=task.document_id,
        )
        latest_parse_task = bundle.document_repository.get_latest_parse_task(
            project_id=project.project_id,
            document_id=task.document_id,
        )
        return {
            "document": _document_payload(document) if document is not None else None,
            "parse_task": _parse_task_payload(latest_parse_task) if latest_parse_task else None,
            "ocr_task": _ocr_task_payload(started),
            "parsed_document": None,
        }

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
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.ANALYSIS_RUN,
            not_found_code="OCR_TASK_NOT_FOUND",
            not_found_message="ocr task was not found",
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
        latest_parse_task = bundle.document_repository.get_latest_parse_task(
            project_id=project.project_id,
            document_id=task.document_id,
        )
        parsed_document = document_api.get_parsed_document(
            project_id=project.project_id,
            document_id=task.document_id,
        )
        return {
            "document": _document_payload(document),
            "parse_task": _parse_task_payload(latest_parse_task) if latest_parse_task else None,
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
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.ANALYSIS_RUN,
            not_found_code="OCR_TASK_NOT_FOUND",
            not_found_message="ocr task was not found",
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
        latest_parse_task = bundle.document_repository.get_latest_parse_task(
            project_id=project.project_id,
            document_id=task.document_id,
        )
        return {
            "document": _document_payload(document) if document is not None else None,
            "parse_task": _parse_task_payload(latest_parse_task) if latest_parse_task else None,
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
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.ANALYSIS_RUN,
            not_found_code="OCR_TASK_NOT_FOUND",
            not_found_message="ocr task was not found",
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
        latest_parse_task = bundle.document_repository.get_latest_parse_task(
            project_id=project.project_id,
            document_id=task.document_id,
        )
        return {
            "document": _document_payload(document) if document is not None else None,
            "parse_task": _parse_task_payload(latest_parse_task) if latest_parse_task else None,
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
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.PROJECT_READ,
            not_found_code="DOCUMENT_NOT_FOUND",
            not_found_message="document was not found",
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
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.PROJECT_READ,
            not_found_code="DOCUMENT_NOT_FOUND",
            not_found_message="document was not found",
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
        _authorize_project_scope(
            bundle=bundle,
            request=request,
            project_id=project.project_id,
            permission=Permission.DOCUMENT_DELETE,
            not_found_code="DOCUMENT_NOT_FOUND",
            not_found_message="document was not found",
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


def _request_principal(request: Request) -> AuthPrincipal:
    principal = getattr(request.state, "principal", None)
    if isinstance(principal, AuthPrincipal):
        return principal
    # This is only reachable from non-v1/internal calls; all public v1 calls are
    # authenticated by the request middleware before routing.
    return AuthPrincipal(
        user_id="anonymous",
        display_name="Anonymous",
        is_authenticated=False,
        authentication_method=AuthenticationMethod.ANONYMOUS,
    )


def _request_actor(request: Request) -> str:
    principal = _request_principal(request)
    if not principal.is_authenticated:
        raise ApiError(401, "AUTHENTICATION_REQUIRED", "authentication is required")
    return principal.user_id


def _principal_summary_payload(principal: AuthPrincipal) -> dict[str, str | None]:
    return {
        "user_id": principal.user_id,
        "display_name": principal.display_name,
        "email": principal.email,
        "tenant_id": principal.tenant_id,
    }


def _authorize_project_scope(
    *,
    bundle: AppBundle,
    request: Request,
    project_id: str,
    permission: Permission,
    not_found_code: str,
    not_found_message: str,
) -> None:
    try:
        bundle.authorization_service.authorize(
            principal=_request_principal(request),
            project_id=project_id,
            permission=permission,
        )
    except ProjectNotVisibleError as exc:
        raise ApiError(404, not_found_code, not_found_message) from exc
    except PermissionDeniedError as exc:
        raise ApiError(403, "PERMISSION_DENIED", "permission denied") from exc


def _current_user_payload(principal: AuthPrincipal) -> dict[str, object]:
    return {
        "user_id": principal.user_id,
        "display_name": principal.display_name,
        "email": principal.email,
        "tenant_id": principal.tenant_id,
        "roles": list(principal.roles),
        "auth_mode": principal.auth_mode,
    }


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


def _export_run_payload(row: sqlite3.Row) -> dict[str, object]:
    payload = {
        "export_run_id": row["export_run_id"],
        "project_id": row["project_id"],
        "export_type": row["export_type"],
        "export_mode": row["export_mode"],
        "status": row["status"],
        "requested_by": row["requested_by"],
        "snapshot_version": row["snapshot_version"],
        "artifact_id": row["artifact_id"],
        "safe_error_code": row["safe_error_code"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
        "file_name": row["file_name"],
        "media_type": row["media_type"],
        "size_bytes": row["size_bytes"],
        "sha256": row["sha256"],
        "artifact_created_by": row["artifact_created_by"],
        "scan_status": row["scan_status"],
        "scanner_name": row["scanner_name"],
        "scanner_version": row["scanner_version"],
        "scan_error_code": row["scan_error_code"],
    }
    return payload


def _task_payload(row: sqlite3.Row | None) -> dict[str, object]:
    if row is None:
        return {}
    return {
        "task_id": row["task_id"],
        "project_id": row["project_id"],
        "task_type": row["task_type"],
        "status": row["status"],
        "requested_by": row["requested_by"],
        "request_id": row["request_id"],
        "idempotency_key": row["idempotency_key"],
        "provider_name": row["provider_name"],
        "provider_operation": row["provider_operation"],
        "input_snapshot_id": row["input_snapshot_id"],
        "input_hash": row["input_hash"],
        "checkpoint": json.loads(row["checkpoint_json"]),
        "attempt_count": row["attempt_count"],
        "max_attempts": row["max_attempts"],
        "next_retry_at": row["next_retry_at"],
        "started_at": row["started_at"],
        "heartbeat_at": row["heartbeat_at"],
        "completed_at": row["completed_at"],
        "failed_at": row["failed_at"],
        "error_code": row["error_code"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _record_export_audit(
    *,
    bundle: AppBundle,
    project: ProjectRecord,
    request: Request,
    export_run_id: str,
    export_type: str,
    export_mode: str,
    reused: bool,
) -> None:
    try:
        bundle.audit_repository.record_event(
            project_id=project.project_id,
            request_id=request.state.request_id,
            actor=_request_actor(request),
            action=AuditAction.PROJECT_EXPORT,
            result=AuditResult.SUCCEEDED,
            deployment_mode=project.deployment_mode,
            data_level=project.data_level,
            detail={
                "export_run_id": export_run_id,
                "export_type": export_type,
                "export_mode": export_mode,
                "reused": reused,
            },
        )
    except AuditWriteError:
        # Export remains usable if the metadata-only audit store is temporarily unavailable,
        # matching the existing read-only project export policy.
        return


def _record_response_matrix_review_audit(
    *,
    bundle: AppBundle,
    project: ProjectRecord,
    request: Request,
    matrix_item_id: str,
    previous_status: RequirementReviewStatus,
    new_status: RequirementReviewStatus,
    actor: str,
) -> AuditEventRecord:
    try:
        return bundle.audit_repository.record_event(
            project_id=project.project_id,
            request_id=request.state.request_id,
            actor=actor,
            action=AuditAction.RESPONSE_MATRIX_REVIEW,
            result=AuditResult.STARTED,
            deployment_mode=project.deployment_mode,
            data_level=project.data_level,
            detail={
                "matrix_item_id": matrix_item_id,
                "previous_status": previous_status.value,
                "new_status": new_status.value,
            },
        )
    except AuditWriteError as exc:
        raise ApiError(503, "AUDIT_UNAVAILABLE", "audit event could not be written") from exc


def _complete_response_matrix_review_audit(
    *,
    bundle: AppBundle,
    event_id: str,
    result: AuditResult,
    matrix_item_id: str,
    previous_status: RequirementReviewStatus,
    new_status: RequirementReviewStatus,
) -> None:
    try:
        bundle.audit_repository.complete_event(
            event_id=event_id,
            result=result,
            detail={
                "matrix_item_id": matrix_item_id,
                "previous_status": previous_status.value,
                "new_status": new_status.value,
            },
        )
    except AuditWriteError:
        return


def _response_matrix_review_payload(
    *, bundle: AppBundle, review: ResponseMatrixReviewRecord
) -> dict[str, object]:
    payload = cast(dict[str, object], review.model_dump(mode="json"))
    payload["reviewer"] = _reviewer_summary_payload(
        bundle=bundle,
        reviewer_id=review.reviewer_id,
    )
    return payload


def _reviewer_summary_payload(*, bundle: AppBundle, reviewer_id: str) -> dict[str, object]:
    summary = bundle.identity_repository.get_user_summary(user_id=reviewer_id)
    if summary is None:
        return {"user_id": reviewer_id, "display_name": None, "email": None}
    return {
        "user_id": summary["user_id"],
        "display_name": summary["display_name"],
        "email": summary["email"],
    }


def _audit_event_payload(event: AuditEventRecord) -> dict[str, object]:
    return cast(
        dict[str, object],
        jsonable_encoder(
            {
                "event_id": event.event_id,
                "project_id": event.project_id,
                "request_id": event.request_id,
                "actor": event.actor,
                "action": event.action,
                "result": event.result,
                "deployment_mode": event.deployment_mode,
                "data_level": event.data_level,
                "detail": event.detail,
                "created_at": event.created_at,
                "updated_at": event.updated_at,
                "archived": event.archived,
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
        vector_retrieval_service=bundle.vector_retrieval_service,
        hybrid_retrieval_service=bundle.hybrid_retrieval_service,
        requirement_service=bundle.requirement_service,
        scoring_service=bundle.scoring_service,
        technical_parameter_service=bundle.technical_parameter_service,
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


def _retrieval_runtime_error(exc: RuntimeError) -> ApiError:
    if isinstance(exc, RetrievalSecurityError):
        return ApiError(403, "RETRIEVAL_SECURITY_DENIED", "retrieval request denied")
    if isinstance(exc, RetrievalConfigurationError):
        return ApiError(503, "RETRIEVAL_NOT_CONFIGURED", "retrieval service is not configured")
    if isinstance(exc, RetrievalProviderError):
        return ApiError(503, "RETRIEVAL_PROVIDER_UNAVAILABLE", "retrieval provider unavailable")
    return ApiError(503, "RETRIEVAL_SERVICE_UNAVAILABLE", "retrieval service unavailable")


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


def _get_requirement_run_scope_or_404(
    *,
    bundle: AppBundle,
    run_id: str,
    project_id: str | None,
) -> ProjectRecord:
    actual_project_id = bundle.document_repository.get_requirement_run_project_id(run_id=run_id)
    if actual_project_id is None:
        raise ApiError(404, "REQUIREMENT_RUN_NOT_FOUND", "requirement run was not found")
    if project_id is not None and project_id != actual_project_id:
        raise ApiError(404, "REQUIREMENT_RUN_NOT_FOUND", "requirement run was not found")
    return _get_project_or_404(bundle=bundle, project_id=actual_project_id)


def _get_technical_parameter_run_scope_or_404(
    *,
    bundle: AppBundle,
    run_id: str,
    project_id: str | None,
) -> ProjectRecord:
    actual_project_id = bundle.document_repository.get_technical_parameter_run_project_id(
        run_id=run_id
    )
    if actual_project_id is None:
        raise ApiError(
            404,
            "TECHNICAL_PARAMETER_RUN_NOT_FOUND",
            "technical parameter run was not found",
        )
    if project_id is not None and project_id != actual_project_id:
        raise ApiError(
            404,
            "TECHNICAL_PARAMETER_RUN_NOT_FOUND",
            "technical parameter run was not found",
        )
    return _get_project_or_404(bundle=bundle, project_id=actual_project_id)


def _get_analysis_run_scope_or_404(
    *,
    bundle: AppBundle,
    run_id: str,
    project_id: str | None,
) -> ProjectRecord:
    actual_project_id = bundle.document_repository.get_analysis_run_project_id(run_id=run_id)
    if actual_project_id is None:
        raise ApiError(404, "ANALYSIS_RUN_NOT_FOUND", "analysis run was not found")
    if project_id is not None and project_id != actual_project_id:
        raise ApiError(404, "ANALYSIS_RUN_NOT_FOUND", "analysis run was not found")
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


def _get_response_matrix_scope_or_404(
    *,
    bundle: AppBundle,
    matrix_item_id: str,
    project_id: str | None,
) -> ProjectRecord:
    actual_project_id = bundle.document_repository.get_response_matrix_item_project_id(
        matrix_item_id=matrix_item_id
    )
    if actual_project_id is None:
        raise ApiError(404, "MATRIX_ITEM_NOT_FOUND", "response matrix item was not found")
    if project_id is not None and project_id != actual_project_id:
        raise ApiError(404, "MATRIX_ITEM_NOT_FOUND", "response matrix item was not found")
    return _get_project_or_404(bundle=bundle, project_id=actual_project_id)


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


def _technical_parameter_service_http_error(exc: TechnicalParameterExtractionError) -> ApiError:
    return ApiError(503, exc.code.upper(), exc.message)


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


def _requirement_value_http_error(exc: ValueError) -> ApiError:
    # Only the idempotency conflict is distinguishable and safe to name. Every other
    # ValueError becomes one fixed message so an internal string can never reach a client.
    if "idempotency_key" in str(exc):
        return ApiError(
            409,
            "IDEMPOTENCY_KEY_CONFLICT",
            "idempotency key was already used for a different request",
        )
    return ApiError(400, "REQUIREMENT_REQUEST_INVALID", "requirement extraction request is invalid")


def _technical_parameter_value_http_error(exc: ValueError) -> ApiError:
    message = str(exc)
    if "not found" in message:
        return ApiError(
            404,
            "TECHNICAL_PARAMETER_RUN_NOT_FOUND",
            "technical parameter run was not found",
        )
    if "document parse required" in message:
        return ApiError(
            400,
            "DOCUMENT_PARSE_REQUIRED",
            "document must be parsed before technical parameter extraction",
        )
    if "idempotency_key" in message:
        return ApiError(
            409,
            "IDEMPOTENCY_KEY_CONFLICT",
            "idempotency key was already used for a different request",
        )
    return ApiError(
        400,
        "TECHNICAL_PARAMETER_REQUEST_INVALID",
        "technical parameter extraction request is invalid",
    )


def _analysis_value_http_error(exc: ValueError) -> ApiError:
    message = str(exc)
    if "not found" in message:
        return ApiError(404, "ANALYSIS_RUN_NOT_FOUND", "analysis run was not found")
    if "document parse required" in message:
        return ApiError(
            400,
            "DOCUMENT_PARSE_REQUIRED",
            "document must be parsed before analysis",
        )
    if "idempotency_key" in message:
        return ApiError(
            409,
            "IDEMPOTENCY_KEY_CONFLICT",
            "idempotency key was already used for a different request",
        )
    return ApiError(400, "ANALYSIS_RUN_REQUEST_INVALID", "analysis run request is invalid")


def _review_agent_service(bundle: AppBundle) -> ReviewAgentService:
    service = bundle.review_agent_service
    if service is None:
        raise ApiError(
            503,
            "REVIEW_AGENT_SERVICE_UNAVAILABLE",
            "review agent service is not configured for this deployment",
        )
    return service


def _review_agent_run_payload(run: ReviewAgentRunRecord | ReviewAgentRunView) -> dict[str, object]:
    return cast(dict[str, object], jsonable_encoder(run.model_dump(mode="json")))


def _review_suggestion_payload(suggestion: ReviewSuggestionRecord) -> dict[str, object]:
    return cast(dict[str, object], jsonable_encoder(suggestion.model_dump(mode="json")))


def _review_agent_value_http_error(exc: ValueError) -> ApiError:
    message = str(exc)
    if "not found" in message:
        return ApiError(404, "REVIEW_AGENT_RUN_NOT_FOUND", "review agent run was not found")
    if "must not be empty" in message:
        return ApiError(
            400,
            "REVIEW_AGENT_REQUEST_INVALID",
            "review agent request is invalid",
        )
    if "idempotency_key" in message:
        return ApiError(
            409,
            "IDEMPOTENCY_KEY_CONFLICT",
            "idempotency key was already used for a different request",
        )
    return ApiError(400, "REVIEW_AGENT_REQUEST_INVALID", "review agent request is invalid")


def _get_review_agent_run_scope_or_404(
    *,
    bundle: AppBundle,
    run_id: str,
    project_id: str | None,
) -> ProjectRecord:
    actual_project_id = bundle.document_repository.get_review_agent_run_project_id(run_id=run_id)
    if actual_project_id is None:
        raise ApiError(404, "REVIEW_AGENT_RUN_NOT_FOUND", "review agent run was not found")
    if project_id is not None and project_id != actual_project_id:
        raise ApiError(404, "REVIEW_AGENT_RUN_NOT_FOUND", "review agent run was not found")
    return _get_project_or_404(bundle=bundle, project_id=actual_project_id)


def _get_export_run_scope_or_404(
    *,
    bundle: AppBundle,
    export_run_id: str,
    project_id: str | None,
) -> tuple[ProjectRecord, sqlite3.Row]:
    row = bundle.export_service.export_repository.get_run(export_run_id=export_run_id)
    if row is None:
        raise ApiError(404, "EXPORT_RUN_NOT_FOUND", "export run was not found")
    actual_project_id = str(row["project_id"])
    if project_id is not None and project_id != actual_project_id:
        raise ApiError(404, "EXPORT_RUN_NOT_FOUND", "export run was not found")
    return _get_project_or_404(bundle=bundle, project_id=actual_project_id), row


def _get_export_artifact_scope_or_404(
    *,
    bundle: AppBundle,
    artifact_id: str,
    project_id: str | None,
) -> ProjectRecord:
    actual_project_id = bundle.export_service.export_repository.get_artifact_project_id(
        artifact_id=artifact_id
    )
    if actual_project_id is None:
        raise ApiError(404, "EXPORT_ARTIFACT_NOT_FOUND", "export artifact was not found")
    if project_id is not None and project_id != actual_project_id:
        raise ApiError(404, "EXPORT_ARTIFACT_NOT_FOUND", "export artifact was not found")
    return _get_project_or_404(bundle=bundle, project_id=actual_project_id)


# Every failure the response-matrix service can raise, mapped to a stable code below.
_MATRIX_ERRORS = (
    ResponseMatrixItemNotFoundError,
    ResponseMatrixVersionConflictError,
    ReviewNotAllowedError,
    InvalidReviewTransitionError,
    EvidenceSourceNotFoundError,
    ValueError,
)


def _matrix_http_error(exc: Exception) -> ApiError:
    if isinstance(exc, ResponseMatrixItemNotFoundError):
        return ApiError(404, "MATRIX_ITEM_NOT_FOUND", "response matrix item was not found")
    if isinstance(exc, ResponseMatrixVersionConflictError):
        return ApiError(
            409,
            "RESPONSE_MATRIX_VERSION_CONFLICT",
            "response matrix item was modified by another request",
        )
    if isinstance(exc, InvalidReviewTransitionError):
        return ApiError(409, "INVALID_REVIEW_TRANSITION", str(exc))
    if isinstance(exc, ReviewNotAllowedError):
        return ApiError(409, "REVIEW_NOT_ALLOWED", str(exc))
    if isinstance(exc, EvidenceSourceNotFoundError):
        return ApiError(
            400, "EVIDENCE_SOURCE_NOT_FOUND", "evidence source block was not found in this project"
        )
    return ApiError(400, "RESPONSE_MATRIX_REQUEST_INVALID", "response matrix request is invalid")


def _response_matrix_service(bundle: AppBundle) -> ResponseMatrixService:
    service = bundle.response_matrix_service
    if service is None:
        raise ApiError(
            503,
            "RESPONSE_MATRIX_SERVICE_UNAVAILABLE",
            "response matrix service is not configured for this deployment",
        )
    return service


def _analysis_run_service(bundle: AppBundle) -> AnalysisRunService:
    service = bundle.analysis_run_service
    if service is None:
        raise ApiError(
            503,
            "ANALYSIS_RUN_SERVICE_UNAVAILABLE",
            "analysis run service is not configured for this deployment",
        )
    return service


def _analysis_run_payload(run: AnalysisRunRecord | AnalysisRunView) -> dict[str, object]:
    return cast(dict[str, object], jsonable_encoder(run.model_dump(mode="json")))


def _matrix_items_payload(
    *, project_id: str, items: Sequence[ResponseMatrixItem]
) -> dict[str, object]:
    return {
        "project_id": project_id,
        "items": [item.model_dump(mode="json") for item in items],
        "total": len(items),
    }


def _scoring_result_view_payload(view: ScoringResultView) -> dict[str, object]:
    return cast(dict[str, object], jsonable_encoder(view.model_dump(mode="json")))


LOCAL_DEV_DEPLOYMENT_MODE = DeploymentMode.PUBLIC_DEMO


def build_requirement_extraction_service(
    *,
    data_dir: Path | str | None,
    runtime_security_config: RuntimeSecurityConfig,
    requirement_llm_provider: LLMProvider | None,
    model_name: str,
    private_requirement_llm_provider: LLMProvider | None = None,
) -> RequirementExtractionService | None:
    """Assemble the requirement extraction service, or None when no provider is configured.

    Returning None is deliberate: the requirement routes then answer with a structured
    503 instead of the app silently substituting a stand-in provider.
    """
    if requirement_llm_provider is None:
        return None
    resolve_data_root(data_dir).mkdir(parents=True, exist_ok=True)
    repository = DocumentRepository(resolve_database_path(data_dir))
    return RequirementExtractionService(
        document_repository=repository,
        provider_registry=ProviderRegistry(
            public_llm=requirement_llm_provider,
            private_llm=private_requirement_llm_provider,
        ),
        runtime_security_config=runtime_security_config,
        response_matrix_service=ResponseMatrixService(repository=repository),
        model_name=model_name,
    )


def build_technical_parameter_extraction_service(
    *,
    data_dir: Path | str | None,
    runtime_security_config: RuntimeSecurityConfig,
    technical_parameter_llm_provider: LLMProvider | None,
    private_technical_parameter_llm_provider: LLMProvider | None = None,
    model_name: str,
) -> TechnicalParameterExtractionService | None:
    if technical_parameter_llm_provider is None:
        return None
    resolve_data_root(data_dir).mkdir(parents=True, exist_ok=True)
    repository = DocumentRepository(resolve_database_path(data_dir))
    return TechnicalParameterExtractionService(
        document_repository=repository,
        provider_registry=ProviderRegistry(
            public_llm=technical_parameter_llm_provider,
            private_llm=private_technical_parameter_llm_provider,
        ),
        runtime_security_config=runtime_security_config,
        model_name=model_name,
    )


def build_scoring_extraction_service(
    *,
    data_dir: Path | str | None,
    runtime_security_config: RuntimeSecurityConfig,
    scoring_llm_provider: LLMProvider | None,
    private_scoring_llm_provider: LLMProvider | None = None,
    model_name: str | None = None,
) -> ScoringExtractionService | None:
    if scoring_llm_provider is None:
        return None
    resolve_data_root(data_dir).mkdir(parents=True, exist_ok=True)
    repository = DocumentRepository(resolve_database_path(data_dir))
    return ScoringExtractionService(
        document_repository=repository,
        provider_registry=ProviderRegistry(
            public_llm=scoring_llm_provider,
            private_llm=private_scoring_llm_provider,
        ),
        runtime_security_config=runtime_security_config,
        model_name=model_name or scoring_llm_provider.provider_name,
    )


def _local_dev_app() -> FastAPI:
    """Assemble the app used by ``uvicorn api.main:app`` for local development.

    Requirement extraction is enabled only when ``BID_AGENT_REQUIREMENT_PROVIDER_KIND``
    selects the deterministic offline provider. An unsupported value raises here, before
    the app exists, so a misconfigured process fails at startup instead of serving
    requests with a configuration that was silently rejected.
    """
    requirement_llm_provider = build_requirement_llm_provider_from_environment()
    scoring_llm_provider = build_scoring_llm_provider_from_environment()
    technical_parameter_llm_provider = build_technical_parameter_llm_provider_from_environment()
    providers: tuple[ProviderEndpointConfig, ...] = ()
    provider_configs: list[ProviderEndpointConfig] = []
    for llm_provider in (
        requirement_llm_provider,
        scoring_llm_provider,
        technical_parameter_llm_provider,
    ):
        if llm_provider is not None:
            provider_configs.append(
                ProviderEndpointConfig(
                    kind=ProviderKind.LLM,
                    name=llm_provider.provider_name,
                    endpoint=llm_provider.endpoint,
                    deployment_scope=DeploymentScope.PRIVATE,
                    data_retention=DataRetention.NONE,
                    telemetry_enabled=False,
                )
            )
    if provider_configs:
        providers = tuple(provider_configs)
    runtime_security_config = RuntimeSecurityConfig(
        mode=LOCAL_DEV_DEPLOYMENT_MODE,
        providers=providers,
        private_allowlist=NetworkAllowlist(),
    )
    return create_app(
        ocr_provider=FakeOCRProvider(responses=[]),
        requirement_service=build_requirement_extraction_service(
            data_dir=None,
            runtime_security_config=runtime_security_config,
            requirement_llm_provider=requirement_llm_provider,
            model_name=(
                REQUIREMENT_MODEL_NAME_DEFAULT
                if requirement_llm_provider is None
                else requirement_llm_provider.provider_name
            ),
        ),
        scoring_service=build_scoring_extraction_service(
            data_dir=None,
            runtime_security_config=runtime_security_config,
            scoring_llm_provider=scoring_llm_provider,
            private_scoring_llm_provider=scoring_llm_provider,
        ),
        technical_parameter_service=build_technical_parameter_extraction_service(
            data_dir=None,
            runtime_security_config=runtime_security_config,
            technical_parameter_llm_provider=technical_parameter_llm_provider,
            private_technical_parameter_llm_provider=technical_parameter_llm_provider,
            model_name=(
                TECHNICAL_PARAMETER_MODEL_NAME_DEFAULT
                if technical_parameter_llm_provider is None
                else technical_parameter_llm_provider.provider_name
            ),
        ),
    )


app = _local_dev_app()
