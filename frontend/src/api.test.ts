import { ApiError, buildQueryString, readJsonResponse } from './api';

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
