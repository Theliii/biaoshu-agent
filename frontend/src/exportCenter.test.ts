import { describe, expect, it } from 'vitest';
import { ApiError } from './api';
import {
  EXPORT_POLL_LIMIT,
  canDownloadExport,
  exportModeNotice,
  exportRequestBody,
  exportStatusLabel,
  hasActiveExport,
  safeExportProblems,
} from './exportCenter';
import type { ExportRun } from './types';

function run(overrides: Partial<ExportRun> = {}): ExportRun {
  return {
    export_run_id: 'run-1',
    project_id: 'project-1',
    export_type: 'PROJECT_JSON',
    export_mode: 'FINAL',
    status: 'PENDING',
    requested_by: 'user-1',
    snapshot_version: 'v1',
    artifact_id: null,
    safe_error_code: null,
    created_at: '2026-08-28T00:00:00Z',
    updated_at: '2026-08-28T00:00:00Z',
    completed_at: null,
    ...overrides,
  };
}

describe('export center helpers', () => {
  it('creates only the server request fields', () => {
    expect(exportRequestBody('RESPONSE_MATRIX_XLSX', 'DRAFT')).toEqual({
      export_type: 'RESPONSE_MATRIX_XLSX',
      export_mode: 'DRAFT',
    });
  });

  it('allows downloads only for completed runs with artifacts', () => {
    expect(canDownloadExport(run())).toBe(false);
    expect(canDownloadExport(run({ status: 'COMPLETED' }))).toBe(false);
    expect(canDownloadExport(run({ status: 'COMPLETED', artifact_id: 'artifact-1' }))).toBe(true);
    expect(canDownloadExport(run({ status: 'EXPIRED', artifact_id: 'artifact-1' }))).toBe(false);
  });

  it('detects active runs and exposes stable labels/notices', () => {
    expect(hasActiveExport([run()])).toBe(true);
    expect(hasActiveExport([run({ status: 'FAILED' })])).toBe(false);
    expect(exportStatusLabel('GENERATING')).toBe('生成中');
    expect(exportModeNotice('DRAFT')).toContain('非投标承诺');
    expect(exportModeNotice('FINAL')).toContain('不代表法律');
    expect(EXPORT_POLL_LIMIT).toBe(10);
  });

  it('keeps only safe identifiers from final validation details', () => {
    const error = new ApiError('blocked', {
      status: 409,
      code: 'EXPORT_VALIDATION_FAILED',
      message: 'blocked',
      request_id: 'request-1',
      details: {
        items: [
          {
            requirement_id: 'req-1',
            matrix_item_id: 'matrix-1',
            rule_code: 'MISSING_EVIDENCE',
            secret: 'must-not-render',
            absolute_path: '/private/file',
          },
          'invalid-item',
        ],
      },
    });
    expect(safeExportProblems(error)).toEqual([
      {
        requirement_id: 'req-1',
        matrix_item_id: 'matrix-1',
        rule_code: 'MISSING_EVIDENCE',
      },
    ]);
  });
});
