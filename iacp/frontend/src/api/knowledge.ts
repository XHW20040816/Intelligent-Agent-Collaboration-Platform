import { api, LONG_RUNNING_TIMEOUT } from './client';

import type {
  GraphFileImpactResult,
  GraphProjectResult,
  GraphRebuildResult,
  GraphRelatedResult,
  GraphTaskResult,
  GraphTraceResult,
  KnowledgeArticle,
  KnowledgeQualityReport,
  KnowledgeVisibility,
} from '../types';

/**
 * 四层知识体系：RAG 证据、LLMWiki 知识条目、Ontology 业务概念、
 * Neo4j 图投影（派生索引，可重建）。
 */
export const knowledgeApi = {
  stats: () => api.get('/knowledge/stats').then((r) => r.data),
  documents: (offset = 0, limit = 50) =>
    api.get('/knowledge/documents', { params: { offset, limit } }).then((r) => r.data),
  search: (q: string, topK = 5, agentType?: string) =>
    api
      .get('/knowledge/search', { params: { q, top_k: topK, agent_type: agentType } })
      .then((r) => r.data),
  clear: () => api.post('/knowledge/clear').then((r) => r.data),
  organize: (topN = 10) =>
    api
      .post('/knowledge/organize', { top_n: topN }, { timeout: LONG_RUNNING_TIMEOUT })
      .then((r) => r.data),
  articles: (offset = 0, limit = 50) =>
    api.get('/knowledge/articles', { params: { offset, limit } }).then((r) => r.data),
  articleGet: (id: string) => api.get(`/knowledge/articles/${id}`).then((r) => r.data),
  articleDelete: (id: string) => api.delete(`/knowledge/articles/${id}`).then((r) => r.data),
  // 可见性：private / project / team / public（仅条目所有者与管理员可改）
  articleVisibility: (
    id: string,
    data: { visibility: KnowledgeVisibility; project_id?: string | null; team_id?: string | null },
  ) => api.patch(`/knowledge/articles/${id}`, data).then((r) => r.data as KnowledgeArticle),
  // 质量报告：默认只扫描最近 500 条，limit 可调（1–5000）
  quality: (limit = 500) =>
    api
      .get('/knowledge/quality', { params: { limit } })
      .then((r) => r.data as KnowledgeQualityReport),
  ontology: () => api.get('/knowledge/ontology').then((r) => r.data),
  ontologyCreate: (data: {
    name: string;
    definition?: string;
    synonyms?: string[];
    domain?: string;
    parent_id?: string | null;
  }) => api.post('/knowledge/ontology', data).then((r) => r.data),
  // Neo4j 图投影是派生索引：未启用或查询失败时后端返回 enabled=false，不阻断主链路
  graphTrace: (conceptId: string, depth = 3) =>
    api
      .get(`/knowledge/graph/concepts/${encodeURIComponent(conceptId)}`, { params: { depth } })
      .then((r) => r.data as GraphTraceResult),
  graphProject: (projectId: string) =>
    api
      .get(`/knowledge/graph/projects/${encodeURIComponent(projectId)}`)
      .then((r) => r.data as GraphProjectResult),
  graphTask: (taskId: string) =>
    api
      .get(`/knowledge/graph/tasks/${encodeURIComponent(taskId)}`)
      .then((r) => r.data as GraphTaskResult),
  // 管理员维护：从 PostgreSQL 全量重建（可能较慢，用长耗时超时）
  graphRebuild: () =>
    api
      .post('/knowledge/graph/rebuild', undefined, { timeout: LONG_RUNNING_TIMEOUT })
      .then((r) => r.data as GraphRebuildResult),
  graphRelated: (conceptA: string, conceptB: string, depth = 4) =>
    api
      .get('/knowledge/graph/related', {
        params: { concept_a: conceptA, concept_b: conceptB, depth },
      })
      .then((r) => r.data as GraphRelatedResult),
  graphFileImpact: (path: string) =>
    api
      .get('/knowledge/graph/files/impact', { params: { path } })
      .then((r) => r.data as GraphFileImpactResult),
  query: (q: string, topK = 5) =>
    api.get('/knowledge/query', { params: { q, top_k: topK } }).then((r) => r.data),
};
