import { describe, expect, it } from 'vitest';
import type { RequirementItem, ResponseMatrixItem } from './types';
import { buildAiCodegenPrompt } from './aiCodegen';

function requirement(overrides: Partial<RequirementItem> = {}): RequirementItem {
  return {
    requirement_id: 'req-a',
    project_id: 'proj-a',
    requirement_run_id: 'run-a',
    document_id: 'doc-a',
    requirement_type: 'technical',
    title: '接口响应时间',
    normalized_text: '系统接口平均响应时间应不超过 200ms。',
    mandatory: true,
    category: '性能',
    parameter_name: '响应时间',
    expected_value: 200,
    operator: '<=',
    unit: 'ms',
    evidence: [
      {
        document_id: 'doc-a',
        page_number: 3,
        block_id: 'block-a',
        quote: '平均响应时间应不超过 200ms',
      },
    ],
    confidence: 0.92,
    review_status: 'DRAFT',
    ...overrides,
  };
}

function matrixItem(overrides: Partial<ResponseMatrixItem> = {}): ResponseMatrixItem {
  return {
    matrix_item_id: 'matrix-a',
    project_id: 'proj-a',
    requirement_id: 'req-a',
    response_text: '已在 API 网关加入延迟指标采集。',
    response_status: 'DRAFT',
    evidence: [],
    validation_status: 'NEEDS_REVIEW',
    rule_results: [
      {
        rule_code: 'technical_parameter_complete',
        status: 'NEEDS_REVIEW',
        message: 'response needs manual verification',
      },
    ],
    review_status: 'DRAFT',
    review_comment: null,
    reviewer_id: null,
    version: 1,
    ...overrides,
  };
}

describe('buildAiCodegenPrompt', () => {
  it('turns card content into a structured codegen prompt', () => {
    const prompt = buildAiCodegenPrompt({
      requirement: requirement(),
      matrixItem: matrixItem(),
    });

    expect(prompt).toContain('# ai-codegen');
    expect(prompt).toContain('- 需求 ID: req-a');
    expect(prompt).toContain('- 矩阵项 ID: matrix-a');
    expect(prompt).toContain('系统接口平均响应时间应不超过 200ms。');
    expect(prompt).toContain('已在 API 网关加入延迟指标采集。');
    expect(prompt).toContain('technical_parameter_complete: 需人工复核');
    expect(prompt).toContain('doc-a / p3 / block-a');
  });

  it('uses matrix evidence before requirement evidence', () => {
    const prompt = buildAiCodegenPrompt({
      requirement: requirement(),
      matrixItem: matrixItem({
        evidence: [
          {
            document_id: 'doc-response',
            page_number: 8,
            block_id: 'block-response',
            quote: '响应方案已承诺采集 p95 延迟',
          },
        ],
      }),
    });

    expect(prompt).toContain('doc-response / p8 / block-response');
    expect(prompt).not.toContain('doc-a / p3 / block-a');
  });

  it('marks missing response and evidence as blockers', () => {
    const prompt = buildAiCodegenPrompt({
      requirement: requirement({ evidence: [] }),
      matrixItem: matrixItem({ response_text: '', rule_results: [] }),
    });

    expect(prompt).toContain('暂无响应草稿。');
    expect(prompt).toContain('尚未运行规则校验。');
    expect(prompt).toContain('暂无证据引用，请先补充可追溯来源。');
  });
});

