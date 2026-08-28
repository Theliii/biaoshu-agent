import type { ApiError } from './api';
import type { ExportMode, ExportRun, ExportType } from './types';

export const EXPORT_POLL_LIMIT = 10;
export const EXPORT_POLL_INTERVAL_MS = 1500;

export function exportRequestBody(exportType: ExportType, exportMode: ExportMode) {
  return { export_type: exportType, export_mode: exportMode };
}

export function canDownloadExport(run: ExportRun): boolean {
  return run.status === 'COMPLETED' && Boolean(run.artifact_id);
}

export function hasActiveExport(runs: ExportRun[]): boolean {
  return runs.some((run) => run.status === 'PENDING' || run.status === 'GENERATING');
}

export function exportStatusLabel(status: ExportRun['status']): string {
  return {
    PENDING: '等待生成',
    GENERATING: '生成中',
    COMPLETED: '已完成',
    FAILED: '失败',
    EXPIRED: '已过期',
  }[status];
}

export function exportModeNotice(mode: ExportMode): string {
  return mode === 'DRAFT'
    ? '内部草稿，非投标承诺'
    : 'FINAL 仅表示生成快照时系统审核和确定性校验条件满足，不代表法律、商务或投标审批完成。';
}

export interface SafeExportProblem {
  requirement_id?: string;
  matrix_item_id?: string;
  document_id?: string;
  rule_code?: string;
  code?: string;
}

export function safeExportProblems(error: ApiError): SafeExportProblem[] {
  const items = error.details?.items;
  if (!Array.isArray(items)) return [];
  return items.flatMap((item) => {
    if (typeof item !== 'object' || item === null) return [];
    const record = item as Record<string, unknown>;
    const safe: SafeExportProblem = {};
    for (const key of ['requirement_id', 'matrix_item_id', 'document_id', 'rule_code', 'code'] as const) {
      if (typeof record[key] === 'string') safe[key] = record[key];
    }
    return [safe];
  });
}
