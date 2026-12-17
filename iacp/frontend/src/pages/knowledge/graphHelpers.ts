import type { GraphNode } from '../../types';

/** 图属性值可能是数字/数组，统一转成可渲染文本 */
export function graphValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '-';
  if (Array.isArray(value)) return value.join(', ');
  return String(value);
}

/** 图节点展示名：不同实体把可读字段放在不同属性上，按优先级取第一个 */
export function graphNodeLabel(node: GraphNode): string {
  const p = node.properties || {};
  const candidate =
    p.name ??
    p.title ??
    p.path ??
    p.concept_id ??
    p.article_id ??
    p.project_id ??
    p.task_id ??
    p.subtask_id;
  if (typeof candidate === 'string' && candidate.trim()) return candidate;
  if (typeof candidate === 'number') return String(candidate);
  return node.labels?.[0] || '节点';
}
