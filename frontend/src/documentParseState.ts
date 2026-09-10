import type { DocumentParseResponse, DocumentRecord, ParsedDocument } from './types';

export type DocumentFeedbackTone = 'success' | 'warning' | 'error';

export interface DocumentFeedbackSummary {
  tone: DocumentFeedbackTone;
  title: string;
  message: string;
}

export interface ParseTaskSnapshot {
  status: string;
  error_type: string | null;
  error_message: string | null;
}

export function isCurrentParsedDocument(
  parsedDocument: ParsedDocument | null,
  selectedDocument: DocumentRecord | null,
): parsedDocument is ParsedDocument {
  return (
    parsedDocument !== null &&
    selectedDocument !== null &&
    parsedDocument.document.document_id === selectedDocument.document_id &&
    parsedDocument.document.status === 'parsed'
  );
}

export function isCurrentDocumentResponse(
  responseDocument: DocumentRecord | null,
  expectedDocumentId: string,
  requestVersion: number,
  currentRequestVersion: number,
): responseDocument is DocumentRecord {
  return (
    responseDocument !== null &&
    responseDocument.document_id === expectedDocumentId &&
    requestVersion === currentRequestVersion
  );
}

export function describeDocumentParseOutcome(response: DocumentParseResponse): DocumentFeedbackSummary {
  const { parse_task, parsed_document } = response;
  if (parse_task.status === 'failed') {
    if (parse_task.error_type === 'OCR_REQUIRED') {
      return {
        tone: 'warning',
        title: 'OCR_REQUIRED',
        message:
          parse_task.error_message ??
          'PDF contains image-only pages and requires OCR。请先完成 OCR，再重新解析。',
      };
    }
    return {
      tone: 'error',
      title: parse_task.error_type ?? 'DOCUMENT_PARSE_FAILED',
      message: parse_task.error_message ?? '文档解析失败。',
    };
  }

  return {
    tone: 'success',
    title: 'DOCUMENT_PARSED',
    message: parsed_document
      ? `解析完成，得到 ${parsed_document.blocks.length} 个 blocks，${parsed_document.tables.length} 个 tables。`
      : '解析完成，当前未生成结构化正文。',
  };
}

export function describeDocumentStructureOutcome(
  document: DocumentRecord,
  structureName: 'blocks' | 'tables',
  structureCount: number,
): DocumentFeedbackSummary {
  if (document.status === 'parsed') {
    return {
      tone: 'success',
      title: structureName === 'blocks' ? 'BLOCKS_LOADED' : 'TABLES_LOADED',
      message: `${structureCount} 个 ${structureName} 已加载。`,
    };
  }

  if (document.status === 'ocr_required') {
    return {
      tone: 'warning',
      title: 'OCR_REQUIRED',
      message: `该文档当前需要先完成 OCR，才能读取 ${structureName}。`,
    };
  }

  return {
    tone: 'error',
    title: 'DOCUMENT_NOT_READY',
    message: `文档当前状态为 ${document.status}，不能直接读取 ${structureName}。`,
  };
}

export function describeParsePanelNote(
  parseTask: ParseTaskSnapshot | null,
  parsedDocument: ParsedDocument | null,
): string | null {
  if (parseTask?.status === 'failed' && parseTask.error_type === 'OCR_REQUIRED') {
    if (parsedDocument) {
      return `OCR 已完成，文档已重新解析，当前得到 ${parsedDocument.blocks.length} 个 blocks 和 ${parsedDocument.tables.length} 个 tables。`;
    }
    return '当前文档需要先完成 OCR，解析任务还没有生成结构化正文。';
  }

  if (parseTask?.status === 'failed') {
    return parseTask.error_message ? `解析失败：${parseTask.error_message}` : '解析失败，当前没有结构化正文。';
  }

  if (!parsedDocument) {
    return '当前解析任务没有生成结构化正文。';
  }

  return null;
}
