import { describe, expect, it } from 'vitest';
import type { DocumentParseResponse, DocumentRecord, ParseTaskRecord, ParsedDocument } from './types';
import {
  describeDocumentParseOutcome,
  describeDocumentStructureOutcome,
  describeParsePanelNote,
  isCurrentDocumentResponse,
  isCurrentParsedDocument,
} from './documentParseState';

function documentRecord(overrides: Partial<DocumentRecord> = {}): DocumentRecord {
  return {
    document_id: 'doc-1',
    project_id: 'proj-1',
    filename: 'scan.pdf',
    mime_type: 'application/pdf',
    file_type: 'pdf',
    checksum: 'checksum-1',
    size_bytes: 1024,
    status: 'uploaded',
    page_count: 2,
    parser_name: 'parser',
    parser_version: '1.0.0',
    ...overrides,
  };
}

function parseTask(overrides: Partial<ParseTaskRecord> = {}): ParseTaskRecord {
  return {
    task_id: 'parse-1',
    document_id: 'doc-1',
    project_id: 'proj-1',
    status: 'failed',
    idempotency_key: 'parse-key',
    attempt_count: 1,
    error_type: 'OCR_REQUIRED',
    error_message: 'PDF contains image-only pages and requires OCR',
    retryable: true,
    parser_name: 'parser',
    parser_version: '1.0.0',
    ...overrides,
  };
}

function parsedDocument(overrides: Partial<ParsedDocument> = {}): ParsedDocument {
  return {
    document: documentRecord({ status: 'parsed' }),
    blocks: [],
    tables: [],
    ...overrides,
  };
}

describe('document parse state helpers', () => {
  it('marks OCR-required parse failures as a warning instead of a successful empty parse', () => {
    const response: DocumentParseResponse = {
      document: documentRecord({ status: 'ocr_required' }),
      parse_task: parseTask(),
      parsed_document: null,
    };

    expect(describeDocumentParseOutcome(response)).toEqual({
      tone: 'warning',
      title: 'OCR_REQUIRED',
      message: 'PDF contains image-only pages and requires OCR',
    });
  });

  it('keeps block and table reads on non-parsed documents in a warning state', () => {
    expect(describeDocumentStructureOutcome(documentRecord({ status: 'ocr_required' }), 'blocks', 0)).toEqual({
      tone: 'warning',
      title: 'OCR_REQUIRED',
      message: '该文档当前需要先完成 OCR，才能读取 blocks。',
    });
  });

  it('describes the OCR reparse note once parsed content is available again', () => {
    expect(describeParsePanelNote(parseTask({ error_type: 'OCR_REQUIRED', error_message: 'OCR needed' }), parsedDocument())).toBe(
      'OCR 已完成，文档已重新解析，当前得到 0 个 blocks 和 0 个 tables。',
    );
  });

  it('rejects parsed content from another document or a non-parsed document', () => {
    expect(isCurrentParsedDocument(parsedDocument(), documentRecord({ document_id: 'doc-2' }))).toBe(false);
    expect(isCurrentParsedDocument(parsedDocument({ document: documentRecord({ status: 'ocr_required' }) }), documentRecord())).toBe(
      false,
    );
    expect(isCurrentParsedDocument(parsedDocument(), documentRecord())).toBe(true);
  });

  it('accepts only the latest response for the expected document', () => {
    const document = documentRecord();
    expect(isCurrentDocumentResponse(document, 'doc-1', 4, 4)).toBe(true);
    expect(isCurrentDocumentResponse(document, 'doc-1', 3, 4)).toBe(false);
    expect(isCurrentDocumentResponse(documentRecord({ document_id: 'doc-2' }), 'doc-1', 4, 4)).toBe(false);
  });
});
