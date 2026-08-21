"""FastAPI application for the minimal HTTP backend."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, cast
from uuid import uuid4

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import Response

from agents import (
    RequirementAgentInput,
    RequirementAgentResult,
    RequirementItem,
    RequirementType,
    ScoreItem,
    ScoringAgentInput,
    ScoringAgentResult,
    ScoringRunMetadata,
    ScoringRunStatus,
    SourceRef,
    ScoringAgent,
)
from application import (
    DataRetention,
    DeploymentScope,
    DocumentParsingService,
    DocumentRetrievalService,
    DocumentServiceConfig,
    DocumentServiceError,
    NetworkAllowlist,
    ProjectService,
    ProviderEndpointConfig,
    RequirementExtractionService,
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
)
from domain.document import DocumentRecord, ParseTaskRecord
from infrastructure import DocumentRepository, ProjectRepository
from providers import ProviderRegistry
from providers.document_parser import LocalDocumentParserProvider
from providers.fake import FakeLLMProvider

from api.document_api import DocumentApi


class ProjectCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    data_level: DataLevel
    deployment_mode: DeploymentMode | None = None


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    top_k: int = Field(default=10, ge=1, le=50)
    document_id: str | None = None
    page_number: int | None = Field(default=None, ge=1)
    block_type: str | None = None


class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    request_id: str
    details: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class AppBundle:
    project_repository: ProjectRepository
    document_repository: DocumentRepository
    project_service: ProjectService
    public_api: DocumentApi
    private_api: DocumentApi
    retrieval_service: DocumentRetrievalService
    policy_engine: PolicyEngine


class _DeterministicRequirementAgent:
    def extract(self, agent_input: RequirementAgentInput) -> RequirementAgentResult:
        first_block = agent_input.blocks[0]
        source_ref = SourceRef(
            document_id=agent_input.document_id,
            page_number=first_block.page_number,
            block_id=first_block.block_id,
            quote=first_block.text[:120],
        )
        item = RequirementItem(
            requirement_id=f"req-{first_block.block_id}",
            requirement_text=first_block.text,
            requirement_type=RequirementType.other,
            source_refs=(source_ref,),
            confidence=0.99,
            needs_review=False,
            validation_errors=(),
        )
        return RequirementAgentResult(
            requirements=(item,),
            validation_issues=(),
            prompt_version=agent_input.prompt_version,
            model_name=agent_input.model_name,
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            latency_ms=0,
        )


class _DeterministicScoringAgent:
    def extract(self, agent_input: ScoringAgentInput) -> ScoringAgentResult:
        first_block = agent_input.blocks[0]
        source_ref = SourceRef(
            document_id=agent_input.document_id,
            page_number=first_block.page_number,
            block_id=first_block.block_id,
            quote=first_block.text[:120],
        )
        item = ScoreItem(
            item_name=f"{first_block.block_type}-score",
            category="default",
            max_score=100,
            scoring_rule="deterministic local scoring",
            required_evidence=[first_block.text[:120] or first_block.block_type],
            source_refs=[source_ref],
            confidence=0.99,
            needs_review=False,
            validation_errors=[],
        )
        metadata = ScoringRunMetadata(
            model_name=agent_input.model_name,
            prompt_version=agent_input.prompt_version,
            status=ScoringRunStatus.OK,
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            latency_ms=0,
            retry_count=0,
            error_code=None,
        )
        return ScoringAgentResult(items=[item], metadata=metadata, validation_errors=[])


def create_app(*, data_dir: Path | None = None) -> FastAPI:
    root = (
        Path(data_dir or os.environ.get("BID_AGENT_DATA_DIR") or ".bid-agent-data")
        .expanduser()
        .resolve()
    )
    root.mkdir(parents=True, exist_ok=True)
    storage_root = root / "storage"
    temp_root = root / "tmp"
    storage_root.mkdir(parents=True, exist_ok=True)
    temp_root.mkdir(parents=True, exist_ok=True)

    database_path = root / "app.sqlite3"
    document_repository = DocumentRepository(database_path)
    project_repository = ProjectRepository(database_path)
    policy_engine = PolicyEngine()
    parser = LocalDocumentParserProvider()
    llm_provider = FakeLLMProvider(responses=[], repeat_last=True)
    provider_registry = ProviderRegistry(public_llm=llm_provider, private_llm=llm_provider)
    public_runtime_config = _runtime_security_config(mode=DeploymentMode.PUBLIC_DEMO)
    private_runtime_config = _runtime_security_config(mode=DeploymentMode.PRIVATE)

    public_document_service = DocumentParsingService(
        repository=document_repository,
        parser_provider=parser,
        runtime_security_config=public_runtime_config,
        config=DocumentServiceConfig(storage_root=storage_root, temp_root=temp_root),
    )
    private_document_service = DocumentParsingService(
        repository=document_repository,
        parser_provider=parser,
        runtime_security_config=private_runtime_config,
        config=DocumentServiceConfig(storage_root=storage_root, temp_root=temp_root),
    )
    retrieval_service = DocumentRetrievalService(repository=document_repository)
    public_requirement_service = RequirementExtractionService(
        document_repository=document_repository,
        provider_registry=provider_registry,
        runtime_security_config=public_runtime_config,
        requirement_agent=_DeterministicRequirementAgent(),
    )
    private_requirement_service = RequirementExtractionService(
        document_repository=document_repository,
        provider_registry=provider_registry,
        runtime_security_config=private_runtime_config,
        requirement_agent=_DeterministicRequirementAgent(),
    )
    scoring_agent = cast(ScoringAgent, _DeterministicScoringAgent())
    public_scoring_service = ScoringExtractionService(
        document_repository=document_repository,
        provider_registry=provider_registry,
        runtime_security_config=public_runtime_config,
        scoring_agent=scoring_agent,
    )
    private_scoring_service = ScoringExtractionService(
        document_repository=document_repository,
        provider_registry=provider_registry,
        runtime_security_config=private_runtime_config,
        scoring_agent=scoring_agent,
    )
    public_api = DocumentApi(
        service=public_document_service,
        requirement_service=public_requirement_service,
        scoring_service=public_scoring_service,
        retrieval_service=retrieval_service,
    )
    private_api = DocumentApi(
        service=private_document_service,
        requirement_service=private_requirement_service,
        scoring_service=private_scoring_service,
        retrieval_service=retrieval_service,
    )
    project_service = ProjectService(repository=project_repository, policy_engine=policy_engine)

    app = FastAPI(title="bid-policy-engine", version="0.1.0")
    app.state.bundle = AppBundle(
        project_repository=project_repository,
        document_repository=document_repository,
        project_service=project_service,
        public_api=public_api,
        private_api=private_api,
        retrieval_service=retrieval_service,
        policy_engine=policy_engine,
    )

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
            details={"errors": exc.errors()},
        )
        return JSONResponse(status_code=422, content=payload.model_dump(mode="json"))

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        details = exc.detail if isinstance(exc.detail, dict) else None
        message = (
            exc.detail.get("message", "request failed")
            if isinstance(exc.detail, dict)
            else str(exc.detail)
        )
        code = (
            exc.detail.get("code", "HTTP_ERROR")
            if isinstance(exc.detail, dict)
            else "HTTP_ERROR"
        )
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

    @app.post("/v1/projects")
    def create_project(
        request: ProjectCreateRequest,
    ) -> dict[str, object]:
        try:
            project = project_service.create_project(
                name=request.name,
                data_level=request.data_level,
                deployment_mode=request.deployment_mode,
            )
        except ValueError as exc:
            raise ApiError(400, "PROJECT_CREATE_DENIED", str(exc)) from exc
        return _project_payload(project)

    @app.get("/v1/projects/{project_id}")
    def get_project(request: Request, project_id: str) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        return _project_payload(project)

    @app.post("/v1/projects/{project_id}/documents")
    async def upload_document(
        project_id: str,
        request: Request,
        file: Annotated[UploadFile, File(...)],
        idempotency_key: Annotated[str | None, Form()] = None,
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        api = _api_for_project(bundle=bundle, project=project)
        content = await file.read()
        context = _execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request_id_from_request(request),
        )
        try:
            document = api.upload_document(
                project_id=project_id,
                filename=file.filename or "upload.bin",
                mime_type=file.content_type or "application/octet-stream",
                content=content,
                idempotency_key=idempotency_key,
                execution_context=context,
            )
        except DocumentServiceError as exc:
            raise _document_service_error(exc) from exc
        return _document_payload(document)

    @app.post("/v1/documents/{document_id}/parse")
    def parse_document(document_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_for_document(bundle=bundle, document_id=document_id)
        api = _api_for_project(bundle=bundle, project=project)
        context = _execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request_id_from_request(request),
        )
        try:
            task = api.create_parse_task(
                project_id=project.project_id,
                document_id=document_id,
                idempotency_key=f"parse:{document_id}",
                execution_context=context,
            )
            task = api.run_parse_task(
                project_id=project.project_id,
                task_id=task.task_id,
                execution_context=context,
            )
        except DocumentServiceError as exc:
            raise _document_service_error(exc) from exc
        return _parse_task_payload(task)

    @app.get("/v1/documents/{document_id}/blocks")
    def get_document_blocks(document_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_for_document(bundle=bundle, document_id=document_id)
        api = _api_for_project(bundle=bundle, project=project)
        try:
            parsed = api.get_parsed_document(project_id=project.project_id, document_id=document_id)
        except DocumentServiceError as exc:
            raise _document_service_error(exc) from exc
        except KeyError as exc:
            raise ApiError(404, "DOCUMENT_NOT_FOUND", "document was not found") from exc
        return {
            "document_id": document_id,
            "blocks": [block.model_dump(mode="json") for block in parsed.blocks],
        }

    @app.get("/v1/documents/{document_id}/tables")
    def get_document_tables(document_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_for_document(bundle=bundle, document_id=document_id)
        api = _api_for_project(bundle=bundle, project=project)
        try:
            parsed = api.get_parsed_document(project_id=project.project_id, document_id=document_id)
        except DocumentServiceError as exc:
            raise _document_service_error(exc) from exc
        except KeyError as exc:
            raise ApiError(404, "DOCUMENT_NOT_FOUND", "document was not found") from exc
        return {
            "document_id": document_id,
            "tables": [table.model_dump(mode="json") for table in parsed.tables],
        }

    @app.delete("/v1/documents/{document_id}")
    def delete_document(document_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_for_document(bundle=bundle, document_id=document_id)
        api = _api_for_project(bundle=bundle, project=project)
        try:
            deleted = api.delete_document(project_id=project.project_id, document_id=document_id)
        except DocumentServiceError as exc:
            raise _document_service_error(exc) from exc
        if not deleted:
            raise ApiError(404, "DOCUMENT_NOT_FOUND", "document was not found")
        return {"deleted": True}

    @app.post("/v1/projects/{project_id}/search")
    def search(project_id: str, payload: SearchRequest, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        api = _api_for_project(bundle=bundle, project=project)
        query = RetrievalQuery(
            project_id=project.project_id,
            query_text=payload.query,
            top_k=payload.top_k,
            document_id=payload.document_id,
            page_number=payload.page_number,
            block_type=payload.block_type,
        )
        try:
            result = api.search_blocks(query=query)
        except ValueError as exc:
            raise ApiError(400, "SEARCH_INVALID", str(exc)) from exc
        return result.model_dump(mode="json")

    @app.post("/v1/projects/{project_id}/documents/{document_id}/requirements:extract")
    def extract_requirements(
        project_id: str,
        document_id: str,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        api = _api_for_project(bundle=bundle, project=project)
        context = _execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request_id_from_request(request),
        )
        try:
            result = api.extract_requirements(
                project_id=project.project_id,
                document_id=document_id,
                execution_context=context,
                model_name="local-deterministic-requirement",
                prompt_version="v1",
                idempotency_key=idempotency_key or f"requirements:{document_id}",
            )
            run = api.get_latest_requirement_run(
                project_id=project.project_id,
                document_id=document_id,
            )
        except DocumentServiceError as exc:
            raise _document_service_error(exc) from exc
        except ValueError as exc:
            raise ApiError(400, "REQUIREMENT_EXTRACTION_FAILED", str(exc)) from exc
        return {"run": run.model_dump(mode="json"), "result": result}

    @app.get("/v1/projects/{project_id}/requirement-runs/{run_id}")
    def get_requirement_run(project_id: str, run_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        api = _api_for_project(bundle=bundle, project=project)
        try:
            run = api.get_requirement_run(project_id=project.project_id, run_id=run_id)
        except ValueError as exc:
            raise ApiError(404, "REQUIREMENT_RUN_NOT_FOUND", str(exc)) from exc
        return run.model_dump(mode="json")

    @app.post("/v1/projects/{project_id}/requirement-runs/{requirement_run_id}/scoring:extract")
    def extract_scoring(
        project_id: str,
        requirement_run_id: str,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        api = _api_for_project(bundle=bundle, project=project)
        context = _execution_context(
            policy_engine=bundle.policy_engine,
            project=project,
            request_id=request_id_from_request(request),
        )
        try:
            result = api.extract_scoring(
                project_id=project.project_id,
                requirement_run_id=requirement_run_id,
                execution_context=context,
                model_name="local-deterministic-scoring",
                prompt_version="v1",
                idempotency_key=idempotency_key or f"scoring:{requirement_run_id}",
            )
            run = api.get_latest_scoring_run_for_requirement(
                project_id=project.project_id,
                requirement_run_id=requirement_run_id,
            )
            scoring_result = api.get_scoring_result(
                project_id=project.project_id,
                run_id=run.run_id,
            )
        except DocumentServiceError as exc:
            raise _document_service_error(exc) from exc
        except (ScoringExtractionError, ValueError) as exc:
            raise ApiError(400, "SCORING_EXTRACTION_FAILED", str(exc)) from exc
        return {
            "run": run.model_dump(mode="json"),
            "result": scoring_result.model_dump(mode="json"),
            "payload": result,
        }

    @app.get("/v1/projects/{project_id}/scoring-runs/{run_id}")
    def get_scoring_run(project_id: str, run_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        api = _api_for_project(bundle=bundle, project=project)
        try:
            run = api.get_scoring_run(project_id=project.project_id, run_id=run_id)
        except ValueError as exc:
            raise ApiError(404, "SCORING_RUN_NOT_FOUND", str(exc)) from exc
        return run.model_dump(mode="json")

    @app.get("/v1/projects/{project_id}/scoring-runs/{run_id}/result")
    def get_scoring_result(project_id: str, run_id: str, request: Request) -> dict[str, object]:
        bundle = request.app.state.bundle
        project = _get_project_or_404(bundle=bundle, project_id=project_id)
        api = _api_for_project(bundle=bundle, project=project)
        try:
            result = api.get_scoring_result(project_id=project.project_id, run_id=run_id)
        except ValueError as exc:
            raise ApiError(404, "SCORING_RUN_NOT_FOUND", str(exc)) from exc
        return result.model_dump(mode="json")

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


def _runtime_security_config(*, mode: DeploymentMode) -> RuntimeSecurityConfig:
    providers = (
        ProviderEndpointConfig(
            kind=ProviderKind.LLM,
            name="local-llm",
            endpoint="local://llm",
            deployment_scope=DeploymentScope.PRIVATE,
            data_retention=DataRetention.NONE,
            telemetry_enabled=False,
        ),
        ProviderEndpointConfig(
            kind=ProviderKind.DOCUMENT_PARSER,
            name="local-parser",
            endpoint="local://document-parser",
            deployment_scope=DeploymentScope.PRIVATE,
            data_retention=DataRetention.NONE,
            telemetry_enabled=False,
        ),
    )
    return RuntimeSecurityConfig(
        mode=mode,
        providers=providers,
        private_allowlist=NetworkAllowlist(),
        environment={},
    )


def _api_for_project(*, bundle: AppBundle, project: ProjectRecord) -> DocumentApi:
    if project.deployment_mode is DeploymentMode.PRIVATE:
        return bundle.private_api
    return bundle.public_api


def _get_project_or_404(*, bundle: AppBundle, project_id: str) -> ProjectRecord:
    project = bundle.project_repository.get_project(project_id=project_id)
    if project is None:
        raise ApiError(404, "PROJECT_NOT_FOUND", "project was not found")
    return project


def _get_project_for_document(*, bundle: AppBundle, document_id: str) -> ProjectRecord:
    project_id = bundle.document_repository.get_document_project_id(document_id=document_id)
    if project_id is None:
        raise ApiError(404, "DOCUMENT_NOT_FOUND", "document was not found")
    project = bundle.project_repository.get_project(project_id=project_id)
    if project is None:
        raise ApiError(404, "PROJECT_NOT_FOUND", "project was not found")
    return project


def _execution_context(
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
            raise ApiError(400, "POLICY_DENIED", "execution context was denied")
        raise ApiError(400, error.code.value, error.message)
    return decision.value


def _document_service_error(exc: DocumentServiceError) -> ApiError:
    code = {
        "POLICY_DENIED": "POLICY_DENIED",
        "SECURITY_CHECK_FAILED": "SECURITY_CHECK_FAILED",
        "UNSUPPORTED_FILE_TYPE": "UNSUPPORTED_FILE_TYPE",
        "EMPTY_FILE": "EMPTY_FILE",
        "FILE_TOO_LARGE": "FILE_TOO_LARGE",
        "PARSER_ERROR": "PARSER_ERROR",
        "PARSER_UNAVAILABLE": "PARSER_UNAVAILABLE",
        "NO_TEXT_EXTRACTED": "NO_TEXT_EXTRACTED",
        "OCR_REQUIRED": "OCR_REQUIRED",
        "VALIDATION_ERROR": "VALIDATION_ERROR",
    }.get(exc.error_type.value, "DOCUMENT_ERROR")
    return ApiError(400, code, str(exc))


def _project_payload(project: ProjectRecord) -> dict[str, object]:
    return jsonable_encoder(
        {
            "project_id": project.project_id,
            "name": project.name,
            "data_level": project.data_level,
            "deployment_mode": project.deployment_mode,
            "status": project.status,
            "created_at": project.created_at,
            "updated_at": project.updated_at,
        }
    )


def _document_payload(document: DocumentRecord) -> dict[str, object]:
    return cast(dict[str, object], document.model_dump(mode="json"))


def _parse_task_payload(task: ParseTaskRecord) -> dict[str, object]:
    return cast(dict[str, object], task.model_dump(mode="json"))


def request_id_from_request(request: Request) -> str:
    return str(request.state.request_id)


app = create_app()
