import { describe, expect, it } from 'vitest';
import type { RequirementReviewStatus, ResponseMatrixItem, RuleResult } from './types';
import {
  REVIEW_STATUS_FILTERS,
  allowedReviewActions,
  filterByReviewStatus,
  reviewStatusLabel,
  ruleStatusLabel,
  summarizeRuleResults,
  validationStatusLabel,
} from './responseMatrix';

function matrixItem(overrides: Partial<ResponseMatrixItem> = {}): ResponseMatrixItem {
  return {
    matrix_item_id: 'matrix-a',
    project_id: 'proj-a',
    requirement_id: 'req-a',
    response_text: '',
    response_status: 'DRAFT',
    evidence: [],
    validation_status: 'DRAFT',
    rule_results: [],
    review_status: 'DRAFT',
    review_comment: null,
    reviewer_id: null,
    version: 1,
    ...overrides,
  };
}

function ruleResult(overrides: Partial<RuleResult> = {}): RuleResult {
  return {
    rule_code: 'mandatory_response_required',
    status: 'PASS',
    message: 'the mandatory requirement has a response',
    ...overrides,
  };
}

describe('allowedReviewActions', () => {
  it('offers only the transitions the backend accepts', () => {
    expect(allowedReviewActions('DRAFT')).toEqual(['NEEDS_REVIEW']);
    expect(allowedReviewActions('NEEDS_REVIEW')).toEqual(['APPROVED', 'REJECTED']);
    expect(allowedReviewActions('APPROVED')).toEqual(['NEEDS_REVIEW']);
    expect(allowedReviewActions('REJECTED')).toEqual(['DRAFT']);
  });

  it('never offers a self transition', () => {
    const statuses: RequirementReviewStatus[] = ['DRAFT', 'NEEDS_REVIEW', 'APPROVED', 'REJECTED'];
    for (const status of statuses) {
      expect(allowedReviewActions(status)).not.toContain(status);
    }
  });
});

describe('filterByReviewStatus', () => {
  const items = [
    matrixItem({ matrix_item_id: 'matrix-a', review_status: 'DRAFT' }),
    matrixItem({ matrix_item_id: 'matrix-b', review_status: 'NEEDS_REVIEW' }),
    matrixItem({ matrix_item_id: 'matrix-c', review_status: 'APPROVED' }),
    matrixItem({ matrix_item_id: 'matrix-d', review_status: 'NEEDS_REVIEW' }),
  ];

  it('returns every item for ALL', () => {
    expect(filterByReviewStatus(items, 'ALL')).toHaveLength(4);
  });

  it('keeps only the requested status and preserves order', () => {
    expect(filterByReviewStatus(items, 'NEEDS_REVIEW').map((item) => item.matrix_item_id)).toEqual([
      'matrix-b',
      'matrix-d',
    ]);
  });

  it('returns an empty list when nothing matches', () => {
    expect(filterByReviewStatus(items, 'REJECTED')).toEqual([]);
  });

  it('exposes ALL plus every review status as a filter option', () => {
    expect(REVIEW_STATUS_FILTERS).toEqual(['ALL', 'DRAFT', 'NEEDS_REVIEW', 'APPROVED', 'REJECTED']);
  });
});

describe('summarizeRuleResults', () => {
  it('counts zero for every status when validation has not run', () => {
    expect(summarizeRuleResults([])).toEqual({
      PASS: 0,
      FAIL: 0,
      NEEDS_REVIEW: 0,
      NOT_APPLICABLE: 0,
    });
  });

  it('counts each verdict independently', () => {
    const summary = summarizeRuleResults([
      ruleResult({ rule_code: 'mandatory_response_required', status: 'FAIL' }),
      ruleResult({ rule_code: 'evidence_required', status: 'FAIL' }),
      ruleResult({ rule_code: 'technical_parameter_complete', status: 'NEEDS_REVIEW' }),
      ruleResult({ rule_code: 'deleted_source_invalid', status: 'NOT_APPLICABLE' }),
      ruleResult({ rule_code: 'unsupported_claim_requires_review', status: 'PASS' }),
    ]);
    expect(summary).toEqual({ PASS: 1, FAIL: 2, NEEDS_REVIEW: 1, NOT_APPLICABLE: 1 });
  });
});

describe('status labels', () => {
  it('renders a label for every review status', () => {
    expect(reviewStatusLabel('DRAFT')).toBe('草稿');
    expect(reviewStatusLabel('NEEDS_REVIEW')).toBe('待复核');
    expect(reviewStatusLabel('APPROVED')).toBe('已通过');
    expect(reviewStatusLabel('REJECTED')).toBe('已驳回');
  });

  it('renders a label for every rule status', () => {
    expect(ruleStatusLabel('PASS')).toBe('通过');
    expect(ruleStatusLabel('FAIL')).toBe('不通过');
    expect(ruleStatusLabel('NEEDS_REVIEW')).toBe('需人工复核');
    expect(ruleStatusLabel('NOT_APPLICABLE')).toBe('不适用');
  });

  it('distinguishes an unvalidated item from a passing one', () => {
    expect(validationStatusLabel('DRAFT')).toBe('未校验');
    expect(validationStatusLabel('PASS')).toBe('通过');
    expect(validationStatusLabel('FAIL')).toBe('不通过');
    expect(validationStatusLabel('NEEDS_REVIEW')).toBe('需人工复核');
  });
});
