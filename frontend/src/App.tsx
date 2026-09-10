import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import {
  Activity,
  AlertCircle,
  ArrowRight,
  CheckCircle2,
  ChevronRight,
  CircleAlert,
  CloudUpload,
  Copy,
  Database,
  Download,
  FileSearch,
  FolderOpen,
  Loader2,
  MinusCircle,
  RefreshCw,
  Search,
  ShieldAlert,
  ScrollText,
  Trash2,
  Upload,
  WandSparkles,
  Wrench,
} from 'lucide-react';
import { ApiError, createApiClient, resolveApiBase } from './api';
import { buildAiCodegenPrompt } from './aiCodegen';
import {
  describeDocumentParseOutcome,
  describeDocumentStructureOutcome,
  describeParsePanelNote,
  isCurrentDocumentResponse,
  isCurrentParsedDocument,
} from './documentParseState';
import { ExportCenter } from './ExportCenterPanel';
import type {
  AuditEvent,
  DataLevel,
  DeploymentMode,
  DocumentRecord,
  HealthResponse,
  OcrPageInput,
  OcrTaskView,
  ParsedDocument,
  ParsedDocumentBlock,
  ParsedTable,
  ProjectRecord,
  ProjectSearchResponse,
  ReadyResponse,
  RequirementRunView,
  ScoringResultItem,
  ScoringResultView,
  RetrievalCandidate,
  RequirementItem,
  RequirementReviewStatus,
  ResponseMatrixItem,
  ResponseMatrixReviewRecord,
} from './types';
import {
  REVIEW_STATUS_FILTERS,
  allowedReviewActions,
  filterByReviewStatus,
  reviewStatusLabel,
  ruleStatusLabel,
  summarizeRuleResults,
  validationStatusLabel,
} from './responseMatrix';
import {
  createEmptyWorkspace,
  loadWorkspace,
  saveWorkspace,
  trimProjectSelections,
  withDocument,
  withOcrTask,
  withProject,
  withScoringRun,
  withoutDocument,
  withoutProject,
  type WorkspaceState,
} from './workspace';

type FeedbackTone = 'idle' | 'loading' | 'success' | 'warning' | 'error';

interface FeedbackState {
  tone: FeedbackTone;
  title: string;
  message: string;
  requestId?: string | null;
}

interface SystemSnapshot {
  health: HealthResponse | null;
  ready: ReadyResponse | null;
  loading: boolean;
  error: string | null;
}

interface ProjectFormState {
  name: string;
  dataLevel: DataLevel;
  deploymentMode: DeploymentMode;
  projectId: string;
}

interface DocumentFormState {
  documentId: string;
  idempotencyKey: string;
}

interface OcrFormState {
  taskId: string;
  pagesText: string;
  idempotencyKey: string;
  failCode: string;
  failMessage: string;
}

interface SearchFormState {
  query: string;
  topK: number;
}

interface ScoringFormState {
  runId: string;
  requirementRunId: string;
  modelName: string;
  promptVersion: string;
  timeoutSeconds: number;
  maxRetries: number;
  idempotencyKey: string;
}

const api = createApiClient();

const defaultProjectForm: ProjectFormState = {
  name: '',
  dataLevel: 'PUBLIC',
  deploymentMode: 'PUBLIC_DEMO',
  projectId: '',
};

const defaultDocumentForm: DocumentFormState = {
  documentId: '',
  idempotencyKey: '',
};

const defaultOcrForm: OcrFormState = {
  taskId: '',
  pagesText: '1|第一页 OCR 文本\n2|第二页 OCR 文本',
  idempotencyKey: '',
  failCode: 'OCR_PROVIDER_UNAVAILABLE',
  failMessage: 'provider is down',
};

const defaultSearchForm: SearchFormState = {
  query: '',
  topK: 5,
};

const defaultScoringForm: ScoringFormState = {
  runId: '',
  requirementRunId: '',
  modelName: 'score-model',
  promptVersion: 'score-v1',
  timeoutSeconds: 30,
  maxRetries: 0,
  idempotencyKey: '',
};

const workflowGuide = [
  {
    step: '01',
    title: '准备输入',
    description: '先创建或加载项目，再上传文档，建立后续分析所需的上下文。',
    hint: '项目 / 文档',
    primary: false,
  },
  {
    step: '02',
    title: '配置参数',
    description: '在项目就绪后补充 OCR 任务、检索条件和幂等信息。',
    hint: 'OCR / 检索',
    primary: false,
  },
  {
    step: '03',
    title: '执行分析',
    description: '生成响应矩阵、运行规则校验，并逐条完成人工复核。',
    hint: '主操作区',
    primary: true,
  },
  {
    step: '04',
    title: '查看结果',
    description: '查看评分结果、状态和系统就绪信息，确认本次执行是否完整。',
    hint: '评分 / 系统',
    primary: false,
  },
  {
    step: '05',
    title: '后续操作',
    description: '在结果确认后导出项目、矩阵或审核报告，供下载和归档。',
    hint: '导出 / 下载',
    primary: false,
  },
] as const;

function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}

function describeError(error: unknown): FeedbackState {
  if (error instanceof ApiError) {
    return {
      tone: 'error',
      title: error.code,
      message: error.message,
      requestId: error.requestId,
    };
  }
  if (error instanceof Error) {
    return {
      tone: 'error',
      title: 'REQUEST_FAILED',
      message: error.message,
    };
  }
  return {
    tone: 'error',
    title: 'REQUEST_FAILED',
    message: '请求失败',
  };
}

function requestLabel(state: FeedbackState): string {
  if (state.requestId) {
    return `${state.title} · ${state.requestId}`;
  }
  return state.title;
}

function parseOcrPages(input: string): OcrPageInput[] {
  const pages: OcrPageInput[] = [];
  for (const rawLine of input.split('\n')) {
    const line = rawLine.trim();
    if (!line) {
      continue;
    }
    const delimiterIndex = line.indexOf('|') >= 0 ? line.indexOf('|') : line.indexOf(':');
    if (delimiterIndex < 0) {
      throw new Error('OCR 页输入需要使用“页码|文本”格式');
    }
    const pageText = line.slice(0, delimiterIndex).trim();
    const text = line.slice(delimiterIndex + 1).trim();
    const pageNumber = Number(pageText);
    if (!Number.isInteger(pageNumber) || pageNumber < 1) {
      throw new Error(`无效页码：${pageText}`);
    }
    if (!text) {
      throw new Error(`第 ${pageNumber} 页文本为空`);
    }
    pages.push({ page_number: pageNumber, text });
  }
  if (!pages.length) {
    throw new Error('至少需要一页 OCR 文本');
  }
  return pages;
}

function formatBytes(size: number): string {
  if (size < 1024) {
    return `${size} B`;
  }
  if (size < 1024 * 1024) {
    return `${(size / 1024).toFixed(1)} KB`;
  }
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

function stringifyDetails(details: Record<string, unknown> | null | undefined): string | null {
  if (!details) {
    return null;
  }
  try {
    return JSON.stringify(details);
  } catch {
    return '[unserializable details]';
  }
}

function sortByNewest<T extends { created_at?: string; updated_at?: string }>(items: T[]): T[] {
  return [...items].sort((left, right) => {
    const leftTime = left.updated_at ?? left.created_at ?? '';
    const rightTime = right.updated_at ?? right.created_at ?? '';
    return rightTime.localeCompare(leftTime);
  });
}

function requirementResultCount(run: RequirementRunView | null): number | null {
  const requirements = run?.result_json?.requirements;
  return Array.isArray(requirements) ? requirements.length : null;
}

function RequirementMatrixPanel({
  projectId,
  refreshToken,
  requirementRun,
  requirementFeedback,
}: {
  projectId: string | null;
  refreshToken: number;
  requirementRun: RequirementRunView | null;
  requirementFeedback: FeedbackState;
}): ReactNode {
  const [requirements, setRequirements] = useState<RequirementItem[]>([]);
  const [matrix, setMatrix] = useState<ResponseMatrixItem[]>([]);
  const [history, setHistory] = useState<Record<string, ResponseMatrixReviewRecord[]>>({});
  const [comments, setComments] = useState<Record<string, string>>({});
  const [codegenDrafts, setCodegenDrafts] = useState<Record<string, string>>({});
  const [filter, setFilter] = useState('');
  const [reviewFilter, setReviewFilter] = useState<RequirementReviewStatus | 'ALL'>('ALL');
  const [loading, setLoading] = useState(false);
  // Keyed by matrix item so a row disables only its own buttons while a write is in
  // flight. This is what stops a double-click from sending two review decisions.
  const [pending, setPending] = useState<Record<string, boolean>>({});
  const [message, setMessage] = useState('');

  async function refresh(): Promise<void> {
    if (!projectId) return;
    setLoading(true);
    try {
      const [requirementsResponse, matrixResponse] = await Promise.all([
        api.listRequirements(projectId),
        api.listResponseMatrix(projectId),
      ]);
      setRequirements(requirementsResponse.data.requirements);
      setMatrix(matrixResponse.data.items);
      setMessage('');
    } catch (error) {
      setMessage(error instanceof ApiError ? error.message : '需求矩阵加载失败');
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void refresh();
  }, [projectId, refreshToken]);

  function replaceItem(updated: ResponseMatrixItem): void {
    setMatrix((current) =>
      current.map((row) => (row.matrix_item_id === updated.matrix_item_id ? updated : row)),
    );
  }

  async function withPending(matrixItemId: string, action: () => Promise<void>): Promise<void> {
    if (pending[matrixItemId]) return;
    setPending((current) => ({ ...current, [matrixItemId]: true }));
    try {
      await action();
    } finally {
      setPending((current) => ({ ...current, [matrixItemId]: false }));
    }
  }

  async function saveResponse(item: ResponseMatrixItem, responseText: string): Promise<void> {
    if (!projectId || responseText === item.response_text) return;
    await withPending(item.matrix_item_id, async () => {
      try {
        const { data } = await api.updateResponseMatrix(item.matrix_item_id, projectId, {
          expected_version: item.version,
          response_text: responseText,
        });
        replaceItem(data.item);
        setMessage('');
      } catch (error) {
        setMessage(error instanceof ApiError ? error.message : '响应保存失败');
      }
    });
  }

  async function attachRequirementEvidence(
    item: ResponseMatrixItem,
    requirement: RequirementItem,
  ): Promise<void> {
    if (!projectId || requirement.evidence.length === 0) return;
    await withPending(item.matrix_item_id, async () => {
      try {
        const { data } = await api.updateResponseMatrix(item.matrix_item_id, projectId, {
          expected_version: item.version,
          // Only the locator is sent; the backend re-reads the quote from the stored block.
          evidence: requirement.evidence.map((reference) => ({
            document_id: reference.document_id,
            page_number: reference.page_number,
            block_id: reference.block_id,
          })),
        });
        replaceItem(data.item);
        setMessage('');
      } catch (error) {
        setMessage(error instanceof ApiError ? error.message : '证据引用失败');
      }
    });
  }

  async function review(
    item: ResponseMatrixItem,
    reviewStatus: RequirementReviewStatus,
  ): Promise<void> {
    if (!projectId) return;
    await withPending(item.matrix_item_id, async () => {
      try {
        const { data } = await api.reviewResponseMatrix(item.matrix_item_id, projectId, {
          review_status: reviewStatus,
          expected_version: item.version,
          review_comment: comments[item.matrix_item_id] ?? undefined,
        });
        replaceItem(data.item);
        setComments((current) => ({ ...current, [item.matrix_item_id]: '' }));
        setMessage('');
      } catch (error) {
        setMessage(error instanceof ApiError ? error.message : '审核提交失败');
      }
    });
  }

  async function loadHistory(item: ResponseMatrixItem): Promise<void> {
    if (!projectId) return;
    try {
      const { data } = await api.getResponseMatrixReviewHistory(item.matrix_item_id, projectId);
      setHistory((current) => ({ ...current, [item.matrix_item_id]: data.reviews }));
    } catch (error) {
      setMessage(error instanceof ApiError ? error.message : '审核历史加载失败');
    }
  }

  function generateAiCodegenPrompt(
    requirement: RequirementItem,
    item: ResponseMatrixItem,
  ): void {
    const draft = buildAiCodegenPrompt({ requirement, matrixItem: item });
    setCodegenDrafts((current) => ({ ...current, [item.matrix_item_id]: draft }));
    setMessage('');
  }

  async function copyAiCodegenPrompt(item: ResponseMatrixItem): Promise<void> {
    const draft = codegenDrafts[item.matrix_item_id];
    if (!draft) return;
    if (!navigator.clipboard) {
      setMessage('当前浏览器不支持剪贴板复制，请手动复制生成内容。');
      return;
    }
    try {
      await navigator.clipboard.writeText(draft);
      setMessage('AI 代码生成提示词已复制。');
    } catch {
      setMessage('复制失败，请手动复制生成内容。');
    }
  }

  async function initializeMatrix(): Promise<void> {
    if (!projectId) return;
    setLoading(true);
    try {
      await api.createResponseMatrix(projectId);
      await refresh();
    } catch (error) {
      setMessage(error instanceof ApiError ? error.message : '响应矩阵生成失败');
      setLoading(false);
    }
  }

  async function runValidation(): Promise<void> {
    if (!projectId) return;
    setLoading(true);
    try {
      const { data } = await api.validateResponseMatrix(projectId);
      setMatrix(data.items);
      setMessage('');
    } catch (error) {
      setMessage(error instanceof ApiError ? error.message : '规则校验失败');
    } finally {
      setLoading(false);
    }
  }

  const visibleMatrixIds = new Set(
    filterByReviewStatus(matrix, reviewFilter).map((item) => item.matrix_item_id),
  );
  const visibleRequirements = requirements.filter((requirement) => {
    const matches = `${requirement.title} ${requirement.requirement_type}`
      .toLowerCase()
      .includes(filter.toLowerCase());
    if (!matches) return false;
    if (reviewFilter === 'ALL') return true;
    const item = matrix.find((row) => row.requirement_id === requirement.requirement_id);
    return item !== undefined && visibleMatrixIds.has(item.matrix_item_id);
  });
  if (!projectId) {
    return (
      <section className="panel panel-response-matrix">
        <div className="section-heading">
          <div className="section-title">
            <span className="section-icon">
              <ScrollText size={16} />
            </span>
            <div>
              <h2>需求项与响应矩阵</h2>
              <p>先选择项目，再生成矩阵、运行规则校验和人工复核。</p>
            </div>
          </div>
        </div>
        <EmptyState title="先选择项目，再进入矩阵步骤" description="响应矩阵依赖已创建的项目和已解析的需求项。">
          <ScrollText size={18} />
        </EmptyState>
      </section>
    );
  }
  return (
    <section className="panel panel-response-matrix">
      <div className="section-heading">
        <div className="section-title">
          <span className="section-icon">
            <ScrollText size={16} />
          </span>
          <div>
            <h2>需求项与响应矩阵</h2>
            <p>先生成矩阵，再逐条运行规则校验，最后把人工复核结论显式落库。</p>
          </div>
        </div>
      </div>
      <StatusBanner feedback={requirementFeedback} />
      {requirementRun ? (
        <div className="section-block">
          <KeyValueGrid
            items={[
              ['需求抽取 run ID', requirementRun.run_id],
              ['抽取文档 ID', requirementRun.document_id],
              ['抽取状态', requirementRun.status],
              ['抽取结果数', String(requirementResultCount(requirementRun) ?? '-')],
              ['抽取错误码', requirementRun.error_code ?? '-'],
            ]}
          />
          {requirementRun.error_message ? <MutedText>{requirementRun.error_message}</MutedText> : null}
        </div>
      ) : null}
      <div className="stack">
        <div className="button-row wrap">
          <button
            type="button"
            className="button button-secondary"
            onClick={() => void refresh()}
            disabled={loading}
          >
            {loading ? '加载中…' : '刷新'}
          </button>
          <button
            type="button"
            className="button button-secondary"
            onClick={() => void initializeMatrix()}
            disabled={loading || requirements.length === 0}
          >
            生成矩阵
          </button>
          <button
            type="button"
            className="button button-primary"
            onClick={() => void runValidation()}
            disabled={loading || matrix.length === 0}
          >
            运行规则校验
          </button>
        </div>
        <div className="field-grid">
          <label className="field">
            <span>筛选需求</span>
            <input
              aria-label="筛选需求"
              placeholder="按标题或类型筛选"
              value={filter}
              onChange={(event) => setFilter(event.target.value)}
            />
          </label>
          <label className="field">
            <span>审核状态</span>
            <select
              aria-label="按审核状态筛选"
              value={reviewFilter}
              onChange={(event) =>
                setReviewFilter(event.target.value as RequirementReviewStatus | 'ALL')
              }
            >
              {REVIEW_STATUS_FILTERS.map((status) => (
                <option key={status} value={status}>
                  {status === 'ALL' ? '全部' : reviewStatusLabel(status)}
                </option>
              ))}
            </select>
          </label>
        </div>
      </div>
      {message && <p className="banner banner-error">{message}</p>}
      {loading && visibleRequirements.length === 0 ? (
        <p className="empty-state">加载中…</p>
      ) : visibleRequirements.length === 0 ? (
        <p className="empty-state">暂无已持久化需求项，请先完成解析和需求抽取。</p>
      ) : (
        <div className="table-scroll">
          <table>
            <thead>
              <tr>
                <th>需求</th>
                <th>类型</th>
                <th>证据</th>
                <th>响应</th>
                <th>规则校验</th>
                <th>审核</th>
              </tr>
            </thead>
            <tbody>
              {visibleRequirements.map((requirement) => {
                const item = matrix.find((row) => row.requirement_id === requirement.requirement_id);
                if (!item) {
                  return (
                    <tr key={requirement.requirement_id}>
                      <td><strong>{requirement.title}</strong><small>{requirement.normalized_text}</small></td>
                      <td>{requirement.requirement_type}</td>
                      <td colSpan={4}>未生成矩阵项</td>
                    </tr>
                  );
                }
                const busy = pending[item.matrix_item_id] === true;
                const summary = summarizeRuleResults(item.rule_results);
                const codegenDraft = codegenDrafts[item.matrix_item_id];
                return (
                  <tr key={requirement.requirement_id}>
                    <td><strong>{requirement.title}</strong><small>{requirement.normalized_text}</small></td>
                    <td>
                      {requirement.requirement_type}
                      {requirement.mandatory && <span className="status-chip">强制</span>}
                    </td>
                    <td>
                      {item.evidence.length} 条
                      <button
                        type="button"
                        className="button button-ghost"
                        disabled={busy || requirement.evidence.length === 0}
                        onClick={() => void attachRequirementEvidence(item, requirement)}
                      >
                        引用招标原文
                      </button>
                    </td>
                    <td>
                      <textarea
                        aria-label={`响应 ${requirement.title}`}
                        defaultValue={item.response_text}
                        disabled={busy}
                        onBlur={(event) => void saveResponse(item, event.target.value)}
                      />
                      <div className="button-row wrap ai-codegen-actions">
                        <button
                          type="button"
                          className="button button-secondary"
                          disabled={busy}
                          onClick={() => generateAiCodegenPrompt(requirement, item)}
                        >
                          <WandSparkles size={14} />
                          AI 生成代码
                        </button>
                        <button
                          type="button"
                          className="button button-ghost"
                          disabled={!codegenDraft}
                          onClick={() => void copyAiCodegenPrompt(item)}
                        >
                          <Copy size={14} />
                          复制提示词
                        </button>
                      </div>
                      {codegenDraft && (
                        <pre className="ai-codegen-preview" aria-label={`AI 代码生成提示词 ${requirement.title}`}>
                          {codegenDraft}
                        </pre>
                      )}
                    </td>
                    <td>
                      <span className="status-chip">{validationStatusLabel(item.validation_status)}</span>
                      {item.rule_results.length === 0 ? (
                        <small>尚未运行规则校验</small>
                      ) : (
                        <>
                          <small>
                            通过 {summary.PASS} / 不通过 {summary.FAIL} / 待复核 {summary.NEEDS_REVIEW}
                          </small>
                          <ul className="rule-results">
                            {item.rule_results.map((result) => (
                              <li key={result.rule_code}>
                                <code>{result.rule_code}</code>
                                <span className="status-chip">{ruleStatusLabel(result.status)}</span>
                                <small>{result.message}</small>
                              </li>
                            ))}
                          </ul>
                        </>
                      )}
                    </td>
                    <td>
                      <span className="status-chip">{reviewStatusLabel(item.review_status)}</span>
                      <textarea
                        aria-label={`审核意见 ${requirement.title}`}
                        placeholder="审核意见（可选）"
                        value={comments[item.matrix_item_id] ?? ''}
                        disabled={busy}
                        onChange={(event) =>
                          setComments((current) => ({
                            ...current,
                            [item.matrix_item_id]: event.target.value,
                          }))
                        }
                      />
                      {allowedReviewActions(item.review_status).map((next) => (
                        <button
                          key={next}
                          type="button"
                          className="button button-secondary"
                          disabled={busy}
                          onClick={() => void review(item, next)}
                        >
                          {busy ? '提交中…' : `置为${reviewStatusLabel(next)}`}
                        </button>
                      ))}
                      <button
                        type="button"
                        className="button button-ghost"
                        disabled={busy}
                        onClick={() => void loadHistory(item)}
                      >
                        审核历史
                      </button>
                      {history[item.matrix_item_id] !== undefined && (
                        history[item.matrix_item_id].length === 0 ? (
                          <small>暂无审核记录</small>
                        ) : (
                          <ul className="review-history">
                            {history[item.matrix_item_id].map((record) => (
                              <li key={record.review_id}>
                                {reviewStatusLabel(record.previous_status)} →{' '}
                                {reviewStatusLabel(record.new_status)}
                                <small>
                                  {record.reviewer.display_name ?? record.reviewer.email ?? record.reviewer_id}
                                  {record.created_at ? ` · ${record.created_at}` : ''}
                                  {record.review_comment ? ` · ${record.review_comment}` : ''}
                                </small>
                              </li>
                            ))}
                          </ul>
                        )
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function App() {
  const [workspace, setWorkspace] = useState<WorkspaceState>(() => {
    if (typeof window === 'undefined') {
      return createEmptyWorkspace();
    }
    return loadWorkspace(window.localStorage);
  });
  const [system, setSystem] = useState<SystemSnapshot>({
    health: null,
    ready: null,
    loading: true,
    error: null,
  });
  const [projectForm, setProjectForm] = useState<ProjectFormState>(defaultProjectForm);
  const [documentForm, setDocumentForm] = useState<DocumentFormState>(defaultDocumentForm);
  const [ocrForm, setOcrForm] = useState<OcrFormState>(defaultOcrForm);
  const [searchForm, setSearchForm] = useState<SearchFormState>(defaultSearchForm);
  const [scoringForm, setScoringForm] = useState<ScoringFormState>(defaultScoringForm);
  const [uploadFile, setUploadFile] = useState<File | null>(null);
  const [projectFeedback, setProjectFeedback] = useState<FeedbackState>({
    tone: 'idle',
    title: '等待操作',
    message: '创建或加载项目后开始。',
  });
  const [documentFeedback, setDocumentFeedback] = useState<FeedbackState>({
    tone: 'idle',
    title: '等待操作',
    message: '上传、解析或删除文档后会在此显示结果。',
  });
  const [ocrFeedback, setOcrFeedback] = useState<FeedbackState>({
    tone: 'idle',
    title: '等待操作',
    message: 'OCR 任务、开始、完成、失败和重试结果会在此显示。',
  });
  const [searchFeedback, setSearchFeedback] = useState<FeedbackState>({
    tone: 'idle',
    title: '等待操作',
    message: '检索结果会保留证据上下文。',
  });
  const [scoringFeedback, setScoringFeedback] = useState<FeedbackState>({
    tone: 'idle',
    title: '等待操作',
    message: '评分运行结果会展示状态、分数和证据引用。',
  });
  const [requirementFeedback, setRequirementFeedback] = useState<FeedbackState>({
    tone: 'idle',
    title: '等待操作',
    message: '文档完成解析后，会使用当前文档的 blocks 执行需求抽取。',
  });
  const [selectedProject, setSelectedProject] = useState<ProjectRecord | null>(null);
  const [selectedDocument, setSelectedDocument] = useState<DocumentRecord | null>(null);
  const [parsedDocument, setParsedDocument] = useState<ParsedDocument | null>(null);
  const [currentParseTask, setCurrentParseTask] = useState<{
    task_id: string;
    status: string;
    error_type: string | null;
    error_message: string | null;
  } | null>(null);
  const [currentOcrTask, setCurrentOcrTask] = useState<OcrTaskView | null>(null);
  const [latestRequirementRun, setLatestRequirementRun] = useState<RequirementRunView | null>(null);
  const [requirementsRefreshToken, setRequirementsRefreshToken] = useState(0);
  const [searchResult, setSearchResult] = useState<ProjectSearchResponse | null>(null);
  const [scoringResult, setScoringResult] = useState<ScoringResultView | null>(null);
  const [projectList, setProjectList] = useState<ProjectRecord[]>([]);
  // The approval secret is kept in component state only: it is never persisted to the
  // workspace snapshot in localStorage.
  const [exportApproval, setExportApproval] = useState('');
  const [auditTrail, setAuditTrail] = useState<{ projectId: string; events: AuditEvent[] } | null>(
    null,
  );
  const [documentList, setDocumentList] = useState<DocumentRecord[]>([]);
  const documentRequestVersionRef = useRef(0);
  const activeDocumentIdRef = useRef<string | null>(null);
  const recentOcrTasks = useMemo(
    () =>
      workspace.selectedProjectId ? sortByNewest(workspace.recentOcrTasksByProject[workspace.selectedProjectId] ?? []) : [],
    [workspace],
  );
  const recentScoringRuns = useMemo(
    () => sortByNewest(workspace.recentScoringRuns),
    [workspace.recentScoringRuns],
  );
  const currentParsedDocument = isCurrentParsedDocument(parsedDocument, selectedDocument) ? parsedDocument : null;
  const parsePanelNote = describeParsePanelNote(currentParseTask, currentParsedDocument);

  function invalidateDocumentResult(clearParseTask = false): number {
    documentRequestVersionRef.current += 1;
    setParsedDocument(null);
    setLatestRequirementRun(null);
    setRequirementFeedback({
      tone: 'idle',
      title: '等待操作',
      message: '文档完成解析后，会使用当前文档的 blocks 执行需求抽取。',
    });
    if (clearParseTask) {
      setCurrentParseTask(null);
    }
    return documentRequestVersionRef.current;
  }

  function currentDocumentRequestVersion(): number {
    return documentRequestVersionRef.current;
  }

  useEffect(() => {
    if (typeof window === 'undefined') {
      return;
    }
    saveWorkspace(window.localStorage, workspace);
  }, [workspace]);

  useEffect(() => {
    let cancelled = false;
    async function loadSystem() {
      setSystem((current) => ({ ...current, loading: true, error: null }));
      try {
        const [healthResponse, readyResponse] = await Promise.all([api.pingHealth(), api.pingReady()]);
        if (cancelled) {
          return;
        }
        setSystem({
          health: healthResponse.data,
          ready: readyResponse.data,
          loading: false,
          error: null,
        });
      } catch (error) {
        if (cancelled) {
          return;
        }
        setSystem({
          health: null,
          ready: null,
          loading: false,
          error: error instanceof Error ? error.message : '系统状态加载失败',
        });
      }
    }
    void loadSystem();
    return () => {
      cancelled = true;
    };
  }, []);

  async function refreshProjects(): Promise<void> {
    try {
      const { data } = await api.listProjects();
      setProjectList(sortByNewest(data.projects));
    } catch {
      // Keep the previous list when a refresh fails; action handlers already reported status.
    }
  }

  async function refreshDocuments(projectId: string): Promise<void> {
    try {
      const { data } = await api.listProjectDocuments(projectId);
      setDocumentList(data.documents);
    } catch {
      // Keep the previous list when a refresh fails; action handlers already reported status.
    }
  }

  useEffect(() => {
    let cancelled = false;
    async function loadProjects() {
      try {
        const { data } = await api.listProjects();
        if (cancelled) {
          return;
        }
        setProjectList(sortByNewest(data.projects));
      } catch {
        if (!cancelled) {
          setProjectList([]);
        }
      }
    }
    void loadProjects();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    async function loadDocuments() {
      if (!workspace.selectedProjectId) {
        setDocumentList([]);
        return;
      }
      try {
        const { data } = await api.listProjectDocuments(workspace.selectedProjectId);
        if (cancelled) {
          return;
        }
        setDocumentList(data.documents);
      } catch {
        if (!cancelled) {
          setDocumentList([]);
        }
      }
    }
    void loadDocuments();
    return () => {
      cancelled = true;
    };
  }, [workspace.selectedProjectId]);

  useEffect(() => {
    if (!workspace.selectedProjectId) {
      setSelectedProject(null);
      return;
    }
    const project = projectList.find((item) => item.project_id === workspace.selectedProjectId) ?? null;
    setSelectedProject(project);
  }, [projectList, workspace.selectedProjectId]);

  useEffect(() => {
    const documentId = selectedDocument?.document_id ?? null;
    if (activeDocumentIdRef.current !== null && activeDocumentIdRef.current !== documentId) {
      invalidateDocumentResult(true);
    }
    activeDocumentIdRef.current = documentId;
  }, [selectedDocument?.document_id]);

  useEffect(() => {
    if (!workspace.selectedProjectId) {
      setSelectedDocument(null);
      setParsedDocument(null);
      setCurrentParseTask(null);
      setCurrentOcrTask(null);
      setSearchResult(null);
      setScoringResult(null);
      return;
    }
    const projectId = workspace.selectedProjectId;
    const document = documentList.find((item) => item.document_id === workspace.selectedDocumentId) ?? documentList[0] ?? null;
    setSelectedDocument(document);
    if (document && workspace.selectedDocumentId !== document.document_id) {
      setWorkspace((current) => ({ ...current, selectedDocumentId: document.document_id }));
    }
    const ocrTask =
      (workspace.recentOcrTasksByProject[projectId] ?? []).find((item) => item.task_id === workspace.selectedOcrTaskId) ??
      (workspace.recentOcrTasksByProject[projectId] ?? [])[0] ??
      null;
    setCurrentOcrTask(ocrTask);
    if (ocrTask && workspace.selectedOcrTaskId !== ocrTask.task_id) {
      setWorkspace((current) => ({ ...current, selectedOcrTaskId: ocrTask.task_id }));
    }
    const scoringRun =
      workspace.recentScoringRuns.find((item) => item.scoring_run_id === workspace.selectedScoringRunId) ??
      workspace.recentScoringRuns[0] ??
      null;
    setScoringResult(scoringRun);
    if (scoringRun && workspace.selectedScoringRunId !== scoringRun.scoring_run_id) {
      setWorkspace((current) => ({ ...current, selectedScoringRunId: scoringRun.scoring_run_id }));
    }
  }, [workspace]);

  async function handleCreateProject(): Promise<void> {
    if (!projectForm.name.trim()) {
      setProjectFeedback({
        tone: 'error',
        title: 'PROJECT_REQUEST_INVALID',
        message: '项目名称不能为空。',
      });
      return;
    }
    setProjectFeedback({
      tone: 'loading',
      title: 'CREATING_PROJECT',
      message: '正在创建项目。',
    });
    try {
      const { data, requestId } = await api.createProject({
        name: projectForm.name.trim(),
        data_level: projectForm.dataLevel,
        deployment_mode: projectForm.deploymentMode,
      });
      setWorkspace((current) => withProject(current, data));
      setSelectedProject(data);
      await refreshProjects();
      setProjectForm((current) => ({
        ...current,
        name: '',
      }));
      setProjectFeedback({
        tone: 'success',
        title: 'PROJECT_CREATED',
        message: `${data.name} (${data.project_id}) 已创建并选中。`,
        requestId,
      });
    } catch (error) {
      setProjectFeedback(describeError(error));
    }
  }

  async function handleLoadProject(): Promise<void> {
    if (!projectForm.projectId.trim()) {
      setProjectFeedback({
        tone: 'error',
        title: 'PROJECT_REQUEST_INVALID',
        message: '请输入项目 ID。',
      });
      return;
    }
    setProjectFeedback({
      tone: 'loading',
      title: 'LOADING_PROJECT',
      message: '正在加载项目。',
    });
    try {
      const { data, requestId } = await api.getProject(projectForm.projectId.trim());
      setWorkspace((current) => withProject(current, data));
      setSelectedProject(data);
      setWorkspace((current) => trimProjectSelections(current, data.project_id));
      await refreshProjects();
      setProjectFeedback({
        tone: 'success',
        title: 'PROJECT_LOADED',
        message: `${data.name} (${data.project_id}) 已加载。`,
        requestId,
      });
    } catch (error) {
      setProjectFeedback(describeError(error));
    }
  }

  async function handleExportProject(): Promise<void> {
    if (!workspace.selectedProjectId) {
      setProjectFeedback({
        tone: 'error',
        title: 'PROJECT_REQUIRED',
        message: '先选择项目，再导出。',
      });
      return;
    }
    setProjectFeedback({
      tone: 'loading',
      title: 'EXPORTING_PROJECT',
      message: '正在导出项目。',
    });
    try {
      // PRIVATE projects need an approval secret; PUBLIC_DEMO projects ignore it.
      const download = await api.exportProject(workspace.selectedProjectId, exportApproval);
      downloadBlob(download.blob, download.filename);
      setProjectFeedback({
        tone: 'success',
        title: 'PROJECT_EXPORTED',
        message: `${download.filename} 已下载，${download.blob.size} 字节，${download.contentType}。`,
        requestId: download.requestId,
      });
    } catch (error) {
      setProjectFeedback(describeError(error));
    }
  }

  async function loadAuditEvents(projectId: string): Promise<void> {
    const { data } = await api.listProjectAuditEvents(projectId);
    setAuditTrail({ projectId, events: data.events });
  }

  async function handleShowAuditEvents(): Promise<void> {
    const projectId = workspace.selectedProjectId ?? auditTrail?.projectId ?? null;
    if (!projectId) {
      setProjectFeedback({
        tone: 'error',
        title: 'PROJECT_REQUIRED',
        message: '先选择项目，再查看审计。',
      });
      return;
    }
    setProjectFeedback({
      tone: 'loading',
      title: 'LOADING_AUDIT_EVENTS',
      message: '正在读取审计记录。',
    });
    try {
      const { data, requestId } = await api.listProjectAuditEvents(projectId);
      setAuditTrail({ projectId, events: data.events });
      setProjectFeedback({
        tone: 'success',
        title: 'AUDIT_EVENTS_LOADED',
        message: `${projectId} 有 ${data.total} 条审计记录。`,
        requestId,
      });
    } catch (error) {
      setProjectFeedback(describeError(error));
    }
  }

  async function handleDeleteProject(): Promise<void> {
    const projectId = workspace.selectedProjectId;
    if (!projectId) {
      setProjectFeedback({
        tone: 'error',
        title: 'PROJECT_REQUIRED',
        message: '先选择项目，再删除。',
      });
      return;
    }
    const confirmed = window.confirm(`确认删除项目 ${projectId}？该操作会清理文档、解析块、表格、任务、评分运行和原件。`);
    if (!confirmed) {
      return;
    }
    setProjectFeedback({
      tone: 'loading',
      title: 'DELETING_PROJECT',
      message: '正在删除项目。',
    });
    try {
      const { data, requestId } = await api.deleteProject(projectId);
      setSelectedProject(null);
      setSelectedDocument(null);
      setParsedDocument(null);
      setCurrentParseTask(null);
      setCurrentOcrTask(null);
      setSearchResult(null);
      setScoringResult(null);
      setDocumentList([]);
      setWorkspace((current) => withoutProject(current, data.project_id));
      await refreshProjects();
      // The delete audit outlives the project, so it is fetched right after the purge.
      await loadAuditEvents(data.project_id);
      setProjectFeedback({
        tone: 'success',
        title: 'PROJECT_DELETED',
        message: `${data.project_id} 已删除，清理 ${data.purged.documents} 个文档、${data.purged.blocks} 个块。`,
        requestId,
      });
    } catch (error) {
      setProjectFeedback(describeError(error));
    }
  }

  async function handleUploadDocument(): Promise<void> {
    if (!workspace.selectedProjectId) {
      setDocumentFeedback({
        tone: 'error',
        title: 'PROJECT_REQUIRED',
        message: '先选择项目，再上传文档。',
      });
      return;
    }
    if (!uploadFile) {
      setDocumentFeedback({
        tone: 'error',
        title: 'FILE_REQUIRED',
        message: '请选择要上传的文件。',
      });
      return;
    }
    setDocumentFeedback({
      tone: 'loading',
      title: 'UPLOADING_DOCUMENT',
      message: '正在上传文档。',
    });
    const requestVersion = invalidateDocumentResult(true);
    try {
      const { data, requestId } = await api.uploadDocument(
        workspace.selectedProjectId,
        uploadFile,
        documentForm.idempotencyKey.trim() || undefined,
      );
      if (!isCurrentDocumentResponse(data.document, data.document.document_id, requestVersion, currentDocumentRequestVersion())) {
        return;
      }
      setWorkspace((current) => withDocument(current, data.document));
      setSelectedDocument(data.document);
      await refreshDocuments(workspace.selectedProjectId);
      setDocumentForm((current) => ({
        ...current,
        documentId: data.document.document_id,
      }));
      setDocumentFeedback({
        tone: 'success',
        title: 'DOCUMENT_UPLOADED',
        message: `${data.document.filename} 已上传。`,
        requestId,
      });
      setUploadFile(null);
    } catch (error) {
      setDocumentFeedback(describeError(error));
    }
  }

  async function handleParseDocument(): Promise<void> {
    if (!workspace.selectedProjectId || !documentForm.documentId.trim()) {
      setDocumentFeedback({
        tone: 'error',
        title: 'DOCUMENT_REQUEST_INVALID',
        message: '先选择项目并输入文档 ID。',
      });
      return;
    }
    const documentId = documentForm.documentId.trim();
    const requestVersion = invalidateDocumentResult(true);
    setDocumentFeedback({
      tone: 'loading',
      title: 'PARSING_DOCUMENT',
      message: '正在解析文档。',
    });
    try {
      const { data, requestId } = await api.parseDocument(
        documentId,
        workspace.selectedProjectId,
        documentForm.idempotencyKey.trim() || undefined,
      );
      if (
        !isCurrentDocumentResponse(
          data.document,
          documentId,
          requestVersion,
          currentDocumentRequestVersion(),
        )
      ) {
        return;
      }
      setWorkspace((current) => withDocument(current, data.document));
      setSelectedDocument(data.document);
      setParsedDocument(
        data.parsed_document && isCurrentParsedDocument(data.parsed_document, data.document)
          ? data.parsed_document
          : null,
      );
      setCurrentParseTask(data.parse_task);
      await refreshDocuments(workspace.selectedProjectId);
      setDocumentFeedback({
        ...describeDocumentParseOutcome(data),
        requestId,
      });
    } catch (error) {
      setDocumentFeedback(describeError(error));
    }
  }

  async function handleFetchBlocks(): Promise<void> {
    if (!workspace.selectedProjectId || !documentForm.documentId.trim()) {
      setDocumentFeedback({
        tone: 'error',
        title: 'DOCUMENT_REQUEST_INVALID',
        message: '先选择项目并输入文档 ID。',
      });
      return;
    }
    const documentId = documentForm.documentId.trim();
    const requestVersion = currentDocumentRequestVersion();
    setDocumentFeedback({
      tone: 'loading',
      title: 'LOADING_BLOCKS',
      message: '正在读取 blocks。',
    });
    try {
      const { data, requestId } = await api.getDocumentBlocks(
        documentId,
        workspace.selectedProjectId,
      );
      if (
        !isCurrentDocumentResponse(
          data.document,
          documentId,
          requestVersion,
          currentDocumentRequestVersion(),
        )
      ) {
        return;
      }
      setSelectedDocument(data.document);
      if (data.document.status === 'parsed') {
        setParsedDocument((current) =>
          current
            ? { ...current, document: data.document, blocks: data.blocks }
            : { document: data.document, blocks: data.blocks, tables: [] },
        );
      } else {
        setParsedDocument(null);
      }
      setDocumentFeedback({
        ...describeDocumentStructureOutcome(data.document, 'blocks', data.blocks.length),
        requestId,
      });
    } catch (error) {
      setDocumentFeedback(describeError(error));
    }
  }

  async function handleFetchTables(): Promise<void> {
    if (!workspace.selectedProjectId || !documentForm.documentId.trim()) {
      setDocumentFeedback({
        tone: 'error',
        title: 'DOCUMENT_REQUEST_INVALID',
        message: '先选择项目并输入文档 ID。',
      });
      return;
    }
    const documentId = documentForm.documentId.trim();
    const requestVersion = currentDocumentRequestVersion();
    setDocumentFeedback({
      tone: 'loading',
      title: 'LOADING_TABLES',
      message: '正在读取 tables。',
    });
    try {
      const { data, requestId } = await api.getDocumentTables(
        documentId,
        workspace.selectedProjectId,
      );
      if (
        !isCurrentDocumentResponse(
          data.document,
          documentId,
          requestVersion,
          currentDocumentRequestVersion(),
        )
      ) {
        return;
      }
      setSelectedDocument(data.document);
      if (data.document.status === 'parsed') {
        setParsedDocument((current) =>
          current
            ? { ...current, document: data.document, tables: data.tables }
            : { document: data.document, blocks: [], tables: data.tables },
        );
      } else {
        setParsedDocument(null);
      }
      setDocumentFeedback({
        ...describeDocumentStructureOutcome(data.document, 'tables', data.tables.length),
        requestId,
      });
    } catch (error) {
      setDocumentFeedback(describeError(error));
    }
  }

  async function handleDeleteDocument(): Promise<void> {
    if (!workspace.selectedProjectId || !documentForm.documentId.trim()) {
      setDocumentFeedback({
        tone: 'error',
        title: 'DOCUMENT_REQUEST_INVALID',
        message: '先选择项目并输入文档 ID。',
      });
      return;
    }
    const confirmed = window.confirm(`确认删除文档 ${documentForm.documentId.trim()}？该操作会清理解析块、表格、任务和评分关联。`);
    if (!confirmed) {
      return;
    }
    setDocumentFeedback({
      tone: 'loading',
      title: 'DELETING_DOCUMENT',
      message: '正在删除文档。',
    });
    try {
      const { data, requestId } = await api.deleteDocument(
        documentForm.documentId.trim(),
        workspace.selectedProjectId,
      );
      setParsedDocument(null);
      setCurrentParseTask(null);
      setCurrentOcrTask(null);
      setSelectedDocument(null);
      setWorkspace((current) => withoutDocument(current, current.selectedProjectId, data.document_id));
      await refreshDocuments(workspace.selectedProjectId);
      setDocumentFeedback({
        tone: 'success',
        title: 'DOCUMENT_DELETED',
        message: `${data.document_id} 已删除。`,
        requestId,
      });
    } catch (error) {
      setDocumentFeedback(describeError(error));
    }
  }

  async function handleCreateOcrTask(): Promise<void> {
    if (!workspace.selectedProjectId || !documentForm.documentId.trim()) {
      setOcrFeedback({
        tone: 'error',
        title: 'DOCUMENT_REQUIRED',
        message: '先选择项目并输入文档 ID。',
      });
      return;
    }
    setOcrFeedback({
      tone: 'loading',
      title: 'CREATING_OCR_TASK',
      message: '正在创建 OCR 任务。',
    });
    const documentId = documentForm.documentId.trim();
    const requestVersion = invalidateDocumentResult(false);
    try {
      const { data, requestId } = await api.createOcrTask(
        documentId,
        workspace.selectedProjectId,
        ocrForm.idempotencyKey.trim() || undefined,
      );
      if (
        !isCurrentDocumentResponse(
          data.document,
          documentId,
          requestVersion,
          currentDocumentRequestVersion(),
        )
      ) {
        return;
      }
      if (data.document) {
        setWorkspace((current) => withDocument(current, data.document as DocumentRecord));
        setSelectedDocument(data.document);
      }
      if (data.parse_task) {
        setCurrentParseTask(data.parse_task);
      }
      setWorkspace((current) => withOcrTask(current, data.ocr_task));
      setCurrentOcrTask(data.ocr_task);
      await refreshDocuments(workspace.selectedProjectId);
      setDocumentForm((current) => ({
        ...current,
        documentId: data.ocr_task.document_id,
      }));
      setOcrForm((current) => ({
        ...current,
        taskId: data.ocr_task.task_id,
      }));
      setParsedDocument(null);
      setOcrFeedback({
        tone: 'success',
        title: 'OCR_TASK_CREATED',
        message: `OCR 任务 ${data.ocr_task.task_id} 已创建。`,
        requestId,
      });
    } catch (error) {
      setOcrFeedback(describeError(error));
    }
  }

  async function handleLoadOcrTask(): Promise<void> {
    if (!workspace.selectedProjectId || !ocrForm.taskId.trim()) {
      setOcrFeedback({
        tone: 'error',
        title: 'OCR_TASK_REQUIRED',
        message: '先输入 OCR task ID。',
      });
      return;
    }
    setOcrFeedback({
      tone: 'loading',
      title: 'LOADING_OCR_TASK',
      message: '正在读取 OCR 任务。',
    });
    const requestVersion = invalidateDocumentResult(false);
    try {
      const { data, requestId } = await api.getOcrTask(ocrForm.taskId.trim(), workspace.selectedProjectId);
      if (
        !isCurrentDocumentResponse(
          data.document,
          data.ocr_task.document_id,
          requestVersion,
          currentDocumentRequestVersion(),
        )
      ) {
        return;
      }
      setCurrentOcrTask(data.ocr_task);
      setSelectedDocument(data.document);
      setCurrentParseTask(data.parse_task ?? null);
      setParsedDocument(
        data.parsed_document && isCurrentParsedDocument(data.parsed_document, data.document)
          ? data.parsed_document
          : null,
      );
      setWorkspace((current) => withOcrTask(current, data.ocr_task));
      await refreshDocuments(workspace.selectedProjectId);
      setOcrFeedback({
        tone: 'success',
        title: 'OCR_TASK_LOADED',
        message: `任务 ${data.ocr_task.task_id} 已加载。`,
        requestId,
      });
    } catch (error) {
      setOcrFeedback(describeError(error));
    }
  }

  async function handleStartOcrTask(): Promise<void> {
    if (!workspace.selectedProjectId || !ocrForm.taskId.trim()) {
      setOcrFeedback({
        tone: 'error',
        title: 'OCR_TASK_REQUIRED',
        message: '先输入 OCR task ID。',
      });
      return;
    }
    setOcrFeedback({
      tone: 'loading',
      title: 'STARTING_OCR_TASK',
      message: '正在启动 OCR 任务。',
    });
    const requestVersion = invalidateDocumentResult(false);
    try {
      const { data, requestId } = await api.startOcrTask(ocrForm.taskId.trim(), workspace.selectedProjectId);
      if (
        !isCurrentDocumentResponse(
          data.document,
          data.ocr_task.document_id,
          requestVersion,
          currentDocumentRequestVersion(),
        )
      ) {
        return;
      }
      setCurrentOcrTask(data.ocr_task);
      setSelectedDocument(data.document);
      setCurrentParseTask(data.parse_task ?? null);
      setParsedDocument(null);
      setWorkspace((current) => withOcrTask(current, data.ocr_task));
      await refreshDocuments(workspace.selectedProjectId);
      setOcrFeedback({
        tone: 'success',
        title: 'OCR_TASK_RUNNING',
        message: `任务 ${data.ocr_task.task_id} 已进入 running。`,
        requestId,
      });
    } catch (error) {
      setOcrFeedback(describeError(error));
    }
  }

  async function handleCompleteOcrTask(): Promise<void> {
    if (!workspace.selectedProjectId || !ocrForm.taskId.trim()) {
      setOcrFeedback({
        tone: 'error',
        title: 'OCR_TASK_REQUIRED',
        message: '先输入 OCR task ID。',
      });
      return;
    }
    let pages: OcrPageInput[];
    try {
      pages = parseOcrPages(ocrForm.pagesText);
    } catch (error) {
      setOcrFeedback(describeError(error));
      return;
    }
    setOcrFeedback({
      tone: 'loading',
      title: 'COMPLETING_OCR_TASK',
      message: '正在提交 OCR 结果。',
    });
    const requestVersion = invalidateDocumentResult(false);
    try {
      const { data, requestId } = await api.completeOcrTask(
        ocrForm.taskId.trim(),
        pages,
        workspace.selectedProjectId,
      );
      if (
        !isCurrentDocumentResponse(
          data.document,
          currentOcrTask?.document_id ?? documentForm.documentId.trim(),
          requestVersion,
          currentDocumentRequestVersion(),
        )
      ) {
        return;
      }
      setCurrentOcrTask(data.ocr_task);
      if (data.document) {
        setSelectedDocument(data.document);
      }
      setCurrentParseTask(data.parse_task ?? null);
      const parsedResult =
        data.parsed_document && isCurrentParsedDocument(data.parsed_document, data.document)
          ? data.parsed_document
          : null;
      setParsedDocument(parsedResult);
      setWorkspace((current) => withOcrTask(current, data.ocr_task));
      await refreshDocuments(workspace.selectedProjectId);
      if (parsedResult) {
        setRequirementFeedback({
          tone: 'loading',
          title: 'EXTRACTING_REQUIREMENTS',
          message: `正在使用文档 ${parsedResult.document.document_id} 的 ${parsedResult.blocks.length} 个 blocks 执行需求抽取。`,
        });
        try {
          const {
            data: requirementData,
            requestId: requirementRequestId,
          } = await api.createRequirementRun(
            workspace.selectedProjectId,
            { document_id: parsedResult.document.document_id },
            `ocr-${data.ocr_task.task_id}-requirements`,
          );
          if (
            requestVersion !== currentDocumentRequestVersion() ||
            activeDocumentIdRef.current !== parsedResult.document.document_id
          ) {
            return;
          }
          const requirementRun = requirementData.requirement_run;
          if (!requirementRun || requirementRun.document_id !== parsedResult.document.document_id) {
            throw new Error('需求抽取响应未返回当前文档的 requirement run');
          }
          setLatestRequirementRun(requirementRun);
          setRequirementsRefreshToken((current) => current + 1);
          const requirementCount = requirementData.result.requirements.length;
          setRequirementFeedback({
            tone: requirementCount > 0 ? 'success' : 'warning',
            title: requirementCount > 0 ? 'REQUIREMENTS_EXTRACTED' : 'NO_REQUIREMENTS_EXTRACTED',
            message: `${requirementRun.run_id} 已完成，后端从当前文档 blocks 生成 ${requirementCount} 个需求项。`,
            requestId: requirementRequestId,
          });
        } catch (error) {
          setRequirementFeedback(describeError(error));
        }
      } else {
        setRequirementFeedback({
          tone: 'warning',
          title: 'REQUIREMENT_EXTRACTION_SKIPPED',
          message: 'OCR 完成响应没有返回当前文档的 parsed blocks，未执行需求抽取。',
          requestId,
        });
      }
      setOcrFeedback({
        tone: 'success',
        title: data.parsed_document ? 'OCR_TASK_REPARSED' : 'OCR_TASK_COMPLETED',
        message: data.parsed_document
          ? `任务 ${data.ocr_task.task_id} 已完成，文档已重新解析，得到 ${data.parsed_document.blocks.length} 个块。`
          : `任务 ${data.ocr_task.task_id} 已完成，等待解析刷新。`,
        requestId,
      });
    } catch (error) {
      setOcrFeedback(describeError(error));
    }
  }

  async function handleFailOcrTask(): Promise<void> {
    if (!workspace.selectedProjectId || !ocrForm.taskId.trim()) {
      setOcrFeedback({
        tone: 'error',
        title: 'OCR_TASK_REQUIRED',
        message: '先输入 OCR task ID。',
      });
      return;
    }
    setOcrFeedback({
      tone: 'loading',
      title: 'FAILING_OCR_TASK',
      message: '正在标记失败。',
    });
    const requestVersion = invalidateDocumentResult(false);
    try {
      const { data, requestId } = await api.failOcrTask(
        ocrForm.taskId.trim(),
        {
          error_code: ocrForm.failCode.trim(),
          error_message: ocrForm.failMessage.trim(),
          retryable: true,
        },
        workspace.selectedProjectId,
      );
      if (
        !isCurrentDocumentResponse(
          data.document,
          data.ocr_task.document_id,
          requestVersion,
          currentDocumentRequestVersion(),
        )
      ) {
        return;
      }
      setCurrentOcrTask(data.ocr_task);
      setSelectedDocument(data.document);
      setCurrentParseTask(data.parse_task ?? null);
      setParsedDocument(null);
      setWorkspace((current) => withOcrTask(current, data.ocr_task));
      await refreshDocuments(workspace.selectedProjectId);
      setOcrFeedback({
        tone: 'success',
        title: 'OCR_TASK_FAILED',
        message: `任务 ${data.ocr_task.task_id} 已失败标记。`,
        requestId,
      });
    } catch (error) {
      setOcrFeedback(describeError(error));
    }
  }

  async function handleRetryOcrTask(): Promise<void> {
    if (!workspace.selectedProjectId || !ocrForm.taskId.trim()) {
      setOcrFeedback({
        tone: 'error',
        title: 'OCR_TASK_REQUIRED',
        message: '先输入 OCR task ID。',
      });
      return;
    }
    setOcrFeedback({
      tone: 'loading',
      title: 'RETRYING_OCR_TASK',
      message: '正在重试 OCR 任务。',
    });
    const requestVersion = invalidateDocumentResult(false);
    try {
      const { data, requestId } = await api.retryOcrTask(ocrForm.taskId.trim(), workspace.selectedProjectId);
      if (
        !isCurrentDocumentResponse(
          data.document,
          data.ocr_task.document_id,
          requestVersion,
          currentDocumentRequestVersion(),
        )
      ) {
        return;
      }
      setCurrentOcrTask(data.ocr_task);
      setSelectedDocument(data.document);
      setCurrentParseTask(data.parse_task ?? null);
      setParsedDocument(null);
      setWorkspace((current) => withOcrTask(current, data.ocr_task));
      await refreshDocuments(workspace.selectedProjectId);
      setOcrFeedback({
        tone: 'success',
        title: 'OCR_TASK_RETRIED',
        message: `任务 ${data.ocr_task.task_id} 已回到 pending。`,
        requestId,
      });
    } catch (error) {
      setOcrFeedback(describeError(error));
    }
  }

  async function handleSearch(): Promise<void> {
    if (!workspace.selectedProjectId) {
      setSearchFeedback({
        tone: 'error',
        title: 'PROJECT_REQUIRED',
        message: '先选择项目再检索。',
      });
      return;
    }
    if (!searchForm.query.trim()) {
      setSearchFeedback({
        tone: 'error',
        title: 'QUERY_REQUIRED',
        message: '请输入检索词。',
      });
      return;
    }
    setSearchFeedback({
      tone: 'loading',
      title: 'SEARCHING',
      message: '正在检索候选。',
    });
    try {
      const { data, requestId } = await api.searchProject(workspace.selectedProjectId, {
        query: searchForm.query.trim(),
        top_k: searchForm.topK,
      });
      setSearchResult(data);
      setSearchFeedback({
        tone: 'success',
        title: 'SEARCH_COMPLETE',
        message: `${data.total_candidates} 个候选。`,
        requestId,
      });
    } catch (error) {
      setSearchFeedback(describeError(error));
    }
  }

  async function handleCreateScoringRun(): Promise<void> {
    if (!workspace.selectedProjectId) {
      setScoringFeedback({
        tone: 'error',
        title: 'PROJECT_REQUIRED',
        message: '先选择项目再创建评分运行。',
      });
      return;
    }
    if (!scoringForm.requirementRunId.trim()) {
      setScoringFeedback({
        tone: 'error',
        title: 'REQUIREMENT_RUN_REQUIRED',
        message: '请输入 requirement_run_id。',
      });
      return;
    }
    setScoringFeedback({
      tone: 'loading',
      title: 'CREATING_SCORING_RUN',
      message: '正在创建评分运行。',
    });
    try {
      const { data, requestId } = await api.createScoringRun(
        workspace.selectedProjectId,
        {
          requirement_run_id: scoringForm.requirementRunId.trim(),
          model_name: scoringForm.modelName.trim(),
          prompt_version: scoringForm.promptVersion.trim(),
          timeout_seconds: scoringForm.timeoutSeconds,
          max_retries: scoringForm.maxRetries,
        },
        scoringForm.idempotencyKey.trim() || undefined,
      );
      setScoringResult(data);
      setWorkspace((current) => withScoringRun(current, data));
      setScoringFeedback({
        tone: 'success',
        title: 'SCORING_RUN_READY',
        message: `评分运行 ${data.scoring_run_id} 已完成。`,
        requestId,
      });
    } catch (error) {
      setScoringFeedback(describeError(error));
    }
  }

  async function handleLoadScoringRun(): Promise<void> {
    if (!workspace.selectedProjectId || !scoringForm.runId.trim()) {
      setScoringFeedback({
        tone: 'error',
        title: 'SCORING_RUN_REQUIRED',
        message: '请输入评分运行 ID。',
      });
      return;
    }
    setScoringFeedback({
      tone: 'loading',
      title: 'LOADING_SCORING_RUN',
      message: '正在加载评分运行。',
    });
    try {
      const { data, requestId } = await api.getScoringRun(
        scoringForm.runId.trim(),
        workspace.selectedProjectId,
      );
      setScoringResult(data);
      setWorkspace((current) => withScoringRun(current, data));
      setScoringFeedback({
        tone: 'success',
        title: 'SCORING_RUN_LOADED',
        message: `评分运行 ${data.scoring_run_id} 已加载。`,
        requestId,
      });
    } catch (error) {
      setScoringFeedback(describeError(error));
    }
  }

  const apiBase = resolveApiBase();

  return (
    <div className="app-shell">
      <header className="app-header">
        <div>
          <p className="eyebrow">标书 Agent</p>
          <h1>桌面工作台</h1>
          <p className="lede">
            面向项目、文档、OCR、检索和评分的内部操作台。默认通过 Vite 代理访问后端接口，不暴露正文或原始 traceback。
          </p>
        </div>
        <div className="header-meta">
          <div className="meta-chip">
            <Database size={16} />
            <span>{apiBase || 'proxy /v1 → 127.0.0.1:8000'}</span>
          </div>
          <div className="meta-chip">
            {system.loading ? <Loader2 size={16} className="spin" /> : <Activity size={16} />}
            <span>{system.loading ? '检查系统状态' : system.error ? '系统状态异常' : '系统状态正常'}</span>
          </div>
          <div className="meta-chip">
            <FolderOpen size={16} />
            <span>{selectedProject ? `${selectedProject.name} · ${selectedProject.project_id}` : '未选择项目'}</span>
          </div>
        </div>
      </header>

      <WorkflowOverview />

      <main className="workflow-board">
        <WorkflowStage
          step="01"
          title="准备输入"
          description="先建立项目，再加载文档，保证后续 OCR、检索和分析都在同一个上下文里。"
          bodyClass="two"
        >
          <section className="panel panel-project">
            <SectionHeading icon={<FolderOpen size={16} />} title="项目" subtitle="创建、加载和后端项目列表" />
            <StatusBanner feedback={projectFeedback} />

            <div className="stack">
              <div className="field-grid">
                <Field label="项目名称">
                  <input
                    value={projectForm.name}
                    onChange={(event) => setProjectForm((current) => ({ ...current, name: event.target.value }))}
                    placeholder="例如：2026 年度设备采购标书"
                  />
                </Field>
                <Field label="数据等级">
                  <select
                    value={projectForm.dataLevel}
                    onChange={(event) =>
                      setProjectForm((current) => ({ ...current, dataLevel: event.target.value as DataLevel }))
                    }
                  >
                    <option value="PUBLIC">PUBLIC</option>
                    <option value="INTERNAL">INTERNAL</option>
                  </select>
                </Field>
                <Field label="部署模式">
                  <select
                    value={projectForm.deploymentMode}
                    onChange={(event) =>
                      setProjectForm((current) => ({
                        ...current,
                        deploymentMode: event.target.value as DeploymentMode,
                      }))
                    }
                  >
                    <option value="PUBLIC_DEMO">PUBLIC_DEMO</option>
                    <option value="PRIVATE">PRIVATE</option>
                  </select>
                </Field>
              </div>
              <div className="button-row wrap">
                <Button icon={<CloudUpload size={16} />} onClick={handleCreateProject}>
                  创建项目
                </Button>
                <Button variant="secondary" icon={<FolderOpen size={16} />} onClick={handleLoadProject}>
                  加载项目
                </Button>
                <Button variant="secondary" icon={<Download size={16} />} onClick={handleExportProject}>
                  导出项目
                </Button>
                <Button variant="danger" icon={<Trash2 size={16} />} onClick={handleDeleteProject}>
                  删除项目
                </Button>
                <Button
                  variant="secondary"
                  icon={<ScrollText size={16} />}
                  onClick={handleShowAuditEvents}
                >
                  查看审计
                </Button>
              </div>
              <Field label="项目 ID">
                <input
                  value={projectForm.projectId}
                  onChange={(event) => setProjectForm((current) => ({ ...current, projectId: event.target.value }))}
                  placeholder="输入已有 project_id"
                />
              </Field>
              <Field label="导出审批口令（PRIVATE 项目必填）">
                <input
                  type="password"
                  value={exportApproval}
                  onChange={(event) => setExportApproval(event.target.value)}
                  placeholder="由部署方配置的导出审批口令"
                />
              </Field>
              {auditTrail !== null ? (
                <div className="recent-list">
                  {auditTrail.events.length === 0 ? (
                    <EmptyState title="没有审计记录" description={`${auditTrail.projectId} 暂无导出或删除记录。`}>
                      <ScrollText size={18} />
                    </EmptyState>
                  ) : (
                    auditTrail.events.map((event) => (
                      // Audit entries are read-only, so they are plain rows rather than the
                      // clickable RecentItem used for selectable resources.
                      <div className="recent-item" key={event.event_id}>
                        <div className="recent-item-main">
                          <strong>{`${event.action} · ${event.result}`}</strong>
                          <span>
                            {`${event.actor} · ${event.deployment_mode} · ${event.created_at}${
                              event.archived ? ' · 已归档' : ''
                            }`}
                          </span>
                        </div>
                        <div className="recent-item-tail">
                          <span className="mono">{event.request_id}</span>
                        </div>
                      </div>
                    ))
                  )}
                </div>
              ) : null}
              <div className="recent-list">
                {projectList.length === 0 ? (
                  <EmptyState title="没有项目" description="先创建一个项目，或手动输入项目 ID 加载。">
                    <ShieldAlert size={18} />
                  </EmptyState>
                ) : (
                  projectList.map((project) => (
                    <RecentItem
                      key={project.project_id}
                      active={project.project_id === workspace.selectedProjectId}
                      primary={project.name}
                      secondary={`${project.data_level} · ${project.deployment_mode} · ${project.status}`}
                      onClick={() => {
                        setWorkspace((current) => trimProjectSelections(current, project.project_id));
                        setSelectedProject(project);
                      }}
                    >
                      <span className="mono">{project.project_id}</span>
                    </RecentItem>
                  ))
                )}
              </div>
            </div>
          </section>

          <section className="panel panel-document">
            <SectionHeading icon={<FileSearch size={16} />} title="文档" subtitle="上传、解析、读取 blocks/tables、删除" />
            <StatusBanner feedback={documentFeedback} />
            <div className="stack">
              <div className="field-grid document-grid">
                <Field label="文档 ID">
                  <input
                    value={documentForm.documentId}
                    onChange={(event) =>
                      setDocumentForm((current) => ({ ...current, documentId: event.target.value }))
                    }
                    placeholder="上传后自动回填，或手动输入已有 document_id"
                  />
                </Field>
                <Field label="幂等键">
                  <input
                    value={documentForm.idempotencyKey}
                    onChange={(event) =>
                      setDocumentForm((current) => ({ ...current, idempotencyKey: event.target.value }))
                    }
                    placeholder="可选"
                  />
                </Field>
              </div>
              <div className="upload-row">
                <input
                  className="file-input"
                  type="file"
                  onChange={(event) => setUploadFile(event.target.files?.[0] ?? null)}
                />
                <Button icon={<Upload size={16} />} onClick={handleUploadDocument} disabled={!workspace.selectedProjectId}>
                  上传
                </Button>
              </div>
              <div className="button-row wrap">
                <Button icon={<Wrench size={16} />} onClick={handleParseDocument} disabled={!workspace.selectedProjectId}>
                  解析文档
                </Button>
                <Button variant="secondary" icon={<ChevronRight size={16} />} onClick={handleFetchBlocks} disabled={!workspace.selectedProjectId}>
                  读 blocks
                </Button>
                <Button variant="secondary" icon={<ChevronRight size={16} />} onClick={handleFetchTables} disabled={!workspace.selectedProjectId}>
                  读 tables
                </Button>
                <Button variant="danger" icon={<Trash2 size={16} />} onClick={handleDeleteDocument} disabled={!workspace.selectedProjectId}>
                  删除文档
                </Button>
              </div>

              <div className="recent-list">
                {documentList.length > 0 ? (
                  documentList.map((document) => (
                    <RecentItem
                      key={document.document_id}
                      active={document.document_id === workspace.selectedDocumentId}
                      primary={document.filename}
                      secondary={`${document.status} · ${document.page_count} 页`}
                      onClick={() => {
                        invalidateDocumentResult(true);
                        setWorkspace((current) => ({
                          ...current,
                          selectedProjectId: document.project_id,
                          selectedDocumentId: document.document_id,
                        }));
                        setSelectedDocument(document);
                        setDocumentForm((current) => ({ ...current, documentId: document.document_id }));
                      }}
                    >
                      <span className="mono">{document.document_id}</span>
                    </RecentItem>
                  ))
                ) : (
                  <MutedText>当前项目没有最近文档。</MutedText>
                )}
              </div>

              <div className="section-block">
                <Subheading icon={<AlertCircle size={16} />} title="当前文档状态" />
                {selectedDocument ? (
                  <KeyValueGrid
                    items={[
                      ['文件名', selectedDocument.filename],
                      ['状态', selectedDocument.status],
                      ['页数', String(selectedDocument.page_count)],
                      ['大小', formatBytes(selectedDocument.size_bytes)],
                      ['类型', `${selectedDocument.file_type} / ${selectedDocument.mime_type}`],
                      ['解析器', `${selectedDocument.parser_name ?? '-'} · ${selectedDocument.parser_version ?? '-'}`],
                      ['校验', selectedDocument.checksum],
                    ]}
                  />
                ) : (
                  <EmptyState title="没有文档" description="先上传文档，或输入已有 document_id 后进行解析。">
                    <CloudUpload size={18} />
                  </EmptyState>
                )}
              </div>

              <div className="section-block">
                <Subheading icon={<Loader2 size={16} />} title="解析任务" />
                {currentParseTask ? (
                  <>
                    <KeyValueGrid
                      items={[
                        ['任务 ID', currentParseTask.task_id],
                        ['状态', currentParseTask.status],
                        ['错误类型', currentParseTask.error_type ?? '-'],
                        ['错误信息', currentParseTask.error_message ?? '-'],
                      ]}
                    />
                    {parsePanelNote ? (
                      <MutedText>{parsePanelNote}</MutedText>
                    ) : null}
                    {currentParsedDocument ? (
                      <div className="parsed-layout">
                        <div>
                          <p className="mini-label">Blocks</p>
                          <div className="block-list">
                            {currentParsedDocument.blocks.length === 0 ? (
                              <MutedText>没有 blocks。</MutedText>
                            ) : (
                              currentParsedDocument.blocks.map((block) => (
                                <BlockRow key={block.block_id} block={block} />
                              ))
                            )}
                          </div>
                        </div>
                        <div>
                          <p className="mini-label">Tables</p>
                          <div className="block-list">
                            {currentParsedDocument.tables.length === 0 ? (
                              <MutedText>没有 tables。</MutedText>
                            ) : (
                              currentParsedDocument.tables.map((table) => <TableRow key={table.table_id} table={table} />)
                            )}
                          </div>
                        </div>
                      </div>
                    ) : null}
                  </>
                ) : (
                  <EmptyState title="没有解析任务" description="点击“解析文档”后会显示任务状态。">
                    <Loader2 size={18} />
                  </EmptyState>
                )}
              </div>
            </div>
          </section>
        </WorkflowStage>

        <WorkflowStage
          step="02"
          title="提取与检索"
          description="OCR 任务负责把文档变成可追踪结构，检索区用于按项目快速找出证据上下文。"
          bodyClass="two"
        >
          <section className="panel panel-ocr">
            <SectionHeading icon={<RefreshCw size={16} />} title="OCR" subtitle="创建、开始、完成、失败和重试" />
            <StatusBanner feedback={ocrFeedback} />
            <div className="stack">
              <div className="field-grid">
                <Field label="OCR task ID">
                  <input
                    value={ocrForm.taskId}
                    onChange={(event) => setOcrForm((current) => ({ ...current, taskId: event.target.value }))}
                    placeholder="输入 task_id"
                  />
                </Field>
                <Field label="幂等键">
                  <input
                    value={ocrForm.idempotencyKey}
                    onChange={(event) => setOcrForm((current) => ({ ...current, idempotencyKey: event.target.value }))}
                    placeholder="可选"
                  />
                </Field>
              </div>
              <Field label="失败信息">
                <div className="field-grid fail-grid">
                  <input
                    value={ocrForm.failCode}
                    onChange={(event) => setOcrForm((current) => ({ ...current, failCode: event.target.value }))}
                    placeholder="error_code"
                  />
                  <input
                    value={ocrForm.failMessage}
                    onChange={(event) => setOcrForm((current) => ({ ...current, failMessage: event.target.value }))}
                    placeholder="error_message"
                  />
                </div>
              </Field>
              <Field label="完成页内容">
                <textarea
                  rows={5}
                  value={ocrForm.pagesText}
                  onChange={(event) => setOcrForm((current) => ({ ...current, pagesText: event.target.value }))}
                  placeholder="1|第一页 OCR 文本"
                />
              </Field>
              <div className="button-row wrap">
                <Button icon={<CloudUpload size={16} />} onClick={handleCreateOcrTask} disabled={!workspace.selectedProjectId}>
                  创建 OCR 任务
                </Button>
                <Button variant="secondary" icon={<Activity size={16} />} onClick={handleLoadOcrTask} disabled={!workspace.selectedProjectId}>
                  加载任务
                </Button>
                <Button variant="secondary" icon={<ArrowRight size={16} />} onClick={handleStartOcrTask} disabled={!workspace.selectedProjectId}>
                  开始
                </Button>
                <Button variant="secondary" icon={<CheckCircle2 size={16} />} onClick={handleCompleteOcrTask} disabled={!workspace.selectedProjectId}>
                  完成
                </Button>
                <Button variant="secondary" icon={<CircleAlert size={16} />} onClick={handleFailOcrTask} disabled={!workspace.selectedProjectId}>
                  失败
                </Button>
                <Button variant="secondary" icon={<RefreshCw size={16} />} onClick={handleRetryOcrTask} disabled={!workspace.selectedProjectId}>
                  重试
                </Button>
              </div>

              <div className="section-block">
                <Subheading icon={<Wrench size={16} />} title="当前 OCR 任务" />
                {currentOcrTask ? (
                  <>
                    <KeyValueGrid
                      items={[
                        ['任务 ID', currentOcrTask.task_id],
                        ['状态', currentOcrTask.status],
                        ['来源 parse task', currentOcrTask.source_parse_task_id],
                        ['错误码', currentOcrTask.error_code ?? '-'],
                        ['错误信息', currentOcrTask.error_message ?? '-'],
                        ['提供方', `${currentOcrTask.provider_name ?? '-'} · ${currentOcrTask.provider_version ?? '-'}`],
                        ['尝试次数', String(currentOcrTask.attempt_count)],
                      ]}
                    />
                    {currentOcrTask.result_json ? (
                      <pre className="json-block">{JSON.stringify(currentOcrTask.result_json, null, 2)}</pre>
                    ) : null}
                  </>
                ) : (
                  <EmptyState title="没有 OCR 任务" description="先通过“创建 OCR 任务”进入任务流程。">
                    <RefreshCw size={18} />
                  </EmptyState>
                )}
              </div>

              <div className="recent-list">
                {recentOcrTasks.length > 0 ? (
                  recentOcrTasks.map((task) => (
                    <RecentItem
                      key={task.task_id}
                      active={task.task_id === workspace.selectedOcrTaskId}
                      primary={`${task.task_id} · ${task.status}`}
                      secondary={`${task.document_id} · ${task.retryable ? 'retryable' : 'fixed'}`}
                      onClick={() => {
                        setWorkspace((current) => ({ ...current, selectedOcrTaskId: task.task_id, selectedDocumentId: task.document_id }));
                        setCurrentOcrTask(task);
                        setOcrForm((current) => ({ ...current, taskId: task.task_id }));
                      }}
                    >
                      <span className="mono">{task.project_id}</span>
                    </RecentItem>
                  ))
                ) : (
                  <MutedText>当前项目还没有 OCR 任务。</MutedText>
                )}
              </div>
            </div>
          </section>

          <section className="panel panel-search">
            <SectionHeading icon={<Search size={16} />} title="检索" subtitle="项目级关键词检索，保留证据上下文" />
            <StatusBanner feedback={searchFeedback} />
            <div className="stack">
              <div className="field-grid search-grid">
                <Field label="检索词">
                  <input
                    value={searchForm.query}
                    onChange={(event) => setSearchForm((current) => ({ ...current, query: event.target.value }))}
                    placeholder="例如：评分办法"
                  />
                </Field>
                <Field label="Top K">
                  <input
                    type="number"
                    min={1}
                    max={50}
                    value={searchForm.topK}
                    onChange={(event) => setSearchForm((current) => ({ ...current, topK: Number(event.target.value) }))}
                  />
                </Field>
              </div>
              <div className="button-row">
                <Button icon={<Search size={16} />} onClick={handleSearch} disabled={!workspace.selectedProjectId}>
                  检索
                </Button>
              </div>
              <div className="section-block">
                {searchResult ? (
                  <>
                    <KeyValueGrid
                      items={[
                        ['查询', searchResult.query.query_text],
                        ['项目', searchResult.query.project_id],
                        ['候选数', String(searchResult.total_candidates)],
                        ['Top K', String(searchResult.query.top_k)],
                      ]}
                    />
                    <div className="candidate-list">
                      {searchResult.candidates.length === 0 ? (
                        <EmptyState title="没有候选" description="当前查询没有命中已解析 blocks。">
                          <MinusCircle size={18} />
                        </EmptyState>
                      ) : (
                        searchResult.candidates.map((candidate) => (
                          <CandidateRow key={`${candidate.document_id}-${candidate.block_id}`} candidate={candidate} />
                        ))
                      )}
                    </div>
                  </>
                ) : (
                  <EmptyState title="没有检索结果" description="运行一次检索后，候选和证据上下文会显示在这里。">
                    <Search size={18} />
                  </EmptyState>
                )}
              </div>
            </div>
          </section>
        </WorkflowStage>

        <WorkflowStage
          step="03"
          title="执行分析"
          description="响应矩阵先生成，再校验，再结合评分结果一起查看，主操作和结果区分开。"
          primary
          bodyClass="one"
        >
          <RequirementMatrixPanel
            projectId={workspace.selectedProjectId}
            refreshToken={requirementsRefreshToken}
            requirementRun={latestRequirementRun}
            requirementFeedback={requirementFeedback}
          />

          <section className="panel panel-scoring">
            <SectionHeading icon={<ShieldAlert size={16} />} title="评分" subtitle="创建和查询评分运行，展示状态、分数、证据和失败原因" />
            <StatusBanner feedback={scoringFeedback} />
            <div className="stack">
              <div className="field-grid scoring-grid">
                <Field label="run ID">
                  <input
                    value={scoringForm.runId}
                    onChange={(event) => setScoringForm((current) => ({ ...current, runId: event.target.value }))}
                    placeholder="已有评分运行时输入"
                  />
                </Field>
                <Field label="requirement_run_id">
                  <input
                    value={scoringForm.requirementRunId}
                    onChange={(event) =>
                      setScoringForm((current) => ({ ...current, requirementRunId: event.target.value }))
                    }
                    placeholder="必填"
                  />
                </Field>
                <Field label="model_name">
                  <input
                    value={scoringForm.modelName}
                    onChange={(event) => setScoringForm((current) => ({ ...current, modelName: event.target.value }))}
                  />
                </Field>
                <Field label="prompt_version">
                  <input
                    value={scoringForm.promptVersion}
                    onChange={(event) =>
                      setScoringForm((current) => ({ ...current, promptVersion: event.target.value }))
                    }
                  />
                </Field>
                <Field label="timeout_seconds">
                  <input
                    type="number"
                    min={1}
                    max={120}
                    value={scoringForm.timeoutSeconds}
                    onChange={(event) =>
                      setScoringForm((current) => ({ ...current, timeoutSeconds: Number(event.target.value) }))
                    }
                  />
                </Field>
                <Field label="max_retries">
                  <input
                    type="number"
                    min={0}
                    max={5}
                    value={scoringForm.maxRetries}
                    onChange={(event) => setScoringForm((current) => ({ ...current, maxRetries: Number(event.target.value) }))}
                  />
                </Field>
                <Field label="幂等键">
                  <input
                    value={scoringForm.idempotencyKey}
                    onChange={(event) =>
                      setScoringForm((current) => ({ ...current, idempotencyKey: event.target.value }))
                    }
                    placeholder="可选"
                  />
                </Field>
              </div>
              <div className="button-row wrap">
                <Button icon={<ShieldAlert size={16} />} onClick={handleCreateScoringRun} disabled={!workspace.selectedProjectId}>
                  创建评分运行
                </Button>
                <Button variant="secondary" icon={<Activity size={16} />} onClick={handleLoadScoringRun} disabled={!workspace.selectedProjectId}>
                  加载评分运行
                </Button>
              </div>
              <div className="section-block">
                <Subheading icon={<CheckCircle2 size={16} />} title="当前评分运行" />
                {scoringResult ? (
                  <>
                    <KeyValueGrid
                      items={[
                        ['run ID', scoringResult.scoring_run_id],
                        ['requirement_run_id', scoringResult.requirement_run_id],
                        ['文档 ID', scoringResult.document_id],
                        ['状态', scoringResult.status],
                        ['结果状态', scoringResult.result_json?.status ?? '-'],
                        ['总分', String(scoringResult.result_json?.summary.total_score ?? 0)],
                        ['条目数', String(scoringResult.result_json?.summary.item_count ?? 0)],
                        ['错误码', scoringResult.error_code ?? '-'],
                        ['错误信息', scoringResult.error_message ?? '-'],
                      ]}
                    />
                    {scoringResult.result_json ? (
                      <div className="scoring-result">
                        {scoringResult.result_json.items.length === 0 ? (
                          <MutedText>没有评分条目。</MutedText>
                        ) : (
                          scoringResult.result_json.items.map((item) => <ScoringItemRow key={`${item.item_name}-${item.category}`} item={item} />)
                        )}
                      </div>
                    ) : null}
                  </>
                ) : (
                  <EmptyState title="没有评分运行" description="运行创建评分后，这里会展示评分结果和证据引用。">
                    <ShieldAlert size={18} />
                  </EmptyState>
                )}
              </div>

              <div className="recent-list">
                {recentScoringRuns.length > 0 ? (
                  recentScoringRuns.map((run) => (
                    <RecentItem
                      key={run.scoring_run_id}
                      active={run.scoring_run_id === workspace.selectedScoringRunId}
                      primary={`${run.scoring_run_id} · ${run.status}`}
                      secondary={`${run.document_id} · ${run.result_json?.summary.total_score ?? 0} 分`}
                      onClick={() => {
                        setWorkspace((current) => ({ ...current, selectedScoringRunId: run.scoring_run_id }));
                        setScoringResult(run);
                        setScoringForm((current) => ({ ...current, runId: run.scoring_run_id }));
                      }}
                    >
                      <span className="mono">{run.requirement_run_id}</span>
                    </RecentItem>
                  ))
                ) : (
                  <MutedText>当前项目还没有评分运行。</MutedText>
                )}
              </div>
            </div>
          </section>
        </WorkflowStage>

        <WorkflowStage
          step="04"
          title="导出与状态"
          description="确认结果后导出项目、矩阵或审核报告，再检查后端和 OCR 就绪状态。"
          bodyClass="one"
        >
          <ExportCenter
            projectId={workspace.selectedProjectId}
            approvalToken={exportApproval}
          />

          <section className="panel panel-system">
            <SectionHeading icon={<Activity size={16} />} title="系统状态" subtitle="健康检查与就绪状态" />
            <StatusBanner
              feedback={{
                tone: system.loading ? 'loading' : system.error ? 'error' : 'success',
                title: system.loading ? 'CHECKING_SYSTEM' : system.error ? 'SYSTEM_ERROR' : 'SYSTEM_READY',
                message: system.loading
                  ? '正在读取 /health 和 /ready。'
                  : system.error
                    ? system.error
                    : '后端已就绪。',
              }}
            />
            {system.error ? (
              <EmptyState title="系统状态读取失败" description={system.error}>
                <AlertCircle size={18} />
              </EmptyState>
            ) : system.ready ? (
              <KeyValueGrid
                items={[
                  ['health', system.health?.status ?? '-'],
                  ['database', system.ready.database],
                  ['OCR worker enabled', String(system.ready.ocr_worker.enabled)],
                  ['OCR worker running', String(system.ready.ocr_worker.running)],
                  ['OCR thread alive', String(system.ready.ocr_worker.thread_alive)],
                  ['stop requested', String(system.ready.ocr_worker.stop_requested)],
                  ['last error type', system.ready.ocr_worker.last_error_type ?? '-'],
                ]}
              />
            ) : null}
          </section>
        </WorkflowStage>
      </main>
    </div>
  );
}

function SectionHeading({
  icon,
  title,
  subtitle,
}: {
  icon: ReactNode;
  title: string;
  subtitle: string;
}) {
  return (
    <div className="section-heading">
      <div className="section-title">
        <span className="section-icon">{icon}</span>
        <div>
          <h2>{title}</h2>
          <p>{subtitle}</p>
        </div>
      </div>
    </div>
  );
}

function Subheading({ icon, title }: { icon: ReactNode; title: string }) {
  return (
    <div className="subheading">
      <span className="section-icon">{icon}</span>
      <h3>{title}</h3>
    </div>
  );
}

function Field({
  label,
  children,
}: {
  label: string;
  children: ReactNode;
}) {
  return (
    <label className="field">
      <span>{label}</span>
      {children}
    </label>
  );
}

function Button({
  children,
  onClick,
  variant = 'primary',
  icon,
  disabled = false,
}: {
  children: ReactNode;
  onClick: () => void | Promise<void>;
  variant?: 'primary' | 'secondary' | 'danger';
  icon?: ReactNode;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      className={`button button-${variant}`}
      disabled={disabled}
      onClick={() => {
        void onClick();
      }}
    >
      {icon ? <span className="button-icon">{icon}</span> : null}
      <span>{children}</span>
    </button>
  );
}

function StatusBanner({ feedback }: { feedback: FeedbackState }) {
  const toneClass = {
    idle: 'banner-idle',
    loading: 'banner-loading',
    success: 'banner-success',
    warning: 'banner-warning',
    error: 'banner-error',
  }[feedback.tone];
  const icon =
    feedback.tone === 'loading' ? (
      <Loader2 size={16} className="spin" />
    ) : feedback.tone === 'success' ? (
      <CheckCircle2 size={16} />
    ) : feedback.tone === 'warning' ? (
      <CircleAlert size={16} />
    ) : feedback.tone === 'error' ? (
      <AlertCircle size={16} />
    ) : (
      <Activity size={16} />
    );
  const details = feedback.requestId ? `request_id: ${feedback.requestId}` : null;
  return (
    <div className={`banner ${toneClass}`}>
      {icon}
      <div>
        <strong>{feedback.title}</strong>
        <p>{feedback.message}</p>
        {details ? <span className="banner-details">{details}</span> : null}
      </div>
    </div>
  );
}

function WorkflowOverview() {
  return (
    <section className="workflow-overview" aria-label="推荐使用流程">
      <div className="workflow-overview-copy">
        <p className="eyebrow">推荐流程</p>
        <h2>先准备输入，再配置参数，最后执行分析和导出</h2>
        <p className="workflow-overview-text">
          页面按使用顺序重新排布，核心操作放在中段，次要配置与结果展示顺着往下走，减少来回切换。
        </p>
      </div>
      <div className="workflow-stepper">
        {workflowGuide.map((step) => (
          <article key={step.step} className={`workflow-step-card ${step.primary ? 'is-primary' : ''}`}>
            <span className="workflow-step-number">{step.step}</span>
            <div>
              <h3>{step.title}</h3>
              <p>{step.description}</p>
            </div>
            <span className="workflow-step-hint">{step.hint}</span>
          </article>
        ))}
      </div>
    </section>
  );
}

function WorkflowStage({
  step,
  title,
  description,
  children,
  primary = false,
  bodyClass = 'two',
}: {
  step: string;
  title: string;
  description: string;
  children: ReactNode;
  primary?: boolean;
  bodyClass?: 'one' | 'two';
}) {
  return (
    <section className={`workflow-stage ${primary ? 'workflow-stage-primary' : ''}`}>
      <div className="workflow-stage-head">
        <span className="workflow-stage-badge">步骤 {step}</span>
        <div className="workflow-stage-copy">
          <h2>{title}</h2>
          <p>{description}</p>
        </div>
      </div>
      <div className={`workflow-stage-body workflow-stage-body-${bodyClass}`}>{children}</div>
    </section>
  );
}

function KeyValueGrid({ items }: { items: Array<[string, string]> }) {
  return (
    <dl className="kv-grid">
      {items.map(([key, value]) => (
        <div key={key} className="kv-item">
          <dt>{key}</dt>
          <dd className="mono">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

function EmptyState({
  title,
  description,
  children,
}: {
  title: string;
  description: string;
  children?: ReactNode;
}) {
  return (
    <div className="empty-state">
      <div className="empty-icon">{children}</div>
      <div>
        <strong>{title}</strong>
        <p>{description}</p>
      </div>
    </div>
  );
}

function MutedText({ children }: { children: ReactNode }) {
  return <p className="muted-text">{children}</p>;
}

function RecentItem({
  active,
  primary,
  secondary,
  onClick,
  children,
}: {
  active: boolean;
  primary: string;
  secondary: string;
  onClick: () => void;
  children?: ReactNode;
}) {
  return (
    <button type="button" className={`recent-item ${active ? 'is-active' : ''}`} onClick={onClick}>
      <div className="recent-item-main">
        <strong>{primary}</strong>
        <span>{secondary}</span>
      </div>
      <div className="recent-item-tail">
        {children}
        <ChevronRight size={14} />
      </div>
    </button>
  );
}

function BlockRow({ block }: { block: ParsedDocumentBlock }) {
  return (
    <div className="mini-card">
      <div className="mini-card-head">
        <strong>{block.block_type}</strong>
        <span className="mono">
          {block.page_number} · {block.block_id}
        </span>
      </div>
      <p>{block.text}</p>
      <div className="mini-meta">
        <span>{block.parser_name}</span>
        <span>{block.parser_version}</span>
      </div>
    </div>
  );
}

function TableRow({ table }: { table: ParsedTable }) {
  return (
    <div className="mini-card">
      <div className="mini-card-head">
        <strong>table</strong>
        <span className="mono">{table.table_id}</span>
      </div>
      <div className="table-preview">
        {table.rows.map((row, rowIndex) => (
          <div key={`${table.table_id}-${rowIndex}`} className="table-row">
            {row.map((cell, cellIndex) => (
              <span key={`${table.table_id}-${rowIndex}-${cellIndex}`}>{cell}</span>
            ))}
          </div>
        ))}
      </div>
    </div>
  );
}

function CandidateRow({ candidate }: { candidate: RetrievalCandidate }) {
  return (
    <div className="candidate-row">
      <div className="candidate-head">
        <strong>{candidate.block_type}</strong>
        <span className="mono">
          {candidate.document_id} · page {candidate.page_number} · {candidate.block_id}
        </span>
      </div>
      <p>{candidate.text}</p>
      <div className="candidate-meta">
        <span>method: {candidate.retrieval_method}</span>
        <span>keyword {candidate.keyword_score.toFixed(3)}</span>
        <span>vector {candidate.vector_score.toFixed(3)}</span>
        <span>fused {candidate.fused_score.toFixed(3)}</span>
      </div>
    </div>
  );
}

function ScoringItemRow({ item }: { item: ScoringResultItem }) {
  return (
    <div className="mini-card">
      <div className="mini-card-head">
        <strong>{item.item_name}</strong>
        <span className="mono">
          {item.category} · {item.score_value} 分 · {item.status}
        </span>
      </div>
      <p>{item.explanation}</p>
      <div className="mini-meta">
        <span>required: {item.required_evidence.join(' · ')}</span>
      </div>
      <div className="source-refs">
        {item.source_refs.map((ref) => (
          <div key={`${ref.document_id}-${ref.block_id}-${ref.page_number}`} className="source-ref">
            <span className="mono">
              {ref.document_id} · p{ref.page_number} · {ref.block_id}
            </span>
            <p>{ref.quote}</p>
          </div>
        ))}
      </div>
    </div>
  );
}

export default App;
