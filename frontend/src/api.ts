import type {
  ApiErrorPayload,
  AuditEventListResponse,
  DocumentParseResponse,
  DocumentListResponse,
  DocumentRecord,
  DocumentUploadResponse,
  ExportMode,
  ExportReconciliationResponse,
  ExportRun,
  ExportRunListResponse,
  ExportType,
  HealthResponse,
  OcrPageInput,
  OcrTaskActionResponse,
  OcrTaskCreateResponse,
  OcrTaskView,
  ParsedDocument,
  ProjectListResponse,
  ProjectPermissionsResponse,
  ProjectRecord,
  ProjectSearchResponse,
  ReadyResponse,
  RetrievalResult,
  ScoringResultView,
  ScoringRunCreateResponse,
  RequirementItem,
  RequirementReviewStatus,
  EvidenceSelection,
  ResponseMatrixItem,
  ResponseMatrixListResponse,
  ResponseMatrixReviewHistoryResponse,
  ResponseMatrixReviewRecord,
  ResponseMatrixValidationResponse,
} from './types';

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId: string | null;
  readonly details: Record<string, unknown> | null;

  constructor(message: string, options: ApiErrorPayload & { status: number }) {
    super(message);
    this.name = 'ApiError';
    this.status = options.status;
    this.code = options.code;
    this.requestId = options.request_id;
    this.details = options.details ?? null;
  }
}

export interface ApiResponse<T> {
  data: T;
  requestId: string | null;
}

const DEFAULT_API_BASE = (import.meta.env.VITE_API_BASE_URL as string | undefined)?.trim() ?? '';

function normalizeBase(baseUrl: string): string {
  const normalized = baseUrl.trim();
  if (!normalized || normalized === '/') {
    return '';
  }
  return normalized.replace(/\/+$/, '');
}

export function resolveApiBase(baseUrl: string = DEFAULT_API_BASE): string {
  return normalizeBase(baseUrl);
}

export function buildUrl(path: string, baseUrl: string = DEFAULT_API_BASE): string {
  const normalizedBase = resolveApiBase(baseUrl);
  if (normalizedBase) {
    return `${normalizedBase}${path}`;
  }
  return path;
}

export function buildQueryString(params: Record<string, string | number | boolean | null | undefined>): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === '') {
      continue;
    }
    query.set(key, String(value));
  }
  const serialized = query.toString();
  return serialized ? `?${serialized}` : '';
}

export async function readJsonResponse<T>(response: Response): Promise<ApiResponse<T>> {
  const requestId = response.headers.get('x-request-id');
  const contentType = response.headers.get('content-type') ?? '';
  const rawBody = await response.text();
  const parsed = rawBody
    ? contentType.includes('json')
      ? (JSON.parse(rawBody) as T | ApiErrorPayload)
      : (rawBody as T)
    : (null as T);

  if (!response.ok) {
    const payload = isApiErrorPayload(parsed)
      ? parsed
      : ({
          code: `HTTP_${response.status}`,
          message: typeof parsed === 'string' && parsed ? parsed : response.statusText || 'Request failed',
          request_id: requestId ?? '',
          details: null,
        } satisfies ApiErrorPayload);
    throw new ApiError(payload.message, {
      ...payload,
      status: response.status,
    });
  }

  return {
    data: parsed as T,
    requestId,
  };
}

function isApiErrorPayload(value: unknown): value is ApiErrorPayload {
  if (typeof value !== 'object' || value === null) {
    return false;
  }
  const record = value as Record<string, unknown>;
  return (
    typeof record.code === 'string' &&
    typeof record.message === 'string' &&
    typeof record.request_id === 'string'
  );
}

async function requestJson<T>(
  path: string,
  init: RequestInit = {},
  baseUrl: string = DEFAULT_API_BASE,
): Promise<ApiResponse<T>> {
  const headers = new Headers(init.headers ?? undefined);
  headers.set('Accept', 'application/json');
  const response = await fetch(buildUrl(path, baseUrl), {
    ...init,
    headers,
  });
  return readJsonResponse<T>(response);
}

export interface ApiDownload {
  blob: Blob;
  filename: string;
  contentType: string;
  requestId: string | null;
}

export function filenameFromContentDisposition(header: string | null, fallback: string): string {
  if (!header) {
    return fallback;
  }
  const match = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(header);
  if (!match) {
    return fallback;
  }
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return match[1];
  }
}

// The backend reads the export approval secret from this header. It is only ever sent on
// the export request and never persisted by the client.
export const EXPORT_APPROVAL_HEADER = 'x-export-approval';

async function requestDownload(
  path: string,
  fallbackFilename: string,
  baseUrl: string = DEFAULT_API_BASE,
  extraHeaders: Record<string, string> = {},
): Promise<ApiDownload> {
  const headers = new Headers({ Accept: 'application/json' });
  for (const [name, value] of Object.entries(extraHeaders)) {
    headers.set(name, value);
  }
  const response = await fetch(buildUrl(path, baseUrl), { headers });
  if (!response.ok) {
    // A failed download still returns the structured error body, so reuse the JSON path
    // to raise the same ApiError shape the rest of the client throws.
    await readJsonResponse<unknown>(response);
    throw new ApiError('download failed', {
      code: `HTTP_${response.status}`,
      message: 'download failed',
      request_id: response.headers.get('x-request-id') ?? '',
      details: null,
      status: response.status,
    });
  }
  return {
    blob: await response.blob(),
    filename: filenameFromContentDisposition(
      response.headers.get('content-disposition'),
      fallbackFilename,
    ),
    contentType: response.headers.get('content-type') ?? '',
    requestId: response.headers.get('x-request-id'),
  };
}

export function createApiClient(baseUrl: string = DEFAULT_API_BASE) {
  return {
    pingHealth: async (): Promise<ApiResponse<HealthResponse>> =>
      requestJson<HealthResponse>('/health', {}, baseUrl),
    pingReady: async (): Promise<ApiResponse<ReadyResponse>> =>
      requestJson<ReadyResponse>('/ready', {}, baseUrl),
    listProjects: async (): Promise<ApiResponse<ProjectListResponse>> =>
      requestJson<ProjectListResponse>('/v1/projects', {}, baseUrl),
    createProject: async (
      payload: { name: string; data_level: string; deployment_mode: string },
    ): Promise<ApiResponse<ProjectRecord>> =>
      requestJson<ProjectRecord>(
        '/v1/projects',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
        baseUrl,
      ),
    getProject: async (projectId: string): Promise<ApiResponse<ProjectRecord>> =>
      requestJson<ProjectRecord>(`/v1/projects/${encodeURIComponent(projectId)}`, {}, baseUrl),
    getProjectPermissions: async (
      projectId: string,
    ): Promise<ApiResponse<ProjectPermissionsResponse>> =>
      requestJson<ProjectPermissionsResponse>(
        `/v1/projects/${encodeURIComponent(projectId)}/permissions`,
        {},
        baseUrl,
      ),
    deleteProject: async (
      projectId: string,
    ): Promise<ApiResponse<{ deleted: boolean; project_id: string; purged: Record<string, number> }>> =>
      requestJson<{ deleted: boolean; project_id: string; purged: Record<string, number> }>(
        `/v1/projects/${encodeURIComponent(projectId)}`,
        { method: 'DELETE' },
        baseUrl,
      ),
    exportProject: async (projectId: string, approvalToken?: string): Promise<ApiDownload> =>
      requestDownload(
        `/v1/projects/${encodeURIComponent(projectId)}/export`,
        `bid-agent-project-${projectId}.json`,
        baseUrl,
        approvalToken?.trim() ? { [EXPORT_APPROVAL_HEADER]: approvalToken.trim() } : {},
      ),
    createExportRun: async (
      projectId: string,
      payload: { export_type: ExportType; export_mode: ExportMode },
      idempotencyKey?: string,
      approvalToken?: string,
    ): Promise<ApiResponse<{ export_run: ExportRun }>> => {
      const headers = new Headers({ 'Content-Type': 'application/json' });
      if (idempotencyKey) headers.set('Idempotency-Key', idempotencyKey);
      if (approvalToken?.trim()) headers.set(EXPORT_APPROVAL_HEADER, approvalToken.trim());
      return requestJson<{ export_run: ExportRun }>(
        `/v1/projects/${encodeURIComponent(projectId)}/export-runs`,
        {
          method: 'POST',
          headers,
          body: JSON.stringify(payload),
        },
        baseUrl,
      );
    },
    listExportRuns: async (
      projectId: string,
    ): Promise<ApiResponse<ExportRunListResponse>> =>
      requestJson<ExportRunListResponse>(
        `/v1/projects/${encodeURIComponent(projectId)}/export-runs`,
        {},
        baseUrl,
      ),
    getExportRun: async (
      exportRunId: string,
      projectId: string,
    ): Promise<ApiResponse<{ export_run: ExportRun }>> =>
      requestJson<{ export_run: ExportRun }>(
        `/v1/export-runs/${encodeURIComponent(exportRunId)}${buildQueryString({ project_id: projectId })}`,
        {},
        baseUrl,
      ),
    downloadExportArtifact: async (
      artifactId: string,
      projectId: string,
      fallbackFilename: string,
    ): Promise<ApiDownload> =>
      requestDownload(
        `/v1/export-artifacts/${encodeURIComponent(artifactId)}/download${buildQueryString({ project_id: projectId })}`,
        fallbackFilename,
        baseUrl,
      ),
    reconcileExportArtifacts: async (
      projectId: string,
    ): Promise<ApiResponse<ExportReconciliationResponse>> =>
      requestJson<ExportReconciliationResponse>(
        `/v1/projects/${encodeURIComponent(projectId)}/export-artifacts:reconcile`,
        { method: 'POST' },
        baseUrl,
      ),
    listProjectAuditEvents: async (
      projectId: string,
    ): Promise<ApiResponse<AuditEventListResponse>> =>
      requestJson<AuditEventListResponse>(
        `/v1/projects/${encodeURIComponent(projectId)}/audit-events`,
        {},
        baseUrl,
      ),
    listProjectDocuments: async (projectId: string): Promise<ApiResponse<DocumentListResponse>> =>
      requestJson<DocumentListResponse>(`/v1/projects/${encodeURIComponent(projectId)}/documents`, {}, baseUrl),
    uploadDocument: async (
      projectId: string,
      file: File,
      idempotencyKey?: string,
    ): Promise<ApiResponse<DocumentUploadResponse>> => {
      const headers = new Headers();
      if (idempotencyKey) {
        headers.set('Idempotency-Key', idempotencyKey);
      }
      const formData = new FormData();
      formData.set('file', file, file.name);
      return requestJson<DocumentUploadResponse>(
        `/v1/projects/${encodeURIComponent(projectId)}/documents`,
        {
          method: 'POST',
          headers,
          body: formData,
        },
        baseUrl,
      );
    },
    parseDocument: async (
      documentId: string,
      projectId?: string,
      idempotencyKey?: string,
    ): Promise<ApiResponse<DocumentParseResponse>> => {
      const headers = new Headers();
      if (idempotencyKey) {
        headers.set('Idempotency-Key', idempotencyKey);
      }
      const suffix = projectId ? buildQueryString({ project_id: projectId }) : '';
      return requestJson<DocumentParseResponse>(
        `/v1/documents/${encodeURIComponent(documentId)}/parse${suffix}`,
        {
          method: 'POST',
          headers,
        },
        baseUrl,
      );
    },
    createOcrTask: async (
      documentId: string,
      projectId?: string,
      idempotencyKey?: string,
    ): Promise<ApiResponse<OcrTaskCreateResponse>> => {
      const headers = new Headers();
      if (idempotencyKey) {
        headers.set('Idempotency-Key', idempotencyKey);
      }
      const suffix = projectId ? buildQueryString({ project_id: projectId }) : '';
      return requestJson<OcrTaskCreateResponse>(
        `/v1/documents/${encodeURIComponent(documentId)}/ocr-tasks${suffix}`,
        {
          method: 'POST',
          headers,
        },
        baseUrl,
      );
    },
    getOcrTask: async (
      taskId: string,
      projectId?: string,
    ): Promise<ApiResponse<{ document: DocumentRecord | null; ocr_task: OcrTaskView; parsed_document: ParsedDocument | null }>> =>
      requestJson<{ document: DocumentRecord | null; ocr_task: OcrTaskView; parsed_document: ParsedDocument | null }>(
        `/v1/ocr-tasks/${encodeURIComponent(taskId)}${projectId ? buildQueryString({ project_id: projectId }) : ''}`,
        {},
        baseUrl,
      ),
    startOcrTask: async (
      taskId: string,
      projectId?: string,
    ): Promise<ApiResponse<OcrTaskActionResponse>> =>
      requestJson<OcrTaskActionResponse>(
        `/v1/ocr-tasks/${encodeURIComponent(taskId)}:start${projectId ? buildQueryString({ project_id: projectId }) : ''}`,
        { method: 'POST' },
        baseUrl,
      ),
    completeOcrTask: async (
      taskId: string,
      pages: OcrPageInput[],
      projectId?: string,
    ): Promise<ApiResponse<OcrTaskActionResponse>> =>
      requestJson<OcrTaskActionResponse>(
        `/v1/ocr-tasks/${encodeURIComponent(taskId)}:complete${projectId ? buildQueryString({ project_id: projectId }) : ''}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ pages }),
        },
        baseUrl,
      ),
    failOcrTask: async (
      taskId: string,
      payload: { error_code: string; error_message: string; retryable: boolean },
      projectId?: string,
    ): Promise<ApiResponse<OcrTaskActionResponse>> =>
      requestJson<OcrTaskActionResponse>(
        `/v1/ocr-tasks/${encodeURIComponent(taskId)}:fail${projectId ? buildQueryString({ project_id: projectId }) : ''}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
        baseUrl,
      ),
    retryOcrTask: async (
      taskId: string,
      projectId?: string,
    ): Promise<ApiResponse<OcrTaskActionResponse>> =>
      requestJson<OcrTaskActionResponse>(
        `/v1/ocr-tasks/${encodeURIComponent(taskId)}:retry${projectId ? buildQueryString({ project_id: projectId }) : ''}`,
        { method: 'POST' },
        baseUrl,
      ),
    getDocumentBlocks: async (
      documentId: string,
      projectId?: string,
    ): Promise<ApiResponse<{ document: DocumentRecord; blocks: ParsedDocument['blocks'] }>> =>
      requestJson<{ document: DocumentRecord; blocks: ParsedDocument['blocks'] }>(
        `/v1/documents/${encodeURIComponent(documentId)}/blocks${projectId ? buildQueryString({ project_id: projectId }) : ''}`,
        {},
        baseUrl,
      ),
    getDocumentTables: async (
      documentId: string,
      projectId?: string,
    ): Promise<ApiResponse<{ document: DocumentRecord; tables: ParsedDocument['tables'] }>> =>
      requestJson<{ document: DocumentRecord; tables: ParsedDocument['tables'] }>(
        `/v1/documents/${encodeURIComponent(documentId)}/tables${projectId ? buildQueryString({ project_id: projectId }) : ''}`,
        {},
        baseUrl,
      ),
    deleteDocument: async (documentId: string, projectId?: string): Promise<ApiResponse<{ deleted: boolean; document_id: string; project_id: string }>> =>
      requestJson<{ deleted: boolean; document_id: string; project_id: string }>(
        `/v1/documents/${encodeURIComponent(documentId)}${projectId ? buildQueryString({ project_id: projectId }) : ''}`,
        { method: 'DELETE' },
        baseUrl,
      ),
    searchProject: async (
      projectId: string,
      payload: { query: string; top_k: number },
    ): Promise<ApiResponse<ProjectSearchResponse>> =>
      requestJson<ProjectSearchResponse>(
        `/v1/projects/${encodeURIComponent(projectId)}/search`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
        baseUrl,
      ),
    createScoringRun: async (
      projectId: string,
      payload: {
        requirement_run_id: string;
        model_name: string;
        prompt_version: string;
        timeout_seconds?: number;
        max_retries?: number;
      },
      idempotencyKey?: string,
    ): Promise<ApiResponse<ScoringRunCreateResponse>> => {
      const headers = new Headers({ 'Content-Type': 'application/json' });
      if (idempotencyKey) {
        headers.set('Idempotency-Key', idempotencyKey);
      }
      return requestJson<ScoringRunCreateResponse>(
        `/v1/projects/${encodeURIComponent(projectId)}/scoring-runs`,
        {
          method: 'POST',
          headers,
          body: JSON.stringify(payload),
        },
        baseUrl,
      );
    },
    getScoringRun: async (
      runId: string,
      projectId?: string,
    ): Promise<ApiResponse<ScoringResultView>> =>
      requestJson<ScoringResultView>(
        `/v1/scoring-runs/${encodeURIComponent(runId)}${projectId ? buildQueryString({ project_id: projectId }) : ''}`,
        {},
        baseUrl,
      ),
    listRequirements: async (
      projectId: string,
      reviewStatus?: RequirementReviewStatus,
    ): Promise<ApiResponse<{ project_id: string; requirements: RequirementItem[]; total: number }>> =>
      requestJson(
        `/v1/projects/${encodeURIComponent(projectId)}/requirements${reviewStatus ? buildQueryString({ review_status: reviewStatus }) : ''}`,
        {},
        baseUrl,
      ),
    createRequirementRun: async (
      projectId: string,
      payload: { document_id: string; timeout_seconds?: number; max_retries?: number },
      idempotencyKey?: string,
    ): Promise<ApiResponse<Record<string, unknown>>> => {
      const headers = new Headers({ 'Content-Type': 'application/json' });
      if (idempotencyKey) headers.set('Idempotency-Key', idempotencyKey);
      return requestJson(`/v1/projects/${encodeURIComponent(projectId)}/requirement-runs`, {
        method: 'POST', headers, body: JSON.stringify(payload),
      }, baseUrl);
    },
    createResponseMatrix: async (
      projectId: string,
    ): Promise<ApiResponse<ResponseMatrixListResponse>> =>
      requestJson(`/v1/projects/${encodeURIComponent(projectId)}/response-matrix`, { method: 'POST' }, baseUrl),
    listResponseMatrix: async (
      projectId: string,
      reviewStatus?: RequirementReviewStatus,
    ): Promise<ApiResponse<ResponseMatrixListResponse>> =>
      requestJson(
        `/v1/projects/${encodeURIComponent(projectId)}/response-matrix${reviewStatus ? buildQueryString({ review_status: reviewStatus }) : ''}`,
        {},
        baseUrl,
      ),
    updateResponseMatrix: async (
      matrixItemId: string,
      projectId: string,
      payload: {
        expected_version: number;
        response_text?: string;
        evidence?: EvidenceSelection[];
      },
    ): Promise<ApiResponse<{ item: ResponseMatrixItem }>> =>
      requestJson(`/v1/response-matrix/${encodeURIComponent(matrixItemId)}${buildQueryString({ project_id: projectId })}`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
      }, baseUrl),
    validateResponseMatrix: async (
      projectId: string,
    ): Promise<ApiResponse<ResponseMatrixListResponse>> =>
      requestJson(`/v1/projects/${encodeURIComponent(projectId)}/response-matrix:validate`, { method: 'POST' }, baseUrl),
    getResponseMatrixValidation: async (
      matrixItemId: string,
      projectId: string,
    ): Promise<ApiResponse<ResponseMatrixValidationResponse>> =>
      requestJson(
        `/v1/response-matrix/${encodeURIComponent(matrixItemId)}/validation${buildQueryString({ project_id: projectId })}`,
        {},
        baseUrl,
      ),
    reviewResponseMatrix: async (
      matrixItemId: string,
      projectId: string,
      payload: {
        review_status: RequirementReviewStatus;
        expected_version: number;
        review_comment?: string;
      },
    ): Promise<ApiResponse<{ item: ResponseMatrixItem; review: ResponseMatrixReviewRecord }>> =>
      requestJson(`/v1/response-matrix/${encodeURIComponent(matrixItemId)}:review${buildQueryString({ project_id: projectId })}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
      }, baseUrl),
    getResponseMatrixReviewHistory: async (
      matrixItemId: string,
      projectId: string,
    ): Promise<ApiResponse<ResponseMatrixReviewHistoryResponse>> =>
      requestJson(
        `/v1/response-matrix/${encodeURIComponent(matrixItemId)}/review-history${buildQueryString({ project_id: projectId })}`,
        {},
        baseUrl,
      ),
  };
}
