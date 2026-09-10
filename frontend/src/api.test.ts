import {
  ApiError,
  EXPORT_APPROVAL_HEADER,
  buildQueryString,
  createApiClient,
  readJsonResponse,
} from './api';
import type { DocumentListResponse, ScoringResultView } from './types';

const projectPayload = {
  project_id: 'proj-a',
  name: '项目 A 验收',
  data_level: 'PUBLIC' as const,
  deployment_mode: 'PUBLIC_DEMO' as const,
  status: 'active',
  created_at: '2026-08-26 09:00:00',
  updated_at: '2026-08-26 09:00:00',
};

function documentPayload(documentId: string): DocumentListResponse['documents'][number] {
  return {
    document_id: documentId,
    project_id: 'proj-a',
    filename: `${documentId}.docx`,
    mime_type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    file_type: 'docx',
    checksum: `checksum-${documentId}`,
    size_bytes: 128,
    status: 'uploaded',
    page_count: 0,
    parser_name: null,
    parser_version: null,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json', 'x-request-id': 'req-test' },
  });
}

function scoringRunPayload(overrides: Partial<ScoringResultView> = {}): ScoringResultView {
  return {
    scoring_run_id: 'scorerun-1',
    requirement_run_id: 'reqrun-1',
    document_id: 'doc-1',
    status: 'completed',
    error_code: null,
    error_message: null,
    created_at: '2026-08-27 09:00:00',
    updated_at: '2026-08-27 09:00:01',
    result_json: {
      result_version: '1',
      rubric_version: '1',
      scoring_run_id: 'scorerun-1',
      requirement_run_id: 'reqrun-1',
      document_id: 'doc-1',
      status: 'ok',
      items: [
        {
          item_name: '开放接口能力',
          category: 'uncategorized',
          score_value: 20,
          status: 'needs_review',
          explanation: '评分项：开放接口能力 20 分，需提供接口清单。',
          required_evidence: ['referenced tender text'],
          source_refs: [
            {
              document_id: 'doc-1',
              page_number: 1,
              block_id: 'block-1',
              quote: '评分项：开放接口能力 20 分，需提供接口清单。',
            },
          ],
        },
      ],
      summary: { item_count: 1, total_score: 20 },
      error_code: null,
      error_message: null,
    },
    ...overrides,
  };
}


describe('api helpers', () => {
  it('builds query strings without empty values', () => {
    expect(
      buildQueryString({
        project_id: 'project-1',
        top_k: 5,
        unused: '',
        skip: null,
      }),
    ).toBe('?project_id=project-1&top_k=5');
  });

  it('normalizes HTTP errors', async () => {
    const response = new Response(
      JSON.stringify({
        code: 'DOCUMENT_NOT_FOUND',
        message: 'document was not found',
        request_id: 'req-123',
      }),
      {
        status: 404,
        headers: {
          'content-type': 'application/json',
          'x-request-id': 'req-123',
        },
      },
    );

    await expect(readJsonResponse(response)).rejects.toMatchObject({
      name: 'ApiError',
      status: 404,
      code: 'DOCUMENT_NOT_FOUND',
      requestId: 'req-123',
    });
  });
});

describe('requirement runs', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('creates a run with the current document and preserves the backend result', async () => {
    const calls: Array<{
      url: string;
      method: string | undefined;
      idempotencyKey: string | null;
      body: unknown;
    }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        calls.push({
          url: String(input),
          method: init?.method,
          idempotencyKey: new Headers(init?.headers).get('Idempotency-Key'),
          body: init?.body,
        });
        return jsonResponse({
          result: {
            requirements: [{ requirement_text: '项目实施必须在30日内完成' }],
            validation_issues: [],
            status: 'completed',
            error_code: null,
            error_message: null,
            run_metadata: { model_name: 'deterministic-requirement-llm' },
          },
          requirement_run: {
            run_id: 'reqrun-1',
            project_id: 'proj-a',
            document_id: 'doc-1',
            status: 'completed',
            error_code: null,
            error_message: null,
            created_at: '2026-08-27 09:00:00',
            updated_at: '2026-08-27 09:00:01',
            result_json: {
              requirements: [{ requirement_text: '项目实施必须在30日内完成' }],
            },
          },
        });
      }),
    );

    const { data, requestId } = await createApiClient().createRequirementRun(
      'proj-a',
      { document_id: 'doc-1' },
      'ocr-1-requirements',
    );

    expect(calls).toEqual([
      {
        url: '/v1/projects/proj-a/requirement-runs',
        method: 'POST',
        idempotencyKey: 'ocr-1-requirements',
        body: JSON.stringify({ document_id: 'doc-1' }),
      },
    ]);
    expect(data.requirement_run?.run_id).toBe('reqrun-1');
    expect(data.requirement_run?.document_id).toBe('doc-1');
    expect(data.result.requirements).toHaveLength(1);
    expect(requestId).toBe('req-test');
  });
});

describe('listProjectDocuments', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('requests the project scoped path and keeps the backend order', async () => {
    const calls: string[] = [];
    const backendOrder: DocumentListResponse = {
      project: projectPayload,
      documents: [documentPayload('doc-3'), documentPayload('doc-1'), documentPayload('doc-2')],
      total: 3,
    };
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        calls.push(String(input));
        return jsonResponse(backendOrder);
      }),
    );

    const { data, requestId } = await createApiClient().listProjectDocuments('proj-a');

    expect(calls).toEqual(['/v1/projects/proj-a/documents']);
    expect(data.documents.map((document) => document.document_id)).toEqual(['doc-3', 'doc-1', 'doc-2']);
    expect(requestId).toBe('req-test');
  });

  it('encodes the project id instead of leaking a raw path segment', async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        calls.push(String(input));
        return jsonResponse({ project: projectPayload, documents: [], total: 0 });
      }),
    );

    await createApiClient().listProjectDocuments('proj a/b');

    expect(calls).toEqual(['/v1/projects/proj%20a%2Fb/documents']);
  });

  it('surfaces service errors as ApiError so error and empty states stay distinguishable', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          {
            code: 'SERVICE_UNAVAILABLE',
            message: '服务暂时不可用',
            request_id: 'playwright-error-check',
            details: null,
          },
          503,
        ),
      ),
    );

    const caught = await createApiClient()
      .listProjectDocuments('proj-a')
      .catch((error: unknown) => error);

    expect(caught).toBeInstanceOf(ApiError);
    expect(caught).toMatchObject({
      status: 503,
      code: 'SERVICE_UNAVAILABLE',
      requestId: 'playwright-error-check',
    });
  });

  it('maps a missing project to the backend PROJECT_NOT_FOUND code', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          {
            code: 'PROJECT_NOT_FOUND',
            message: 'project was not found',
            request_id: 'req-404',
            details: null,
          },
          404,
        ),
      ),
    );

    const caught = await createApiClient()
      .listProjectDocuments('missing-project-id')
      .catch((error: unknown) => error);

    expect(caught).toMatchObject({ status: 404, code: 'PROJECT_NOT_FOUND' });
  });
});

describe('scoring runs', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('creates a run on the project scoped path and returns the completed result', async () => {
    const calls: { url: string; method?: string; idempotencyKey: string | null; body: unknown }[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        calls.push({
          url: String(input),
          method: init?.method,
          idempotencyKey: new Headers(init?.headers).get('Idempotency-Key'),
          body: init?.body,
        });
        return jsonResponse(scoringRunPayload());
      }),
    );

    const { data } = await createApiClient().createScoringRun(
      'proj-a',
      {
        requirement_run_id: 'reqrun-1',
        model_name: 'deterministic-scoring',
        prompt_version: '2026-08-27',
        max_retries: 0,
      },
      'score-key-1',
    );

    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe('/v1/projects/proj-a/scoring-runs');
    expect(calls[0].method).toBe('POST');
    expect(calls[0].idempotencyKey).toBe('score-key-1');
    expect(data.status).toBe('completed');
    expect(data.result_json?.summary).toEqual({ item_count: 1, total_score: 20 });
    expect(data.result_json?.items[0].source_refs[0].block_id).toBe('block-1');
  });

  it('replays the same run for a duplicate submit with the same idempotency key', async () => {
    const keys: (string | null)[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
        keys.push(new Headers(init?.headers).get('Idempotency-Key'));
        return jsonResponse(scoringRunPayload());
      }),
    );

    const client = createApiClient();
    const payload = {
      requirement_run_id: 'reqrun-1',
      model_name: 'deterministic-scoring',
      prompt_version: '2026-08-27',
    };
    const first = await client.createScoringRun('proj-a', payload, 'score-key-dup');
    const second = await client.createScoringRun('proj-a', payload, 'score-key-dup');

    expect(keys).toEqual(['score-key-dup', 'score-key-dup']);
    expect(second.data.scoring_run_id).toBe(first.data.scoring_run_id);
    expect(second.data.result_json).toEqual(first.data.result_json);
  });

  it('reloads a run by id with the project scope so a refresh restores it', async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        calls.push(String(input));
        return jsonResponse(scoringRunPayload());
      }),
    );

    const { data, requestId } = await createApiClient().getScoringRun('scorerun-1', 'proj-a');

    expect(calls).toEqual(['/v1/scoring-runs/scorerun-1?project_id=proj-a']);
    expect(data.scoring_run_id).toBe('scorerun-1');
    expect(requestId).toBe('req-test');
  });

  it('keeps a failed run distinguishable from an empty result', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          scoringRunPayload({
            status: 'failed',
            error_code: 'PROVIDER_UNAVAILABLE',
            error_message: 'Scoring extraction failed.',
            result_json: {
              result_version: '1',
              rubric_version: '1',
              scoring_run_id: 'scorerun-1',
              requirement_run_id: 'reqrun-1',
              document_id: 'doc-1',
              status: 'failed',
              items: [],
              summary: { item_count: 0, total_score: 0 },
              error_code: 'PROVIDER_UNAVAILABLE',
              error_message: 'Scoring extraction failed.',
            },
          }),
        ),
      ),
    );

    const { data } = await createApiClient().getScoringRun('scorerun-1', 'proj-a');

    expect(data.status).toBe('failed');
    expect(data.error_code).toBe('PROVIDER_UNAVAILABLE');
    expect(data.result_json?.items).toEqual([]);
    expect(data.result_json?.summary).toEqual({ item_count: 0, total_score: 0 });
  });

  it('surfaces an unconfigured scoring service as ApiError', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          {
            code: 'SCORING_SERVICE_ERROR',
            message: 'scoring service is not configured',
            request_id: 'req-503',
            details: null,
          },
          503,
        ),
      ),
    );

    const caught = await createApiClient()
      .createScoringRun('proj-a', {
        requirement_run_id: 'reqrun-1',
        model_name: 'deterministic-scoring',
        prompt_version: '2026-08-27',
      })
      .catch((error: unknown) => error);

    expect(caught).toBeInstanceOf(ApiError);
    expect(caught).toMatchObject({
      status: 503,
      code: 'SCORING_SERVICE_ERROR',
      requestId: 'req-503',
    });
  });

  it('maps a missing requirement run to the backend 404 code', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          {
            code: 'REQUIREMENT_RUN_NOT_FOUND',
            message: 'requirement run was not found',
            request_id: 'req-404',
            details: null,
          },
          404,
        ),
      ),
    );

    const caught = await createApiClient()
      .createScoringRun('proj-a', {
        requirement_run_id: 'reqrun-absent',
        model_name: 'deterministic-scoring',
        prompt_version: '2026-08-27',
      })
      .catch((error: unknown) => error);

    expect(caught).toMatchObject({ status: 404, code: 'REQUIREMENT_RUN_NOT_FOUND' });
  });
});

function ocrTaskPayload(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    task_id: 'ocr-1',
    document_id: 'doc-1',
    project_id: 'proj-a',
    source_parse_task_id: 'parse-1',
    status: 'failed',
    idempotency_key: 'ocr-key',
    attempt_count: 1,
    error_code: 'OCR_PROVIDER_UNAVAILABLE',
    error_message: 'ocr provider is unavailable',
    retryable: true,
    provider_name: 'fake-ocr',
    provider_version: 'test-only',
    created_at: '2026-08-27 09:00:00',
    updated_at: '2026-08-27 09:00:01',
    result_json: null,
    ...overrides,
  };
}

describe('deleteDocument', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('sends DELETE with the project scope', async () => {
    const calls: { url: string; method?: string }[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        calls.push({ url: String(input), method: init?.method });
        return jsonResponse({ deleted: true, document_id: 'doc-1', project_id: 'proj-a' });
      }),
    );

    const { data } = await createApiClient().deleteDocument('doc-1', 'proj-a');

    expect(calls).toEqual([{ url: '/v1/documents/doc-1?project_id=proj-a', method: 'DELETE' }]);
    expect(data).toEqual({ deleted: true, document_id: 'doc-1', project_id: 'proj-a' });
  });

  it('surfaces a missing document as a structured 404 instead of an empty state', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          {
            code: 'DOCUMENT_NOT_FOUND',
            message: 'document was not found',
            request_id: 'req-del-404',
            details: null,
          },
          404,
        ),
      ),
    );

    const caught = await createApiClient()
      .deleteDocument('doc-missing', 'proj-a')
      .catch((error: unknown) => error);

    expect(caught).toBeInstanceOf(ApiError);
    expect(caught).toMatchObject({
      status: 404,
      code: 'DOCUMENT_NOT_FOUND',
      requestId: 'req-del-404',
    });
  });
});

describe('ocr failure and retry', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('posts the failure reason and returns the persisted error code', async () => {
    const calls: { url: string; method?: string; body: unknown }[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        calls.push({ url: String(input), method: init?.method, body: init?.body });
        return jsonResponse({
          document: documentPayload('doc-1'),
          ocr_task: ocrTaskPayload(),
          parsed_document: null,
        });
      }),
    );

    const { data } = await createApiClient().failOcrTask(
      'ocr-1',
      {
        error_code: 'OCR_PROVIDER_UNAVAILABLE',
        error_message: 'ocr provider is unavailable',
        retryable: true,
      },
      'proj-a',
    );

    expect(calls[0].url).toBe('/v1/ocr-tasks/ocr-1:fail?project_id=proj-a');
    expect(calls[0].method).toBe('POST');
    expect(JSON.parse(String(calls[0].body))).toEqual({
      error_code: 'OCR_PROVIDER_UNAVAILABLE',
      error_message: 'ocr provider is unavailable',
      retryable: true,
    });
    expect(data.ocr_task.status).toBe('failed');
    expect(data.ocr_task.error_code).toBe('OCR_PROVIDER_UNAVAILABLE');
    expect(data.ocr_task.retryable).toBe(true);
  });

  it('retries back to pending and then reports running after a start', async () => {
    const calls: string[] = [];
    const responses = [
      { ...ocrTaskPayload({ status: 'pending', error_code: null, error_message: null }) },
      { ...ocrTaskPayload({ status: 'running', error_code: null, error_message: null }) },
    ];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        calls.push(String(input));
        return jsonResponse({
          document: documentPayload('doc-1'),
          ocr_task: responses[calls.length - 1],
          parsed_document: null,
        });
      }),
    );

    const client = createApiClient();
    const retried = await client.retryOcrTask('ocr-1', 'proj-a');
    const started = await client.startOcrTask('ocr-1', 'proj-a');

    expect(calls).toEqual([
      '/v1/ocr-tasks/ocr-1:retry?project_id=proj-a',
      '/v1/ocr-tasks/ocr-1:start?project_id=proj-a',
    ]);
    expect(retried.data.ocr_task.status).toBe('pending');
    expect(retried.data.ocr_task.error_code).toBeNull();
    expect(started.data.ocr_task.status).toBe('running');
  });

  it('reports a completed retry as succeeded with a parsed document', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse({
          document: { ...documentPayload('doc-1'), status: 'parsed', page_count: 1 },
          ocr_task: ocrTaskPayload({ status: 'succeeded', error_code: null, error_message: null }),
          parsed_document: {
            document: { ...documentPayload('doc-1'), status: 'parsed', page_count: 1 },
            blocks: [
              {
                page_number: 1,
                block_id: 'p1-b1',
                block_type: 'ocr_text',
                text: 'OCR recovered tender clause',
                bounding_box: null,
                parser_name: 'fake-ocr',
                parser_version: 'test-only',
              },
            ],
            tables: [],
          },
        }),
      ),
    );

    const { data } = await createApiClient().completeOcrTask(
      'ocr-1',
      [{ page_number: 1, text: 'OCR recovered tender clause' }],
      'proj-a',
    );

    expect(data.ocr_task.status).toBe('succeeded');
    expect(data.document?.status).toBe('parsed');
    expect(data.parsed_document?.blocks[0].block_type).toBe('ocr_text');
  });

  it('keeps a rejected retry readable as a structured 400', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          {
            code: 'VALIDATION_ERROR',
            message: 'only failed ocr tasks can be retried',
            request_id: 'req-retry-400',
            details: null,
          },
          400,
        ),
      ),
    );

    const caught = await createApiClient()
      .retryOcrTask('ocr-1', 'proj-a')
      .catch((error: unknown) => error);

    expect(caught).toBeInstanceOf(ApiError);
    expect(caught).toMatchObject({
      status: 400,
      code: 'VALIDATION_ERROR',
      requestId: 'req-retry-400',
    });
    expect(String((caught as ApiError).message)).not.toContain('/Users/');
  });

  it('maps a cross project ocr task to the backend 404 code', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          {
            code: 'OCR_TASK_NOT_FOUND',
            message: 'ocr task was not found',
            request_id: 'req-ocr-404',
            details: null,
          },
          404,
        ),
      ),
    );

    const caught = await createApiClient()
      .retryOcrTask('ocr-1', 'proj-b')
      .catch((error: unknown) => error);

    expect(caught).toMatchObject({ status: 404, code: 'OCR_TASK_NOT_FOUND' });
  });
});

describe('project deletion and export', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('deletes a project through the project scoped path', async () => {
    const calls: Array<{ url: string; method: string | undefined }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        calls.push({ url: String(input), method: init?.method });
        return jsonResponse({
          deleted: true,
          project_id: 'proj-a',
          purged: {
            documents: 2,
            blocks: 4,
            tables: 1,
            parse_tasks: 2,
            ocr_tasks: 1,
            requirement_runs: 1,
            scoring_runs: 1,
          },
        });
      }),
    );

    const { data, requestId } = await createApiClient().deleteProject('proj-a');

    expect(calls).toEqual([{ url: '/v1/projects/proj-a', method: 'DELETE' }]);
    expect(data.deleted).toBe(true);
    expect(data.purged.documents).toBe(2);
    expect(requestId).toBe('req-test');
  });

  it('reports a missing project with the structured backend code', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          {
            code: 'PROJECT_NOT_FOUND',
            message: 'project was not found',
            request_id: 'req-project-404',
            details: null,
          },
          404,
        ),
      ),
    );

    const caught = await createApiClient()
      .deleteProject('proj-missing')
      .catch((error: unknown) => error);

    expect(caught).toMatchObject({
      name: 'ApiError',
      status: 404,
      code: 'PROJECT_NOT_FOUND',
      requestId: 'req-project-404',
    });
  });

  it('downloads the export with the filename and content type from the response', async () => {
    const calls: string[] = [];
    const body = JSON.stringify({ schema_version: '1.0', project: { project_id: 'proj-a' } });
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        calls.push(String(input));
        return new Response(body, {
          status: 200,
          headers: {
            'content-type': 'application/json',
            'content-disposition': 'attachment; filename="bid-agent-project-proj-a.json"',
            'x-request-id': 'req-export',
          },
        });
      }),
    );

    const download = await createApiClient().exportProject('proj-a');

    expect(calls).toEqual(['/v1/projects/proj-a/export']);
    expect(download.filename).toBe('bid-agent-project-proj-a.json');
    expect(download.contentType).toContain('application/json');
    expect(download.requestId).toBe('req-export');
    // jsdom's Blob has no text(), so the payload is checked by type and byte length.
    expect(download.blob.type).toContain('application/json');
    expect(download.blob.size).toBe(new TextEncoder().encode(body).length);
  });

  it('falls back to a derived filename when the header is missing', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          new Response('{}', {
            status: 200,
            headers: { 'content-type': 'application/json' },
          }),
      ),
    );

    const download = await createApiClient().exportProject('proj-fallback');

    expect(download.filename).toBe('bid-agent-project-proj-fallback.json');
  });

  it('turns a failed export into the structured error instead of a blob', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          {
            code: 'PROJECT_NOT_FOUND',
            message: 'project was not found',
            request_id: 'req-export-404',
            details: null,
          },
          404,
        ),
      ),
    );

    const caught = await createApiClient()
      .exportProject('proj-missing')
      .catch((error: unknown) => error);

    expect(caught).toMatchObject({
      name: 'ApiError',
      status: 404,
      code: 'PROJECT_NOT_FOUND',
      requestId: 'req-export-404',
    });
    expect(String((caught as ApiError).message)).not.toContain('/Users/');
  });
});

describe('export approval and the audit trail', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('sends the approval secret in the export header when one is provided', async () => {
    const headers: Array<string | null> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
        headers.push(new Headers(init?.headers ?? undefined).get(EXPORT_APPROVAL_HEADER));
        return new Response('{}', {
          status: 200,
          headers: { 'content-type': 'application/json' },
        });
      }),
    );

    await createApiClient().exportProject('proj-private', '  approval-token-for-tests  ');

    // The secret is trimmed and sent as a header, never as a query parameter.
    expect(headers).toEqual(['approval-token-for-tests']);
  });

  it('omits the approval header when no secret is entered', async () => {
    const headers: Array<string | null> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
        headers.push(new Headers(init?.headers ?? undefined).get(EXPORT_APPROVAL_HEADER));
        return new Response('{}', {
          status: 200,
          headers: { 'content-type': 'application/json' },
        });
      }),
    );

    await createApiClient().exportProject('proj-a');
    await createApiClient().exportProject('proj-a', '   ');

    expect(headers).toEqual([null, null]);
  });

  it('surfaces an export approval denial as a structured error with no artifact', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(
          {
            code: 'EXPORT_APPROVAL_REQUIRED',
            message: 'export approval is required before export can proceed.',
            request_id: 'req-export-denied',
            details: null,
          },
          403,
        ),
      ),
    );

    const caught = await createApiClient()
      .exportProject('proj-private')
      .catch((error: unknown) => error);

    expect(caught).toMatchObject({
      name: 'ApiError',
      status: 403,
      code: 'EXPORT_APPROVAL_REQUIRED',
      requestId: 'req-export-denied',
    });
    expect(caught).not.toHaveProperty('blob');
  });

  it('reads the audit trail through the project scoped path', async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        calls.push(String(input));
        return jsonResponse({
          project_id: 'proj-a',
          events: [
            {
              event_id: 'audit-1',
              project_id: 'proj-a',
              request_id: 'req-delete',
              actor: 'unauthenticated-api-client',
              action: 'PROJECT_DELETE',
              result: 'SUCCEEDED',
              deployment_mode: 'PUBLIC_DEMO',
              data_level: 'PUBLIC',
              detail: { purged_documents: 2 },
              created_at: '2026-08-27 10:00:00',
              updated_at: '2026-08-27 10:00:00',
              archived: true,
            },
          ],
          total: 1,
        });
      }),
    );

    const { data } = await createApiClient().listProjectAuditEvents('proj-a');

    expect(calls).toEqual(['/v1/projects/proj-a/audit-events']);
    expect(data.total).toBe(1);
    expect(data.events[0].action).toBe('PROJECT_DELETE');
    expect(data.events[0].detail.purged_documents).toBe(2);
    // An archived delete record must still arrive, flagged as cold storage.
    expect(data.events[0].archived).toBe(true);
  });
});
