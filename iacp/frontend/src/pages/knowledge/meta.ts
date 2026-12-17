import type { KnowledgeIssueType, KnowledgeVisibility } from '../../types';

/** 知识条目单页条数：与后端 limit 上限（200）对齐 */
export const ARTICLE_PAGE_SIZE = 200;

/** 质量检测可选扫描上限：控制单次开销 */
export const QUALITY_LIMITS = [
  { value: 100, label: '扫描 100 条' },
  { value: 500, label: '扫描 500 条' },
  { value: 1000, label: '扫描 1000 条' },
  { value: 2000, label: '扫描 2000 条' },
];

export const visibilityMeta: Record<KnowledgeVisibility, { label: string; color: string }> = {
  private: { label: '私有', color: 'default' },
  project: { label: '项目可见', color: 'blue' },
  team: { label: '团队可见', color: 'purple' },
  public: { label: '公开', color: 'green' },
};

export const issueMeta: Record<KnowledgeIssueType, { label: string; color: string }> = {
  empty_content: { label: '空内容', color: 'red' },
  too_short: { label: '内容过短', color: 'orange' },
  duplicate: { label: '内容重复', color: 'gold' },
  suspicious_instruction: { label: '疑似注入指令', color: 'volcano' },
  possible_secret: { label: '疑似密钥', color: 'magenta' },
};
