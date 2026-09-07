import type { EvidenceReference, RequirementItem, ResponseMatrixItem, RuleResult } from './types';
import { ruleStatusLabel, validationStatusLabel } from './responseMatrix';

export interface AiCodegenCardInput {
  requirement: RequirementItem;
  matrixItem: ResponseMatrixItem;
}

function formatEvidence(refs: EvidenceReference[]): string {
  if (refs.length === 0) {
    return '- 暂无证据引用，请先补充可追溯来源。';
  }
  return refs
    .map(
      (ref, index) =>
        `- [${index + 1}] ${ref.document_id} / p${ref.page_number} / ${ref.block_id}: ${ref.quote}`,
    )
    .join('\n');
}

function formatRuleResults(results: RuleResult[]): string {
  if (results.length === 0) {
    return '- 尚未运行规则校验。';
  }
  return results
    .map((result) => `- ${result.rule_code}: ${ruleStatusLabel(result.status)}。${result.message}`)
    .join('\n');
}

export function buildAiCodegenPrompt({ requirement, matrixItem }: AiCodegenCardInput): string {
  const currentResponse = matrixItem.response_text.trim() || '暂无响应草稿。';
  const expectedValue =
    requirement.expected_value === null || requirement.expected_value === ''
      ? '未指定'
      : String(requirement.expected_value);
  const operator = requirement.operator ?? '未指定';
  const unit = requirement.unit ?? '未指定';

  return [
    '# ai-codegen',
    '',
    '你是资深工程师。请根据下面卡片内容生成可落地的代码修改方案和代码补丁。',
    '',
    '## 输出要求',
    '- 先说明将修改哪些文件和关键理由。',
    '- 生成最小必要代码，不引入无关依赖。',
    '- 保留证据引用，不编造业务结论。',
    '- 如果证据不足，请明确列出阻塞点，不要硬编码假数据。',
    '',
    '## 卡片内容',
    `- 需求 ID: ${requirement.requirement_id}`,
    `- 矩阵项 ID: ${matrixItem.matrix_item_id}`,
    `- 标题: ${requirement.title}`,
    `- 类型: ${requirement.requirement_type}`,
    `- 分类: ${requirement.category ?? '未分类'}`,
    `- 强制项: ${requirement.mandatory ? '是' : '否'}`,
    `- 参数: ${requirement.parameter_name ?? '未指定'}`,
    `- 期望值: ${operator} ${expectedValue} ${unit}`.trim(),
    '',
    '## 需求正文',
    requirement.normalized_text,
    '',
    '## 当前响应草稿',
    currentResponse,
    '',
    `## 规则校验：${validationStatusLabel(matrixItem.validation_status)}`,
    formatRuleResults(matrixItem.rule_results),
    '',
    '## 证据引用',
    formatEvidence(matrixItem.evidence.length > 0 ? matrixItem.evidence : requirement.evidence),
  ].join('\n');
}

