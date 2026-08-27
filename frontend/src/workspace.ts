import type {
  DocumentRecord,
  OcrTaskView,
  ProjectRecord,
  ScoringResultView,
} from './types';

export interface WorkspaceState {
  selectedProjectId: string;
  selectedDocumentId: string;
  selectedOcrTaskId: string;
  selectedScoringRunId: string;
  recentProjects: ProjectRecord[];
  recentDocumentsByProject: Record<string, DocumentRecord[]>;
  recentOcrTasksByProject: Record<string, OcrTaskView[]>;
  recentScoringRuns: ScoringResultView[];
}

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export const WORKSPACE_STORAGE_KEY = 'bid-agent.workspace.v1';
export const RECENT_LIMIT = 6;

export function createEmptyWorkspace(): WorkspaceState {
  return {
    selectedProjectId: '',
    selectedDocumentId: '',
    selectedOcrTaskId: '',
    selectedScoringRunId: '',
    recentProjects: [],
    recentDocumentsByProject: {},
    recentOcrTasksByProject: {},
    recentScoringRuns: [],
  };
}

function normalizeRecent<T>(items: T[], keyFn: (item: T) => string): T[] {
  const seen = new Set<string>();
  const normalized: T[] = [];
  for (const item of items) {
    const identity = keyFn(item);
    if (seen.has(identity)) {
      continue;
    }
    seen.add(identity);
    normalized.push(item);
    if (normalized.length >= RECENT_LIMIT) {
      break;
    }
  }
  return normalized;
}

function mergeRecentById<T>(items: T[], item: T, keyFn: (entry: T) => string): T[] {
  return normalizeRecent([item, ...items.filter((entry) => keyFn(entry) !== keyFn(item))], keyFn);
}

function updateProjectBucket<T extends { project_id: string }>(
  source: Record<string, T[]>,
  item: T,
  keyFn: (entry: T) => string,
): Record<string, T[]> {
  return {
    ...source,
    [item.project_id]: mergeRecentById(source[item.project_id] ?? [], item, keyFn),
  };
}

export function loadWorkspace(storage: StorageLike): WorkspaceState {
  const raw = storage.getItem(WORKSPACE_STORAGE_KEY);
  if (!raw) {
    return createEmptyWorkspace();
  }
  try {
    const parsed = JSON.parse(raw) as Partial<WorkspaceState>;
    return {
      ...createEmptyWorkspace(),
      ...parsed,
      recentProjects: Array.isArray(parsed.recentProjects) ? parsed.recentProjects : [],
      recentDocumentsByProject:
        parsed.recentDocumentsByProject && typeof parsed.recentDocumentsByProject === 'object'
          ? (parsed.recentDocumentsByProject as Record<string, DocumentRecord[]>)
          : {},
      recentOcrTasksByProject:
        parsed.recentOcrTasksByProject && typeof parsed.recentOcrTasksByProject === 'object'
          ? (parsed.recentOcrTasksByProject as Record<string, OcrTaskView[]>)
          : {},
      recentScoringRuns: Array.isArray(parsed.recentScoringRuns) ? parsed.recentScoringRuns : [],
    };
  } catch {
    return createEmptyWorkspace();
  }
}

export function saveWorkspace(storage: StorageLike, workspace: WorkspaceState): void {
  storage.setItem(WORKSPACE_STORAGE_KEY, JSON.stringify(workspace));
}

export function withProject(workspace: WorkspaceState, project: ProjectRecord): WorkspaceState {
  return {
    ...workspace,
    selectedProjectId: project.project_id,
    recentProjects: mergeRecentById(workspace.recentProjects, project, (entry) => entry.project_id),
  };
}

export function withDocument(workspace: WorkspaceState, document: DocumentRecord): WorkspaceState {
  return {
    ...workspace,
    selectedProjectId: document.project_id,
    selectedDocumentId: document.document_id,
    recentDocumentsByProject: updateProjectBucket(
      workspace.recentDocumentsByProject,
      document,
      (entry) => entry.document_id,
    ),
  };
}

export function withOcrTask(workspace: WorkspaceState, task: OcrTaskView): WorkspaceState {
  return {
    ...workspace,
    selectedProjectId: task.project_id,
    selectedDocumentId: task.document_id,
    selectedOcrTaskId: task.task_id,
    recentOcrTasksByProject: updateProjectBucket(
      workspace.recentOcrTasksByProject,
      task,
      (entry) => entry.task_id,
    ),
  };
}

export function withScoringRun(workspace: WorkspaceState, run: ScoringResultView): WorkspaceState {
  return {
    ...workspace,
    selectedScoringRunId: run.scoring_run_id,
    recentScoringRuns: mergeRecentById(workspace.recentScoringRuns, run, (entry) => entry.scoring_run_id),
  };
}

export function withoutDocument(
  workspace: WorkspaceState,
  projectId: string,
  documentId: string,
): WorkspaceState {
  // A deleted document must not survive in the cached workspace: its OCR tasks and scoring
  // runs are purged with it on the backend, so keeping them would let a refresh restore
  // selections that no longer resolve.
  const documents = (workspace.recentDocumentsByProject[projectId] ?? []).filter(
    (entry) => entry.document_id !== documentId,
  );
  const ocrTasks = (workspace.recentOcrTasksByProject[projectId] ?? []).filter(
    (entry) => entry.document_id !== documentId,
  );
  const scoringRuns = workspace.recentScoringRuns.filter((entry) => entry.document_id !== documentId);
  const droppedOcrTaskIds = new Set(
    (workspace.recentOcrTasksByProject[projectId] ?? [])
      .filter((entry) => entry.document_id === documentId)
      .map((entry) => entry.task_id),
  );
  const droppedScoringRunIds = new Set(
    workspace.recentScoringRuns
      .filter((entry) => entry.document_id === documentId)
      .map((entry) => entry.scoring_run_id),
  );
  return {
    ...workspace,
    selectedDocumentId:
      workspace.selectedDocumentId === documentId ? '' : workspace.selectedDocumentId,
    selectedOcrTaskId: droppedOcrTaskIds.has(workspace.selectedOcrTaskId)
      ? ''
      : workspace.selectedOcrTaskId,
    selectedScoringRunId: droppedScoringRunIds.has(workspace.selectedScoringRunId)
      ? ''
      : workspace.selectedScoringRunId,
    recentDocumentsByProject: { ...workspace.recentDocumentsByProject, [projectId]: documents },
    recentOcrTasksByProject: { ...workspace.recentOcrTasksByProject, [projectId]: ocrTasks },
    recentScoringRuns: scoringRuns,
  };
}

export function withoutProject(workspace: WorkspaceState, projectId: string): WorkspaceState {
  // A purged project takes its documents, OCR tasks and scoring runs with it, so the cache
  // must drop the whole bucket; otherwise a refresh would restore ids that resolve to 404.
  const documents = workspace.recentDocumentsByProject[projectId] ?? [];
  const ocrTasks = workspace.recentOcrTasksByProject[projectId] ?? [];
  const droppedDocumentIds = new Set(documents.map((entry) => entry.document_id));
  const droppedOcrTaskIds = new Set(ocrTasks.map((entry) => entry.task_id));
  const droppedScoringRunIds = new Set(
    workspace.recentScoringRuns
      .filter((entry) => droppedDocumentIds.has(entry.document_id))
      .map((entry) => entry.scoring_run_id),
  );
  const remainingDocuments = { ...workspace.recentDocumentsByProject };
  const remainingOcrTasks = { ...workspace.recentOcrTasksByProject };
  delete remainingDocuments[projectId];
  delete remainingOcrTasks[projectId];
  return {
    ...workspace,
    selectedProjectId: workspace.selectedProjectId === projectId ? '' : workspace.selectedProjectId,
    selectedDocumentId: droppedDocumentIds.has(workspace.selectedDocumentId)
      ? ''
      : workspace.selectedDocumentId,
    selectedOcrTaskId: droppedOcrTaskIds.has(workspace.selectedOcrTaskId)
      ? ''
      : workspace.selectedOcrTaskId,
    selectedScoringRunId: droppedScoringRunIds.has(workspace.selectedScoringRunId)
      ? ''
      : workspace.selectedScoringRunId,
    recentProjects: workspace.recentProjects.filter((entry) => entry.project_id !== projectId),
    recentDocumentsByProject: remainingDocuments,
    recentOcrTasksByProject: remainingOcrTasks,
    recentScoringRuns: workspace.recentScoringRuns.filter(
      (entry) => !droppedDocumentIds.has(entry.document_id),
    ),
  };
}

export function trimProjectSelections(workspace: WorkspaceState, projectId: string): WorkspaceState {
  // Selections are project scoped: switching projects must not carry another project's ids.
  const staysOnSameProject = workspace.selectedProjectId === projectId;
  return {
    ...workspace,
    selectedProjectId: projectId,
    selectedDocumentId:
      workspace.recentDocumentsByProject[projectId]?.[0]?.document_id ??
      (staysOnSameProject ? workspace.selectedDocumentId : ''),
    selectedOcrTaskId:
      workspace.recentOcrTasksByProject[projectId]?.[0]?.task_id ??
      (staysOnSameProject ? workspace.selectedOcrTaskId : ''),
    selectedScoringRunId: workspace.selectedScoringRunId,
  };
}
