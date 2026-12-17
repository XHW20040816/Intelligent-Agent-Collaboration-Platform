import { useEffect, useState, type ReactNode } from 'react';
import { App, Form } from 'antd';

import { knowledgeApi, projectApi, teamApi, tokenStore, userApi } from '../../api';
import type { PlatformUser } from '../../api';
import { apiErrorMessage } from '../../utils/apiError';
import type {
  GraphFileImpactResult,
  GraphProjectResult,
  GraphRebuildResult,
  GraphRelatedResult,
  GraphTaskResult,
  GraphTraceResult,
  KnowledgeArticle,
  KnowledgeQualityReport,
  KnowledgeQueryResult,
  OntologyConcept,
  Team,
} from '../../types';

import { KnowledgeContext } from './context';
import type {
  ConceptFormValues,
  GraphBusy,
  KnowledgeContextValue,
  KnowledgeDoc,
  KnowledgeStats,
  SearchResult,
  ShareValues,
} from './context';
import { ARTICLE_PAGE_SIZE } from './meta';

/**
 * 四层知识体系的数据与动作都在这里：四组 fetch、跨层联动（整理知识后刷新条目与概念）、
 * 图投影六个查询、共享可见性与质量报告。
 *
 * Tab 组件只消费 context，不再各自持有 useEffect，改一个 Tab 不会牵动另一个。
 */
export function KnowledgeProvider({ children }: { children: ReactNode }) {
  const [stats, setStats] = useState<KnowledgeStats>({
    total_documents: 0,
    collection_name: 'iacp_knowledge',
    persist_dir: '',
  });
  const [loading, setLoading] = useState(true);

  // RAG 证据层
  const [query, setQuery] = useState('');
  const [searching, setSearching] = useState(false);
  const [results, setResults] = useState<SearchResult[]>([]);
  const [docs, setDocs] = useState<KnowledgeDoc[]>([]);
  const [docsLoading, setDocsLoading] = useState(false);
  const [docsTotal, setDocsTotal] = useState(0);

  // LLMWiki 知识整理层
  const [articles, setArticles] = useState<KnowledgeArticle[]>([]);
  const [articlesLoading, setArticlesLoading] = useState(false);
  const [articlesLoadingMore, setArticlesLoadingMore] = useState(false);
  const [articlesTotal, setArticlesTotal] = useState(0);
  const [organizing, setOrganizing] = useState(false);
  const [articleDetail, setArticleDetail] = useState<KnowledgeArticle | null>(null);

  // Ontology 业务本体层
  const [concepts, setConcepts] = useState<OntologyConcept[]>([]);
  const [conceptsLoading, setConceptsLoading] = useState(false);
  const [conceptModalOpen, setConceptModalOpen] = useState(false);
  const [conceptForm] = Form.useForm<ConceptFormValues>();

  // 事实知识统一查询（RAG / LLMWiki / Ontology；Neo4j 图关联由意图解析注入）
  const [triQuery, setTriQuery] = useState('');
  const [triLoading, setTriLoading] = useState(false);
  const [triResult, setTriResult] = useState<KnowledgeQueryResult | null>(null);

  // 可见性共享：只能共享给自己有权限的项目 / 本人所属团队
  const [me, setMe] = useState<PlatformUser | null>(null);
  const [teams, setTeams] = useState<Team[]>([]);
  const [myProjects, setMyProjects] = useState<{ id: string; name: string }[]>([]);
  const [shareTarget, setShareTarget] = useState<KnowledgeArticle | null>(null);
  const [shareForm] = Form.useForm<ShareValues>();
  const [sharing, setSharing] = useState(false);

  // 知识质量报告：默认扫描最近 500 条，避免拖库
  const [quality, setQuality] = useState<KnowledgeQualityReport | null>(null);
  const [qualityLoading, setQualityLoading] = useState(false);
  const [qualityLimit, setQualityLimit] = useState(500);

  // Neo4j 图关联（第四层）：只读查询，未启用或查询失败时后端返回 enabled=false
  const [graphConceptA, setGraphConceptA] = useState('');
  const [graphConceptB, setGraphConceptB] = useState('');
  const [graphPath, setGraphPath] = useState('');
  const [graphBusy, setGraphBusy] = useState<GraphBusy>('');
  const [graphRelated, setGraphRelated] = useState<GraphRelatedResult | null>(null);
  const [graphImpact, setGraphImpact] = useState<GraphFileImpactResult | null>(null);
  const [graphConceptId, setGraphConceptId] = useState('');
  const [graphTrace, setGraphTrace] = useState<GraphTraceResult | null>(null);
  const [graphProjectId, setGraphProjectId] = useState('');
  const [graphProject, setGraphProject] = useState<GraphProjectResult | null>(null);
  const [graphTaskId, setGraphTaskId] = useState('');
  const [graphTask, setGraphTask] = useState<GraphTaskResult | null>(null);
  const [graphRebuild, setGraphRebuild] = useState<GraphRebuildResult | null>(null);

  const { message } = App.useApp();
  const isAdmin = tokenStore.getUser()?.role === 'admin';

  const fetchStats = async () => {
    setLoading(true);
    try {
      const data = await knowledgeApi.stats();
      setStats(data);
    } catch {
      message.error('获取知识库统计失败');
    } finally {
      setLoading(false);
    }
  };

  const fetchDocuments = async () => {
    setDocsLoading(true);
    try {
      const data = await knowledgeApi.documents(0, 200);
      setDocs(data.items || []);
      setDocsTotal(data.total || 0);
    } catch {
      message.error('获取证据列表失败');
    } finally {
      setDocsLoading(false);
    }
  };

  const fetchArticles = async () => {
    setArticlesLoading(true);
    try {
      const data = await knowledgeApi.articles(0, ARTICLE_PAGE_SIZE);
      setArticles(data.items || []);
      setArticlesTotal(data.total || 0);
    } catch {
      message.error('获取知识条目失败');
    } finally {
      setArticlesLoading(false);
    }
  };

  // 共享放开后可见条目会超过单页上限，必须能继续翻，否则"总数 500、只显示 200"
  const loadMoreArticles = async () => {
    setArticlesLoadingMore(true);
    try {
      const data = await knowledgeApi.articles(articles.length, ARTICLE_PAGE_SIZE);
      setArticles((prev) => [...prev, ...(data.items || [])]);
      setArticlesTotal(data.total || 0);
    } catch {
      message.error('加载更多知识条目失败');
    } finally {
      setArticlesLoadingMore(false);
    }
  };

  const fetchOntology = async () => {
    setConceptsLoading(true);
    try {
      const data = await knowledgeApi.ontology();
      setConcepts(data.concepts || []);
    } catch {
      message.error('获取业务本体失败');
    } finally {
      setConceptsLoading(false);
    }
  };

  // 首次加载四个分区，函数在组件内定义但只执行一次
  useEffect(() => {
    fetchStats();
    fetchDocuments();
    fetchArticles();
    fetchOntology();
    // 共享弹窗需要"我是谁 / 我属于哪个团队 / 我能用哪些项目"
    (async () => {
      try {
        const [profile, teamList, projectList] = await Promise.all([
          userApi.me(),
          teamApi.list(),
          projectApi.list(1, 100),
        ]);
        setMe(profile);
        setTeams(teamList.items || []);
        setMyProjects(
          (projectList.items || []).map((p: { id: string; name: string }) => ({
            id: p.id,
            name: p.name,
          })),
        );
      } catch {
        // 团队/项目列表拉取失败不阻塞知识浏览：共享弹窗此时给出手动提示
        setTeams([]);
        setMyProjects([]);
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const fetchQuality = async (limit = qualityLimit) => {
    setQualityLoading(true);
    try {
      const data = await knowledgeApi.quality(limit);
      setQuality(data);
    } catch {
      message.error('获取知识质量报告失败');
    } finally {
      setQualityLoading(false);
    }
  };

  const handleSearch = async () => {
    if (!query.trim()) return;
    setSearching(true);
    try {
      const data = await knowledgeApi.search(query.trim());
      setResults(data.results || []);
    } catch {
      message.error('检索失败');
      setResults([]);
    } finally {
      setSearching(false);
    }
  };

  const handleClear = async () => {
    try {
      const data = await knowledgeApi.clear();
      message.success(`已清空 ${data.deleted} 条证据`);
      fetchStats();
      fetchDocuments();
      setResults([]);
    } catch {
      message.error('清空失败');
    }
  };

  const handleOrganize = async () => {
    setOrganizing(true);
    try {
      const data = await knowledgeApi.organize(10);
      message.success(`整理完成，生成 ${data.created} 条知识条目`);
      fetchArticles();
      fetchOntology();
    } catch {
      message.error('知识整理失败（需已注册可用模型 Agent）');
    } finally {
      setOrganizing(false);
    }
  };

  const handleArticleDelete = async (id: string) => {
    try {
      await knowledgeApi.articleDelete(id);
      message.success('已删除知识条目');
      fetchArticles();
    } catch {
      // 共享条目只有所有者能删（后端 404），不要笼统提示"删除失败"
      message.error('删除失败：只有条目所有者可以删除');
    }
  };

  // 列表里的正文可能是摘要视图；打开详情时再拉一次完整条目，失败回退列表数据
  const openArticleDetail = async (article: KnowledgeArticle) => {
    setArticleDetail(article);
    try {
      const full = await knowledgeApi.articleGet(article.id);
      if (full?.id) setArticleDetail(full as KnowledgeArticle);
    } catch {
      // 详情接口失败不打断阅读，保留列表数据
    }
  };

  const openShare = (article: KnowledgeArticle) => {
    setShareTarget(article);
    shareForm.setFieldsValue({
      visibility: article.visibility || 'private',
      project_id: article.project_id || undefined,
      team_id: article.team_id || me?.team_id || undefined,
    });
  };

  const handleShare = async () => {
    if (!shareTarget) return;
    let values: ShareValues;
    try {
      values = await shareForm.validateFields();
    } catch {
      return; // 校验失败，表单自己会标红
    }
    setSharing(true);
    try {
      await knowledgeApi.articleVisibility(shareTarget.id, {
        visibility: values.visibility,
        project_id: values.visibility === 'project' ? values.project_id : null,
        team_id: values.visibility === 'team' ? values.team_id : null,
      });
      message.success('可见范围已更新');
      setShareTarget(null);
      fetchArticles();
    } catch (err) {
      message.error(apiErrorMessage(err, undefined, '更新可见范围失败'));
    } finally {
      setSharing(false);
    }
  };

  const handleConceptCreate = async () => {
    try {
      const values = await conceptForm.validateFields();
      const synonyms = values.synonyms
        ? values.synonyms
            .split(/[,，]/)
            .map((s: string) => s.trim())
            .filter(Boolean)
        : [];
      await knowledgeApi.ontologyCreate({ ...values, synonyms });
      message.success('概念已添加');
      setConceptModalOpen(false);
      conceptForm.resetFields();
      fetchOntology();
    } catch {
      /* 校验失败静默 */
    }
  };

  const handleTriQuery = async () => {
    if (!triQuery.trim()) return;
    setTriLoading(true);
    try {
      const data = await knowledgeApi.query(triQuery.trim());
      setTriResult(data);
    } catch {
      message.error('事实知识查询失败');
      setTriResult(null);
    } finally {
      setTriLoading(false);
    }
  };

  // 图查询失败时后端仍可能返回 200 + enabled=false；只有网络/权限错误才弹提示
  const graphError = (err: unknown, fallback: string) => apiErrorMessage(err, undefined, fallback);

  const handleGraphRelated = async () => {
    const a = graphConceptA.trim();
    const b = graphConceptB.trim();
    if (!a || !b) {
      message.warning('请填写两个概念的 ID');
      return;
    }
    setGraphBusy('related');
    try {
      setGraphRelated(await knowledgeApi.graphRelated(a, b));
    } catch (err) {
      message.error(graphError(err, '关联路径查询失败'));
      setGraphRelated(null);
    } finally {
      setGraphBusy('');
    }
  };

  const handleGraphImpact = async () => {
    const path = graphPath.trim();
    if (!path) {
      message.warning('请填写文件路径');
      return;
    }
    setGraphBusy('impact');
    try {
      setGraphImpact(await knowledgeApi.graphFileImpact(path));
    } catch (err) {
      message.error(graphError(err, '文件影响面查询失败'));
      setGraphImpact(null);
    } finally {
      setGraphBusy('');
    }
  };

  const handleGraphTrace = async () => {
    const conceptId = graphConceptId.trim();
    if (!conceptId) {
      message.warning('请填写 concept_id');
      return;
    }
    setGraphBusy('trace');
    try {
      setGraphTrace(await knowledgeApi.graphTrace(conceptId));
    } catch (err) {
      message.error(graphError(err, '概念追溯失败'));
      setGraphTrace(null);
    } finally {
      setGraphBusy('');
    }
  };

  const handleGraphProject = async () => {
    const projectId = graphProjectId.trim();
    if (!projectId) {
      message.warning('请填写项目 ID');
      return;
    }
    setGraphBusy('project');
    try {
      setGraphProject(await knowledgeApi.graphProject(projectId));
    } catch (err) {
      message.error(graphError(err, '项目概念查询失败'));
      setGraphProject(null);
    } finally {
      setGraphBusy('');
    }
  };

  const handleGraphTask = async () => {
    const taskId = graphTaskId.trim();
    if (!taskId) {
      message.warning('请填写任务 ID');
      return;
    }
    setGraphBusy('task');
    try {
      setGraphTask(await knowledgeApi.graphTask(taskId));
    } catch (err) {
      message.error(graphError(err, '任务血缘查询失败'));
      setGraphTask(null);
    } finally {
      setGraphBusy('');
    }
  };

  // 仅管理员：从 PostgreSQL 全量重建图投影，幂等 MERGE，不会破坏前三层
  const handleGraphRebuild = async () => {
    setGraphBusy('rebuild');
    try {
      const result = await knowledgeApi.graphRebuild();
      setGraphRebuild(result);
      if (result.enabled) {
        message.success(
          `图投影已重建：${result.concepts ?? 0} 个概念 / ${result.tasks ?? 0} 个任务 / ${result.files ?? 0} 个文件`,
        );
      } else {
        message.warning(result.reason || result.error || '图投影未启用，未执行重建');
      }
    } catch (err) {
      message.error(graphError(err, '重建图投影失败'));
    } finally {
      setGraphBusy('');
    }
  };

  // 直接构造对象（不做 memo）：Tab 数量少且都依赖实时状态，缓存反而多一层失效风险
  const value: KnowledgeContextValue = {
    stats,
    loading,
    isAdmin,
    query,
    setQuery,
    searching,
    results,
    docs,
    docsLoading,
    docsTotal,
    fetchStats,
    fetchDocuments,
    handleSearch,
    handleClear,
    articles,
    articlesLoading,
    articlesLoadingMore,
    articlesTotal,
    organizing,
    articleDetail,
    setArticleDetail,
    fetchArticles,
    loadMoreArticles,
    handleOrganize,
    handleArticleDelete,
    openArticleDetail,
    concepts,
    conceptsLoading,
    conceptModalOpen,
    setConceptModalOpen,
    conceptForm,
    fetchOntology,
    handleConceptCreate,
    triQuery,
    setTriQuery,
    triLoading,
    triResult,
    handleTriQuery,
    me,
    teams,
    myProjects,
    shareTarget,
    setShareTarget,
    shareForm,
    sharing,
    openShare,
    handleShare,
    quality,
    qualityLoading,
    qualityLimit,
    setQualityLimit,
    fetchQuality,
    graphConceptA,
    setGraphConceptA,
    graphConceptB,
    setGraphConceptB,
    graphPath,
    setGraphPath,
    graphConceptId,
    setGraphConceptId,
    graphProjectId,
    setGraphProjectId,
    graphTaskId,
    setGraphTaskId,
    graphBusy,
    graphRelated,
    graphImpact,
    graphTrace,
    graphProject,
    graphTask,
    graphRebuild,
    handleGraphRelated,
    handleGraphImpact,
    handleGraphTrace,
    handleGraphProject,
    handleGraphTask,
    handleGraphRebuild,
  };

  return <KnowledgeContext.Provider value={value}>{children}</KnowledgeContext.Provider>;
}
