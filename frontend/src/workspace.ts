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

export function trimProjectSelections(workspace: WorkspaceState, projectId: string): WorkspaceState {
  return {
    ...workspace,
    selectedProjectId: projectId,
    selectedDocumentId:
      workspace.recentDocumentsByProject[projectId]?.[0]?.document_id ?? workspace.selectedDocumentId,
    selectedOcrTaskId:
      workspace.recentOcrTasksByProject[projectId]?.[0]?.task_id ?? workspace.selectedOcrTaskId,
    selectedScoringRunId: workspace.selectedScoringRunId,
  };
}
