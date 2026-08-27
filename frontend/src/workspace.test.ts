import { describe, expect, it } from 'vitest';
import type { DocumentRecord, OcrTaskView, ProjectRecord, ScoringResultView } from './types';
import {
  createEmptyWorkspace,
  trimProjectSelections,
  withDocument,
  withOcrTask,
  withProject,
  withScoringRun,
  withoutDocument,
  withoutProject,
} from './workspace';

function projectRecord(overrides: Partial<ProjectRecord> = {}): ProjectRecord {
  return {
    project_id: 'proj-a',
    name: '项目 A',
    data_level: 'PUBLIC',
    deployment_mode: 'PUBLIC_DEMO',
    status: 'active',
    created_at: '2026-08-27 09:00:00',
    updated_at: '2026-08-27 09:00:00',
    ...overrides,
  };
}

function documentRecord(overrides: Partial<DocumentRecord> = {}): DocumentRecord {
  return {
    document_id: 'doc-a',
    project_id: 'proj-a',
    filename: 'a.docx',
    mime_type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    file_type: 'docx',
    checksum: 'checksum-a',
    size_bytes: 128,
    status: 'uploaded',
    page_count: 0,
    parser_name: null,
    parser_version: null,
    ...overrides,
  };
}

function ocrTask(overrides: Partial<OcrTaskView> = {}): OcrTaskView {
  return {
    task_id: 'ocr-a',
    document_id: 'doc-a',
    project_id: 'proj-a',
    source_parse_task_id: 'parse-a',
    status: 'pending',
    idempotency_key: 'key-a',
    attempt_count: 0,
    error_code: null,
    error_message: null,
    retryable: true,
    provider_name: null,
    provider_version: null,
    created_at: '2026-08-26 09:00:00',
    updated_at: '2026-08-26 09:00:00',
    result_json: null,
    ...overrides,
  };
}

describe('trimProjectSelections', () => {
  it('drops document and ocr selections that belong to another project', () => {
    const withProjectA = withOcrTask(
      withDocument(createEmptyWorkspace(), documentRecord()),
      ocrTask(),
    );

    const switched = trimProjectSelections(withProjectA, 'proj-b');

    expect(switched.selectedProjectId).toBe('proj-b');
    expect(switched.selectedDocumentId).toBe('');
    expect(switched.selectedOcrTaskId).toBe('');
  });

  it('restores the selections recorded for the target project', () => {
    const withBothProjects = withDocument(
      withDocument(createEmptyWorkspace(), documentRecord()),
      documentRecord({ document_id: 'doc-b', project_id: 'proj-b', filename: 'b.docx' }),
    );

    const backToA = trimProjectSelections(withBothProjects, 'proj-a');
    expect(backToA.selectedDocumentId).toBe('doc-a');

    const backToB = trimProjectSelections(backToA, 'proj-b');
    expect(backToB.selectedDocumentId).toBe('doc-b');
  });

  it('keeps a manual selection when the project does not change', () => {
    const workspace = {
      ...createEmptyWorkspace(),
      selectedProjectId: 'proj-a',
      selectedDocumentId: 'doc-manual',
      selectedOcrTaskId: 'ocr-manual',
    };

    const reselected = trimProjectSelections(workspace, 'proj-a');

    expect(reselected.selectedDocumentId).toBe('doc-manual');
    expect(reselected.selectedOcrTaskId).toBe('ocr-manual');
  });
});

function scoringRun(overrides: Partial<ScoringResultView> = {}): ScoringResultView {
  return {
    scoring_run_id: 'scorerun-a',
    requirement_run_id: 'reqrun-a',
    document_id: 'doc-a',
    status: 'completed',
    error_code: null,
    error_message: null,
    created_at: '2026-08-27 09:00:00',
    updated_at: '2026-08-27 09:00:01',
    result_json: null,
    ...overrides,
  };
}

describe('withoutDocument', () => {
  it('drops the deleted document with its ocr tasks and scoring runs', () => {
    const workspace = withScoringRun(
      withOcrTask(withDocument(createEmptyWorkspace(), documentRecord()), ocrTask()),
      scoringRun(),
    );

    const afterDelete = withoutDocument(workspace, 'proj-a', 'doc-a');

    expect(afterDelete.recentDocumentsByProject['proj-a']).toEqual([]);
    expect(afterDelete.recentOcrTasksByProject['proj-a']).toEqual([]);
    expect(afterDelete.recentScoringRuns).toEqual([]);
    expect(afterDelete.selectedDocumentId).toBe('');
    expect(afterDelete.selectedOcrTaskId).toBe('');
    expect(afterDelete.selectedScoringRunId).toBe('');
  });

  it('keeps the other documents of the same project and their selections', () => {
    const workspace = withOcrTask(
      withDocument(
        withDocument(createEmptyWorkspace(), documentRecord()),
        documentRecord({ document_id: 'doc-keep', filename: 'keep.docx' }),
      ),
      ocrTask({ task_id: 'ocr-keep', document_id: 'doc-keep' }),
    );

    const afterDelete = withoutDocument(workspace, 'proj-a', 'doc-a');

    expect(afterDelete.recentDocumentsByProject['proj-a'].map((item) => item.document_id)).toEqual([
      'doc-keep',
    ]);
    expect(afterDelete.recentOcrTasksByProject['proj-a'].map((item) => item.task_id)).toEqual([
      'ocr-keep',
    ]);
    expect(afterDelete.selectedDocumentId).toBe('doc-keep');
    expect(afterDelete.selectedOcrTaskId).toBe('ocr-keep');
  });

  it('does not touch another project cache', () => {
    const workspace = withDocument(
      withDocument(createEmptyWorkspace(), documentRecord()),
      documentRecord({ document_id: 'doc-b', project_id: 'proj-b', filename: 'b.docx' }),
    );

    const afterDelete = withoutDocument(workspace, 'proj-a', 'doc-a');

    expect(afterDelete.recentDocumentsByProject['proj-a']).toEqual([]);
    expect(afterDelete.recentDocumentsByProject['proj-b'].map((item) => item.document_id)).toEqual([
      'doc-b',
    ]);
  });

  it('survives a reload so a refresh cannot restore the deleted document', () => {
    const workspace = withoutDocument(
      withOcrTask(withDocument(createEmptyWorkspace(), documentRecord()), ocrTask()),
      'proj-a',
      'doc-a',
    );

    const restored = trimProjectSelections(workspace, 'proj-a');

    expect(restored.selectedDocumentId).toBe('');
    expect(restored.selectedOcrTaskId).toBe('');
  });
});

describe('withoutProject', () => {
  it('drops the purged project with every cached child and selection', () => {
    const workspace = withScoringRun(
      withOcrTask(
        withDocument(withProject(createEmptyWorkspace(), projectRecord()), documentRecord()),
        ocrTask(),
      ),
      scoringRun(),
    );

    const afterDelete = withoutProject(workspace, 'proj-a');

    expect(afterDelete.recentProjects).toEqual([]);
    expect(afterDelete.recentDocumentsByProject['proj-a']).toBeUndefined();
    expect(afterDelete.recentOcrTasksByProject['proj-a']).toBeUndefined();
    expect(afterDelete.recentScoringRuns).toEqual([]);
    expect(afterDelete.selectedProjectId).toBe('');
    expect(afterDelete.selectedDocumentId).toBe('');
    expect(afterDelete.selectedOcrTaskId).toBe('');
    expect(afterDelete.selectedScoringRunId).toBe('');
  });

  it('leaves another project and its cached children untouched', () => {
    const workspace = withDocument(
      withProject(
        withDocument(withProject(createEmptyWorkspace(), projectRecord()), documentRecord()),
        projectRecord({ project_id: 'proj-b', name: '项目 B' }),
      ),
      documentRecord({ document_id: 'doc-b', project_id: 'proj-b', filename: 'b.docx' }),
    );

    const afterDelete = withoutProject(workspace, 'proj-a');

    expect(afterDelete.recentProjects.map((item) => item.project_id)).toEqual(['proj-b']);
    expect(afterDelete.recentDocumentsByProject['proj-b'].map((item) => item.document_id)).toEqual([
      'doc-b',
    ]);
    expect(afterDelete.selectedProjectId).toBe('proj-b');
    expect(afterDelete.selectedDocumentId).toBe('doc-b');
  });

  it('cannot be restored by a later reload of the deleted project', () => {
    const workspace = withoutProject(
      withOcrTask(withDocument(createEmptyWorkspace(), documentRecord()), ocrTask()),
      'proj-a',
    );

    const restored = trimProjectSelections(workspace, 'proj-a');

    expect(restored.selectedDocumentId).toBe('');
    expect(restored.selectedOcrTaskId).toBe('');
  });
});
