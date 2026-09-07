import { useEffect, useRef, useState } from 'react';
import { Download, Loader2, RefreshCw } from 'lucide-react';
import { ApiError, createApiClient } from './api';
import {
  EXPORT_POLL_INTERVAL_MS,
  EXPORT_POLL_LIMIT,
  canDownloadExport,
  exportModeNotice,
  exportRequestBody,
  exportStatusLabel,
  hasActiveExport,
  safeExportProblems,
  type SafeExportProblem,
} from './exportCenter';
import type { ExportMode, ExportRun, ExportType } from './types';

interface ExportCenterProps {
  projectId: string | null;
  approvalToken: string;
}

function saveBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
}

function shortId(value: string | null): string {
  if (!value) return '—';
  return value.length <= 18 ? value : `${value.slice(0, 10)}…${value.slice(-6)}`;
}

export function ExportCenter({ projectId, approvalToken }: ExportCenterProps) {
  const api = createApiClient();
  const [exportType, setExportType] = useState<ExportType>('PROJECT_JSON');
  const [exportMode, setExportMode] = useState<ExportMode>('FINAL');
  const [runs, setRuns] = useState<ExportRun[]>([]);
  const [canExport, setCanExport] = useState(false);
  const [loading, setLoading] = useState(false);
  const [creating, setCreating] = useState(false);
  const [downloading, setDownloading] = useState<string | null>(null);
  const [message, setMessage] = useState('');
  const [errorCode, setErrorCode] = useState('');
  const [problems, setProblems] = useState<SafeExportProblem[]>([]);
  const pollCount = useRef(0);

  async function refresh(options: { quiet?: boolean } = {}): Promise<ExportRun[]> {
    if (!projectId) return [];
    if (!options.quiet) setLoading(true);
    try {
      const [{ data: permissionData }, { data: runData }] = await Promise.all([
        api.getProjectPermissions(projectId),
        api.listExportRuns(projectId),
      ]);
      setCanExport(permissionData.permissions.includes('project.export'));
      setRuns(runData.export_runs);
      if (!options.quiet) {
        setMessage('');
        setErrorCode('');
      }
      return runData.export_runs;
    } catch (error) {
      setCanExport(false);
      setErrorCode(error instanceof ApiError ? error.code : 'EXPORT_LIST_FAILED');
      setMessage(error instanceof ApiError ? error.message : '导出运行加载失败');
      return [];
    } finally {
      if (!options.quiet) setLoading(false);
    }
  }

  useEffect(() => {
    pollCount.current = 0;
    setRuns([]);
    setMessage('');
    setErrorCode('');
    void refresh();
  }, [projectId]);

  useEffect(() => {
    if (!projectId || !hasActiveExport(runs) || pollCount.current >= EXPORT_POLL_LIMIT) return;
    const timer = window.setTimeout(() => {
      pollCount.current += 1;
      void refresh({ quiet: true });
    }, EXPORT_POLL_INTERVAL_MS);
    return () => window.clearTimeout(timer);
  }, [projectId, runs]);

  async function createExport(): Promise<void> {
    if (!projectId || creating || !canExport) return;
    setCreating(true);
    setMessage('');
    setErrorCode('');
    setProblems([]);
    try {
      const idempotencyKey = crypto.randomUUID();
      await api.createExportRun(
        projectId,
        exportRequestBody(exportType, exportMode),
        idempotencyKey,
        approvalToken,
      );
      pollCount.current = 0;
      await refresh({ quiet: true });
      setMessage('导出运行已创建。');
    } catch (error) {
      if (error instanceof ApiError) {
        setErrorCode(error.code);
        setMessage(error.message);
        setProblems(safeExportProblems(error));
      } else {
        setErrorCode('EXPORT_SERVICE_UNAVAILABLE');
        setMessage('导出服务暂不可用');
      }
    } finally {
      setCreating(false);
    }
  }

  async function download(run: ExportRun): Promise<void> {
    if (!projectId || !run.artifact_id || downloading) return;
    setDownloading(run.artifact_id);
    setMessage('');
    try {
      const result = await api.downloadExportArtifact(
        run.artifact_id,
        projectId,
        run.file_name ?? `export-${run.export_run_id}`,
      );
      saveBlob(result.blob, result.filename);
      setMessage(
        run.export_mode === 'DRAFT'
          ? '内部草稿，非投标承诺：下载已开始。'
          : 'FINAL 制品下载已开始。',
      );
    } catch (error) {
      setErrorCode(error instanceof ApiError ? error.code : 'EXPORT_DOWNLOAD_FAILED');
      setMessage(error instanceof ApiError ? error.message : '制品下载失败');
    } finally {
      setDownloading(null);
    }
  }

  return (
    <section className="panel export-center" aria-labelledby="export-center-title">
      <div className="section-heading">
        <div>
          <h2 id="export-center-title">导出中心</h2>
          <p>从不可变快照生成 JSON、响应矩阵 Excel 或审核报告 DOCX 制品。</p>
        </div>
        <button className="button button-secondary" onClick={() => void refresh()} disabled={!projectId || loading}>
          <RefreshCw size={16} className={loading ? 'spin' : ''} />
          刷新
        </button>
      </div>

      <div className={`export-boundary ${exportMode.toLowerCase()}`}>
        {exportModeNotice(exportMode)}
      </div>

      <div className="export-controls">
        <label>
          <span>导出类型</span>
          <select value={exportType} onChange={(event) => setExportType(event.target.value as ExportType)}>
            <option value="PROJECT_JSON">项目 JSON</option>
            <option value="RESPONSE_MATRIX_XLSX">响应矩阵 Excel</option>
            <option value="REVIEW_REPORT_DOCX">审核报告 DOCX</option>
          </select>
        </label>
        <label>
          <span>导出模式</span>
          <select value={exportMode} onChange={(event) => setExportMode(event.target.value as ExportMode)}>
            <option value="FINAL">FINAL</option>
            <option value="DRAFT">DRAFT</option>
          </select>
        </label>
        <button
          className="button"
          onClick={() => void createExport()}
          disabled={!projectId || !canExport || creating}
        >
          {creating ? <Loader2 size={16} className="spin" /> : <Download size={16} />}
          {creating ? '正在创建' : '创建导出'}
        </button>
      </div>

      {!projectId ? <p className="empty-copy">请先选择项目。</p> : null}
      {projectId && !canExport && !loading ? (
        <p className="export-message warning">当前用户没有 project.export 权限。</p>
      ) : null}
      {message || errorCode ? (
        <div className={`export-message ${errorCode ? 'error' : 'success'}`} role="status">
          {errorCode ? <strong>{errorCode}</strong> : null}
          <span>{message}</span>
          {problems.length > 0 ? (
            <ul>
              {problems.map((problem, index) => (
                <li key={`${problem.matrix_item_id ?? problem.requirement_id ?? index}`}>
                  {[problem.code, problem.rule_code, problem.requirement_id, problem.matrix_item_id, problem.document_id]
                    .filter(Boolean)
                    .join(' · ')}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}

      <div className="export-table-wrap">
        <table className="export-table">
          <thead>
            <tr>
              <th>运行</th><th>类型 / 模式</th><th>状态</th><th>请求人</th>
              <th>快照 / 制品</th><th>文件</th><th>时间</th><th>操作</th>
            </tr>
          </thead>
          <tbody>
            {runs.length === 0 ? (
              <tr><td colSpan={8}>暂无导出运行。</td></tr>
            ) : runs.map((run) => (
              <tr key={run.export_run_id}>
                <td className="mono">{shortId(run.export_run_id)}</td>
                <td>
                  <strong>{run.export_type}</strong>
                  <span className={`export-mode-tag ${run.export_mode.toLowerCase()}`}>{run.export_mode}</span>
                  {run.export_mode === 'DRAFT' ? <small>内部草稿，非投标承诺</small> : null}
                </td>
                <td>
                  <span className={`export-status ${run.status.toLowerCase()}`}>{exportStatusLabel(run.status)}</span>
                  {run.safe_error_code ? <small>{run.safe_error_code}</small> : null}
                </td>
                <td>{run.requested_by}</td>
                <td>
                  <span>v{run.snapshot_version}</span>
                  <small className="mono">{shortId(run.artifact_id)}</small>
                </td>
                <td>
                  <span>{run.file_name ?? '—'}</span>
                  <small>{run.media_type ?? '—'}</small>
                  <small>{run.size_bytes ?? '—'} bytes</small>
                  <small className="mono">{run.sha256 ? shortId(run.sha256) : '—'}</small>
                </td>
                <td>
                  <span>{run.created_at}</span>
                  <small>{run.completed_at ?? '—'}</small>
                </td>
                <td>
                  {canDownloadExport(run) ? (
                    <button
                      className="button button-secondary compact"
                      onClick={() => void download(run)}
                      disabled={downloading === run.artifact_id}
                    >
                      {downloading === run.artifact_id ? <Loader2 size={14} className="spin" /> : <Download size={14} />}
                      下载
                    </button>
                  ) : <span>不可下载</span>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
