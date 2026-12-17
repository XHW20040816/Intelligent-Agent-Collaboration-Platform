import { createContext, useContext } from 'react';
import type { FormInstance } from 'antd';

import type { PlatformUser } from '../../api';
import type {
  GraphFileImpactResult,
  GraphProjectResult,
  GraphRebuildResult,
  GraphRelatedResult,
  GraphTaskResult,
  GraphTraceResult,
  KnowledgeArticle,
  KnowledgeQueryResult,
  KnowledgeQualityReport,
  KnowledgeVisibility,
  OntologyConcept,
  Team,
} from '../../types';

/**
 * 知识库页的状态契约：类型 + Context + 取用 Hook 放在一起，
 * 四个 Tab 与三个弹窗都只认这里，不直接碰 Provider 内部实现。
 */

export interface KnowledgeDoc {
  id: string;
  document: string;
  metadata: Record<string, string>;
}

export interface SearchResult {
  document: string;
  metadata: Record<string, string>;
  score: number;
}

export interface KnowledgeStats {
  total_documents: number;
  collection_name: string;
  persist_dir: string;
}

/** 图查询进行中的动作，用来给对应按钮挂 loading，互不干扰 */
export type GraphBusy = '' | 'related' | 'impact' | 'trace' | 'project' | 'task' | 'rebuild';

export interface ShareValues {
  visibility: KnowledgeVisibility;
  project_id?: string;
  team_id?: string;
}

export interface ConceptFormValues {
  name: string;
  definition?: string;
  domain?: string;
  synonyms?: string;
  parent_id?: string | null;
}

/** 四层知识体系的状态与动作集合，由 KnowledgeProvider 一次性提供 */
export interface KnowledgeContextValue {
  // 概览
  stats: KnowledgeStats;
  loading: boolean;
  isAdmin: boolean;

  // 第一层 RAG 证据
  query: string;
  setQuery: (value: string) => void;
  searching: boolean;
  results: SearchResult[];
  docs: KnowledgeDoc[];
  docsLoading: boolean;
  docsTotal: number;
  fetchStats: () => Promise<void>;
  fetchDocuments: () => Promise<void>;
  handleSearch: () => Promise<void>;
  handleClear: () => Promise<void>;

  // 第二层 LLMWiki 知识条目
  articles: KnowledgeArticle[];
  articlesLoading: boolean;
  articlesLoadingMore: boolean;
  articlesTotal: number;
  organizing: boolean;
  articleDetail: KnowledgeArticle | null;
  setArticleDetail: (article: KnowledgeArticle | null) => void;
  fetchArticles: () => Promise<void>;
  loadMoreArticles: () => Promise<void>;
  handleOrganize: () => Promise<void>;
  handleArticleDelete: (id: string) => Promise<void>;
  openArticleDetail: (article: KnowledgeArticle) => Promise<void>;

  // 第三层 Ontology 业务概念
  concepts: OntologyConcept[];
  conceptsLoading: boolean;
  conceptModalOpen: boolean;
  setConceptModalOpen: (open: boolean) => void;
  conceptForm: FormInstance<ConceptFormValues>;
  fetchOntology: () => Promise<void>;
  handleConceptCreate: () => Promise<void>;

  // 事实知识统一查询
  triQuery: string;
  setTriQuery: (value: string) => void;
  triLoading: boolean;
  triResult: KnowledgeQueryResult | null;
  handleTriQuery: () => Promise<void>;

  // 共享 / 可见性
  me: PlatformUser | null;
  teams: Team[];
  myProjects: { id: string; name: string }[];
  shareTarget: KnowledgeArticle | null;
  setShareTarget: (article: KnowledgeArticle | null) => void;
  shareForm: FormInstance<ShareValues>;
  sharing: boolean;
  openShare: (article: KnowledgeArticle) => void;
  handleShare: () => Promise<void>;

  // 知识质量报告
  quality: KnowledgeQualityReport | null;
  qualityLoading: boolean;
  qualityLimit: number;
  setQualityLimit: (limit: number) => void;
  fetchQuality: (limit?: number) => Promise<void>;

  // 第四层 Neo4j 图关联
  graphConceptA: string;
  setGraphConceptA: (value: string) => void;
  graphConceptB: string;
  setGraphConceptB: (value: string) => void;
  graphPath: string;
  setGraphPath: (value: string) => void;
  graphConceptId: string;
  setGraphConceptId: (value: string) => void;
  graphProjectId: string;
  setGraphProjectId: (value: string) => void;
  graphTaskId: string;
  setGraphTaskId: (value: string) => void;
  graphBusy: GraphBusy;
  graphRelated: GraphRelatedResult | null;
  graphImpact: GraphFileImpactResult | null;
  graphTrace: GraphTraceResult | null;
  graphProject: GraphProjectResult | null;
  graphTask: GraphTaskResult | null;
  graphRebuild: GraphRebuildResult | null;
  handleGraphRelated: () => Promise<void>;
  handleGraphImpact: () => Promise<void>;
  handleGraphTrace: () => Promise<void>;
  handleGraphProject: () => Promise<void>;
  handleGraphTask: () => Promise<void>;
  handleGraphRebuild: () => Promise<void>;
}

export const KnowledgeContext = createContext<KnowledgeContextValue | null>(null);

/** 四个 Tab 与三个弹窗都从这里取状态，避免逐层透传几十个 props */
export function useKnowledge(): KnowledgeContextValue {
  const value = useContext(KnowledgeContext);
  if (!value) {
    throw new Error('useKnowledge 必须在 <KnowledgeProvider> 内使用');
  }
  return value;
}
