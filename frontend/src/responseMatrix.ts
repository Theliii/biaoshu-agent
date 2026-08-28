import type {
  MatrixResponseStatus,
  RequirementReviewStatus,
  ResponseMatrixItem,
  RuleResult,
  RuleStatus,
} from './types';

/**
 * The review state machine, mirroring `domain.requirements.REVIEW_TRANSITIONS`.
 *
 * The UI only uses it to decide which buttons to offer; the backend re-validates every
 * transition, so a stale tab can never push an illegal move through.
 */
export const REVIEW_TRANSITIONS: Record<RequirementReviewStatus, RequirementReviewStatus[]> = {
  DRAFT: ['NEEDS_REVIEW'],
  NEEDS_REVIEW: ['APPROVED', 'REJECTED'],
  APPROVED: ['NEEDS_REVIEW'],
  REJECTED: ['DRAFT'],
};

export const REVIEW_STATUS_FILTERS: readonly (RequirementReviewStatus | 'ALL')[] = [
  'ALL',
  'DRAFT',
  'NEEDS_REVIEW',
  'APPROVED',
  'REJECTED',
];

const REVIEW_STATUS_LABELS: Record<RequirementReviewStatus, string> = {
  DRAFT: '草稿',
  NEEDS_REVIEW: '待复核',
  APPROVED: '已通过',
  REJECTED: '已驳回',
};

const RULE_STATUS_LABELS: Record<RuleStatus, string> = {
  PASS: '通过',
  FAIL: '不通过',
  NEEDS_REVIEW: '需人工复核',
  NOT_APPLICABLE: '不适用',
};

const VALIDATION_STATUS_LABELS: Record<MatrixResponseStatus, string> = {
  DRAFT: '未校验',
  PASS: '通过',
  FAIL: '不通过',
  NEEDS_REVIEW: '需人工复核',
};

export function allowedReviewActions(
  status: RequirementReviewStatus,
): RequirementReviewStatus[] {
  return REVIEW_TRANSITIONS[status];
}

export function reviewStatusLabel(status: RequirementReviewStatus): string {
  return REVIEW_STATUS_LABELS[status];
}

export function ruleStatusLabel(status: RuleStatus): string {
  return RULE_STATUS_LABELS[status];
}

export function validationStatusLabel(status: MatrixResponseStatus): string {
  return VALIDATION_STATUS_LABELS[status];
}

/** Count rule verdicts by status so a row can show a verdict summary without a modal. */
export function summarizeRuleResults(results: RuleResult[]): Record<RuleStatus, number> {
  const summary: Record<RuleStatus, number> = {
    PASS: 0,
    FAIL: 0,
    NEEDS_REVIEW: 0,
    NOT_APPLICABLE: 0,
  };
  for (const result of results) {
    summary[result.status] += 1;
  }
  return summary;
}

export function filterByReviewStatus(
  items: ResponseMatrixItem[],
  status: RequirementReviewStatus | 'ALL',
): ResponseMatrixItem[] {
  if (status === 'ALL') return items;
  return items.filter((item) => item.review_status === status);
}
