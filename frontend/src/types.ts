export type DeploymentMode = 'PUBLIC_DEMO' | 'PRIVATE';
export type DataLevel = 'PUBLIC' | 'INTERNAL';

export type DocumentStatus =
  | 'uploaded'
  | 'parsing'
  | 'ocr_required'
  | 'ocr_pending'
  | 'ocr_running'
  | 'parsed'
  | 'failed'
  | 'deleted';

export type ParseTaskStatus = 'pending' | 'running' | 'succeeded' | 'failed';
export type OcrTaskStatus = 'pending' | 'running' | 'succeeded' | 'failed';
export type ScoringRunStatus = 'pending' | 'running' | 'completed' | 'failed';
export type ScoringResultStatus = 'ok' | 'partial' | 'failed';
export type ScoringResultItemStatus = 'valid' | 'needs_review';
export type RequirementReviewStatus = 'DRAFT' | 'NEEDS_REVIEW' | 'APPROVED' | 'REJECTED';
export type MatrixResponseStatus = 'DRAFT' | 'PASS' | 'FAIL' | 'NEEDS_REVIEW';
export type RetrievalMethod = 'keyword' | 'vector' | 'hybrid';
export type ExportType = 'PROJECT_JSON' | 'RESPONSE_MATRIX_XLSX' | 'REVIEW_REPORT_DOCX';
export type ExportMode = 'FINAL' | 'DRAFT';
export type ExportRunStatus = 'PENDING' | 'GENERATING' | 'COMPLETED' | 'FAILED' | 'EXPIRED';

export interface HealthResponse {
  status: 'ok';
}

export interface ReadyResponse {
  status: 'ready';
  database: 'ok' | 'error';
  ocr_worker: {
    enabled: boolean;
    running: boolean;
    thread_alive: boolean;
    stop_requested: boolean;
    last_error_type: string | null;
  };
}

export interface ApiErrorPayload {
  code: string;
  message: string;
  request_id: string;
  details?: Record<string, unknown> | null;
}

export interface ProjectRecord {
  project_id: string;
  name: string;
  data_level: DataLevel;
  deployment_mode: DeploymentMode;
  status: string;
  created_at: string;
  updated_at: string;
}

export interface ProjectListResponse {
  projects: ProjectRecord[];
  total: number;
}

export interface ExportRun {
  export_run_id: string;
  project_id: string;
  export_type: ExportType;
  export_mode: ExportMode;
  status: ExportRunStatus;
  requested_by: string;
  snapshot_version: string;
  artifact_id: string | null;
  safe_error_code: string | null;
  created_at: string;
  updated_at: string;
  completed_at: string | null;
  file_name?: string;
  media_type?: string;
  size_bytes?: number;
  sha256?: string;
  scan_status?: 'NOT_SCANNED' | 'SCANNING' | 'CLEAN' | 'INFECTED' | 'SCAN_FAILED' | 'SCAN_UNAVAILABLE';
  scanner_name?: string | null;
  scanner_version?: string | null;
  scan_error_code?: string | null;
}

export interface ExportRunListResponse {
  project_id: string;
  export_runs: ExportRun[];
  total: number;
}

export interface ProjectPermissionsResponse {
  project_id: string;
  role: string | null;
  permissions: string[];
}

export interface ExportReconciliationResponse {
  project_id: string;
  checked: number;
  expired: number;
  missing: number;
  orphaned: number;
  hash_mismatch: number;
  cleaned: number;
  failed: number;
}

export interface AuditEvent {
  event_id: string;
  project_id: string;
  request_id: string;
  actor: string;
  action: string;
  result: string;
  deployment_mode: DeploymentMode;
  data_level: DataLevel;
  detail: Record<string, string | number | boolean>;
  created_at: string;
  updated_at: string;
  // True once retention moved the event into cold storage. It stays readable either way.
  archived: boolean;
}

export interface AuditEventListResponse {
  project_id: string;
  events: AuditEvent[];
  total: number;
}

export interface DocumentRecord {
  document_id: string;
  project_id: string;
  filename: string;
  mime_type: string;
  file_type: string;
  checksum: string;
  size_bytes: number;
  status: DocumentStatus;
  page_count: number;
  parser_name: string | null;
  parser_version: string | null;
}

export interface ParsedTableCell {
  row_index: number;
  column_index: number;
  text: string;
  row_span: number;
  column_span: number;
  bounding_box: BoundingBox | null;
}

export interface BoundingBox {
  x0: number;
  y0: number;
  x1: number;
  y1: number;
}

export interface ParsedTable {
  table_id: string;
  page_number: number;
  rows: string[][];
  cells: ParsedTableCell[];
  bounding_box: BoundingBox | null;
}

export interface ParsedDocumentBlock {
  document_id: string;
  page_number: number;
  block_id: string;
  block_type: string;
  text: string;
  bounding_box: BoundingBox | null;
  parser_name: string;
  parser_version: string;
  metadata: Record<string, unknown>;
}

export interface ParsedDocument {
  document: DocumentRecord;
  blocks: ParsedDocumentBlock[];
  tables: ParsedTable[];
}

export interface ParseTaskRecord {
  task_id: string;
  document_id: string;
  project_id: string;
  status: ParseTaskStatus;
  idempotency_key: string;
  attempt_count: number;
  error_type: string | null;
  error_message: string | null;
  retryable: boolean;
  parser_name: string | null;
  parser_version: string | null;
}

export interface OcrTaskView {
  task_id: string;
  document_id: string;
  project_id: string;
  source_parse_task_id: string;
  status: OcrTaskStatus;
  idempotency_key: string;
  attempt_count: number;
  error_code: string | null;
  error_message: string | null;
  retryable: boolean;
  provider_name: string | null;
  provider_version: string | null;
  created_at: string;
  updated_at: string;
  result_json: Record<string, unknown> | null;
  lease_owner?: string | null;
  lease_expires_at?: string | null;
  execution_context_json?: Record<string, unknown> | null;
}

export interface OcrPageInput {
  page_number: number;
  text: string;
}

export interface RetrievalQuery {
  project_id: string;
  query_text: string;
  top_k: number;
  document_id?: string | null;
  page_number?: number | null;
  block_type?: string | null;
  document_ids: string[];
  block_types: string[];
}

export interface RetrievalCandidate {
  project_id: string;
  document_id: string;
  page_number: number;
  block_id: string;
  text: string;
  block_type: string;
  keyword_score: number;
  vector_score: number;
  fused_score: number;
  retrieval_method: RetrievalMethod;
}

export interface RetrievalResult {
  query: RetrievalQuery;
  candidates: RetrievalCandidate[];
  total_candidates: number;
}

export interface ScoringResultSourceRef {
  document_id: string;
  page_number: number;
  block_id: string;
  quote: string;
}

export interface ScoringResultItem {
  item_name: string;
  category: string;
  score_value: number;
  status: ScoringResultItemStatus;
  explanation: string;
  required_evidence: string[];
  source_refs: ScoringResultSourceRef[];
}

export interface ScoringResultSummary {
  item_count: number;
  total_score: number;
}

export interface ScoringResult {
  result_version: string;
  rubric_version: string;
  scoring_run_id: string;
  requirement_run_id: string;
  document_id: string;
  status: ScoringResultStatus;
  items: ScoringResultItem[];
  summary: ScoringResultSummary;
  error_code?: string | null;
  error_message?: string | null;
}

export interface ScoringResultView {
  scoring_run_id: string;
  requirement_run_id: string;
  document_id: string;
  status: ScoringRunStatus;
  error_code: string | null;
  error_message: string | null;
  created_at: string;
  updated_at: string;
  result_json: ScoringResult | null;
}

export interface DocumentUploadResponse {
  document: DocumentRecord;
}

export interface DocumentListResponse {
  project: ProjectRecord;
  documents: DocumentRecord[];
  total: number;
}

export interface DocumentParseResponse {
  document: DocumentRecord;
  parse_task: ParseTaskRecord;
  parsed_document: ParsedDocument | null;
}

export interface OcrTaskCreateResponse {
  document: DocumentRecord | null;
  parse_task: ParseTaskRecord | null;
  ocr_task: OcrTaskView;
  parsed_document: ParsedDocument | null;
}

export interface OcrTaskActionResponse {
  document: DocumentRecord | null;
  parse_task?: ParseTaskRecord | null;
  ocr_task: OcrTaskView;
  parsed_document: ParsedDocument | null;
}

export type RequirementRunStatus = 'pending' | 'running' | 'completed' | 'failed';

export interface RequirementRunView {
  run_id: string;
  project_id: string;
  document_id: string;
  status: RequirementRunStatus;
  error_code: string | null;
  error_message: string | null;
  created_at: string;
  updated_at: string;
  result_json: Record<string, unknown> | null;
}

export interface RequirementExtractionResult {
  requirements: Array<Record<string, unknown>>;
  validation_issues: Array<Record<string, unknown>>;
  status: RequirementRunStatus | string;
  error_code: string | null;
  error_message?: string | null;
  run_metadata: Record<string, unknown>;
}

export interface RequirementRunCreateResponse {
  result: RequirementExtractionResult;
  requirement_run: RequirementRunView | null;
}

export interface ProjectSearchResponse {
  query: RetrievalQuery;
  candidates: RetrievalCandidate[];
  total_candidates: number;
}

export interface ScoringRunCreateResponse extends ScoringResultView {}

export interface EvidenceReference {
  document_id: string;
  page_number: number;
  block_id: string;
  quote: string;
}

export interface RequirementItem {
  requirement_id: string;
  project_id: string;
  requirement_run_id: string;
  document_id: string;
  requirement_type: string;
  title: string;
  normalized_text: string;
  mandatory: boolean;
  category: string | null;
  parameter_name: string | null;
  expected_value: string | number | null;
  operator: string | null;
  unit: string | null;
  evidence: EvidenceReference[];
  confidence: number;
  review_status: RequirementReviewStatus;
}

export type RuleStatus = 'PASS' | 'FAIL' | 'NEEDS_REVIEW' | 'NOT_APPLICABLE';

export type RuleCode =
  | 'mandatory_response_required'
  | 'evidence_required'
  | 'technical_parameter_complete'
  | 'deleted_source_invalid'
  | 'unsupported_claim_requires_review';

export interface RuleResult {
  rule_code: RuleCode;
  status: RuleStatus;
  message: string;
}

export interface ResponseMatrixItem {
  matrix_item_id: string;
  project_id: string;
  requirement_id: string;
  response_text: string;
  response_status: MatrixResponseStatus;
  evidence: EvidenceReference[];
  validation_status: MatrixResponseStatus;
  rule_results: RuleResult[];
  review_status: RequirementReviewStatus;
  review_comment: string | null;
  reviewer_id: string | null;
  version: number;
}

export interface ResponseMatrixReviewRecord {
  review_id: string;
  project_id: string;
  matrix_item_id: string;
  previous_status: RequirementReviewStatus;
  new_status: RequirementReviewStatus;
  reviewer_id: string;
  reviewer: {
    user_id: string;
    display_name: string | null;
    email: string | null;
  };
  review_comment: string | null;
  request_id: string;
  created_at: string | null;
}

export interface ResponseMatrixListResponse {
  project_id: string;
  items: ResponseMatrixItem[];
  total: number;
}

export interface ResponseMatrixValidationResponse {
  project_id: string;
  matrix_item_id: string;
  validation_status: MatrixResponseStatus;
  rule_results: RuleResult[];
  version: number;
}

export interface ResponseMatrixReviewHistoryResponse {
  project_id: string;
  matrix_item_id: string;
  reviews: ResponseMatrixReviewRecord[];
  total: number;
}

export interface EvidenceSelection {
  document_id: string;
  page_number: number;
  block_id: string;
}
