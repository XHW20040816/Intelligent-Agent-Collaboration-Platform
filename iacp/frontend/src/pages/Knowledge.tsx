import { useI18n } from '../i18n';
import { useEffect, useState } from 'react';
import {
  Card,
  Statistic,
  Row,
  Col,
  Typography,
  List,
  Tag,
  Input,
  Button,
  Space,
  Spin,
  Empty,
  App,
  Popconfirm,
  Tabs,
  Modal,
  Form,
  Divider,
  Select,
  Alert,
  Descriptions,
  Table,
} from 'antd';
import {
  Amphora as DatabaseOutlined,
  SearchLoupe as SearchOutlined,
  BinUrn as ClearOutlined,
  ReloadArc as ReloadOutlined,
  Stele as FileTextOutlined,
  Codex as BookOutlined,
  Constellation as ApartmentOutlined,
  PlusGeo as PlusOutlined,
  BinUrn as DeleteOutlined,
  Hierarchia as PartitionOutlined,
  MeanderKey as ShareOutlined,
  CheckLaurel as SafetyOutlined,
} from '../components/GreekIcons';
import dayjs from 'dayjs';
import { knowledgeApi, projectApi, teamApi, tokenStore, userApi } from '../api';
import type { PlatformUser } from '../api';
import type {
  GraphFileImpactResult,
  GraphNode,
  GraphProjectResult,
  GraphRebuildResult,
  GraphRelatedResult,
  GraphTaskResult,
  GraphTraceResult,
  KnowledgeArticle,
  KnowledgeIssueType,
  KnowledgeQualityReport,
  KnowledgeVisibility,
  OntologyConcept,
  KnowledgeQueryResult,
  Team,
} from '../types';

interface KnowledgeDoc {
  id: string;
  document: string;
  metadata: Record<string, string>;
}

interface SearchResult {
  document: string;
  metadata: Record<string, string>;
  score: number;
}

/** 图属性值可能是数字/数组，统一转成可渲染文本 */
function graphValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '-';
  if (Array.isArray(value)) return value.join(', ');
  return String(value);
}

/** 知识条目单页条数：与后端 limit 上限（200）对齐 */
const ARTICLE_PAGE_SIZE = 200;

/** 图节点展示名：不同实体把可读字段放在不同属性上，按优先级取第一个 */
function graphNodeLabel(node: GraphNode): string {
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

export default function Knowledge() {
  const { t } = useI18n();
  const [stats, setStats] = useState({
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
  const [conceptForm] = Form.useForm();

  // 事实知识统一查询（RAG / LLMWiki / Ontology；Neo4j 图关联由意图解析注入）
  const [triQuery, setTriQuery] = useState('');
  const [triLoading, setTriLoading] = useState(false);
  const [triResult, setTriResult] = useState<KnowledgeQueryResult | null>(null);

  // 可见性共享：只能共享给自己有权限的项目 / 本人所属团队
  const [me, setMe] = useState<PlatformUser | null>(null);
  const [teams, setTeams] = useState<Team[]>([]);
  const [myProjects, setMyProjects] = useState<{ id: string; name: string }[]>([]);
  const [shareTarget, setShareTarget] = useState<KnowledgeArticle | null>(null);
  const [shareForm] = Form.useForm();
  const [sharing, setSharing] = useState(false);

  // 知识质量报告：默认扫描最近 500 条，避免拖库
  const [quality, setQuality] = useState<KnowledgeQualityReport | null>(null);
  const [qualityLoading, setQualityLoading] = useState(false);
  const [qualityLimit, setQualityLimit] = useState(500);

  // Neo4j 图关联（第四层）：只读查询，未启用或查询失败时后端返回 enabled=false
  const [graphConceptA, setGraphConceptA] = useState('');
  const [graphConceptB, setGraphConceptB] = useState('');
  const [graphPath, setGraphPath] = useState('');
  const [graphBusy, setGraphBusy] = useState<
    '' | 'related' | 'impact' | 'trace' | 'project' | 'task' | 'rebuild'
  >('');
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
    let values: { visibility: KnowledgeVisibility; project_id?: string; team_id?: string };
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
      const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      message.error(detail || '更新可见范围失败');
    } finally {
      setSharing(false);
    }
  };

  const visibilityMeta: Record<KnowledgeVisibility, { label: string; color: string }> = {
    private: { label: '私有', color: 'default' },
    project: { label: '项目可见', color: 'blue' },
    team: { label: '团队可见', color: 'purple' },
    public: { label: '公开', color: 'green' },
  };

  const issueMeta: Record<KnowledgeIssueType, { label: string; color: string }> = {
    empty_content: { label: '空内容', color: 'red' },
    too_short: { label: '内容过短', color: 'orange' },
    duplicate: { label: '内容重复', color: 'gold' },
    suspicious_instruction: { label: '疑似注入指令', color: 'volcano' },
    possible_secret: { label: '疑似密钥', color: 'magenta' },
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
  const graphError = (err: unknown, fallback: string) =>
    (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail || fallback;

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

  const renderDocument = (doc: KnowledgeDoc | SearchResult) => {
    const agentType = doc.metadata?.agent_type || '';
    const description = doc.metadata?.description || '';

    return (
      <div>
        {(agentType || description) && (
          <div
            style={{
              marginBottom: 4,
              display: 'flex',
              gap: 6,
              flexWrap: 'wrap',
              alignItems: 'center',
            }}
          >
            {agentType && <Tag color="purple">{agentType}</Tag>}
            {description && (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                {description.length > 80 ? description.slice(0, 80) + '...' : description}
              </Typography.Text>
            )}
          </div>
        )}
        <pre
          tabIndex={0}
          style={{
            background: '#f3eee2',
            padding: '8px 12px',
            borderRadius: 6,
            fontSize: 12,
            maxHeight: 200,
            overflow: 'auto',
            whiteSpace: 'pre-wrap',
            margin: 0,
            border: '1px solid #e0d8c5',
          }}
        >
          {doc.document}
        </pre>
        {doc.metadata?.indexed_at && (
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            索引时间: {dayjs(doc.metadata.indexed_at).format('YYYY-MM-DD HH:mm:ss')}
          </Typography.Text>
        )}
      </div>
    );
  };

  const ragBrowseTab = {
    key: 'browse',
    label: <>浏览证据 ({docsTotal})</>,
    children: (
      <Card
        extra={
          <Space>
            <Button
              icon={<ReloadOutlined />}
              onClick={() => {
                fetchStats();
                fetchDocuments();
              }}
              size="small"
            >
              刷新
            </Button>
            {isAdmin && (
              <Popconfirm
                title="确定要清空整个证据库吗？"
                onConfirm={handleClear}
                okText="确认"
                cancelText="取消"
              >
                <Button icon={<ClearOutlined />} size="small" danger>
                  清空
                </Button>
              </Popconfirm>
            )}
          </Space>
        }
      >
        {docsLoading ? (
          <Spin style={{ display: 'block', margin: '40px auto' }} />
        ) : docs.length === 0 ? (
          <Empty description={t('knowledge.emptyEvidence')} />
        ) : (
          <List
            data-i18n-ignore
            dataSource={docs}
            renderItem={(item) => (
              <List.Item>
                <List.Item.Meta
                  title={
                    <Space size={4} wrap>
                      <Tag color="geekblue" style={{ fontFamily: 'monospace', fontSize: 11 }}>
                        {item.id.slice(0, 12)}...
                      </Tag>
                      {item.metadata?.agent_type && (
                        <Tag color="purple">{item.metadata.agent_type}</Tag>
                      )}
                      {item.metadata?.task_id && (
                        <Tag color="default">任务: {item.metadata.task_id.slice(0, 8)}...</Tag>
                      )}
                      {item.metadata?.keys && (
                        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                          产出字段: {item.metadata.keys}
                        </Typography.Text>
                      )}
                    </Space>
                  }
                  description={renderDocument(item)}
                />
              </List.Item>
            )}
          />
        )}
      </Card>
    ),
  };

  const ragSearchTab = {
    key: 'search',
    label: '语义检索',
    children: (
      <Card>
        <Space.Compact style={{ width: '100%', marginBottom: 16 }}>
          <Input
            placeholder="输入查询文本，语义检索证据..."
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onPressEnter={handleSearch}
          />
          <Button
            type="primary"
            icon={<SearchOutlined />}
            onClick={handleSearch}
            loading={searching}
          >
            检索
          </Button>
        </Space.Compact>

        {searching && <Spin style={{ display: 'block', margin: '20px auto' }} />}
        {!searching && results.length === 0 && query && (
          <Empty description="未找到相关证据，请尝试不同查询词" />
        )}
        {!searching && results.length === 0 && !query && (
          <Empty description="输入查询词后开始语义检索" />
        )}

        {results.length > 0 && (
          <List
            data-i18n-ignore
            dataSource={results}
            renderItem={(item) => (
              <List.Item>
                <List.Item.Meta
                  title={
                    <Space>
                      <Tag color="blue">相似度: {(item.score * 100).toFixed(0)}%</Tag>
                      {item.metadata?.agent_type && (
                        <Tag color="purple">{item.metadata.agent_type}</Tag>
                      )}
                    </Space>
                  }
                  description={renderDocument(item)}
                />
              </List.Item>
            )}
          />
        )}
      </Card>
    ),
  };

  const llmWikiTab = {
    key: 'llmwiki',
    label: <>知识库 (LLMWiki) · 整理知识 ({articlesTotal})</>,
    children: (
      <Card
        extra={
          isAdmin && (
            <Button
              type="primary"
              icon={<BookOutlined />}
              loading={organizing}
              onClick={handleOrganize}
            >
              整理知识
            </Button>
          )
        }
      >
        {articlesLoading ? (
          <Spin style={{ display: 'block', margin: '40px auto' }} />
        ) : articles.length === 0 ? (
          <Empty description="暂无整理后的知识条目，点击「整理知识」从证据中提炼" />
        ) : (
          <List
            data-i18n-ignore
            dataSource={articles}
            renderItem={(item) => (
              <List.Item
                actions={[
                  <Button
                    key="view"
                    type="link"
                    size="small"
                    onClick={() => void openArticleDetail(item)}
                  >
                    查看
                  </Button>,
                  // 可见性只有条目所有者与管理员能改（can_manage 由服务端下发）
                  ...(item.can_manage
                    ? [
                        <Button
                          key="share"
                          type="link"
                          size="small"
                          icon={<ShareOutlined />}
                          onClick={() => openShare(item)}
                        >
                          共享
                        </Button>,
                      ]
                    : []),
                  ...(item.can_manage
                    ? [
                        <Popconfirm
                          key="del"
                          title="确定删除该知识条目？"
                          onConfirm={() => handleArticleDelete(item.id)}
                          okText="确认"
                          cancelText="取消"
                        >
                          <Button type="link" size="small" danger icon={<DeleteOutlined />}>
                            删除
                          </Button>
                        </Popconfirm>,
                      ]
                    : []),
                ]}
              >
                <List.Item.Meta
                  title={
                    <Space size={4} wrap>
                      <Typography.Text strong>{item.title}</Typography.Text>
                      <Tag color={visibilityMeta[item.visibility || 'private']?.color}>
                        {visibilityMeta[item.visibility || 'private']?.label}
                      </Tag>
                      {item.domain && <Tag color="green">{item.domain}</Tag>}
                      {item.tags?.map((t) => (
                        <Tag key={t} color="blue">
                          {t}
                        </Tag>
                      ))}
                    </Space>
                  }
                  description={
                    <Space direction="vertical" size={2}>
                      <Typography.Text type="secondary">{item.summary}</Typography.Text>
                      <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                        来源证据 {item.source_count} 条 ·{' '}
                        {dayjs(item.created_at).format('YYYY-MM-DD HH:mm')}
                      </Typography.Text>
                    </Space>
                  }
                />
              </List.Item>
            )}
          />
        )}
        {!articlesLoading && articles.length > 0 && articles.length < articlesTotal && (
          <div style={{ textAlign: 'center', marginTop: 12 }}>
            <Button loading={articlesLoadingMore} onClick={loadMoreArticles}>
              加载更多（已显示 {articles.length} / {articlesTotal}）
            </Button>
          </div>
        )}
      </Card>
    ),
  };

  const ontologyTab = {
    key: 'ontology',
    label: <>业务本体 (Ontology) · 对齐业务 ({concepts.length})</>,
    children: (
      <Card
        extra={
          isAdmin && (
            <Button
              type="primary"
              icon={<PlusOutlined />}
              onClick={() => setConceptModalOpen(true)}
            >
              添加概念
            </Button>
          )
        }
      >
        {conceptsLoading ? (
          <Spin style={{ display: 'block', margin: '40px auto' }} />
        ) : concepts.length === 0 ? (
          <Empty description="暂无业务概念，点击「添加概念」或先整理知识自动抽取" />
        ) : (
          <List
            data-i18n-ignore
            dataSource={concepts}
            renderItem={(item) => (
              <List.Item>
                <List.Item.Meta
                  title={
                    <Space size={4} wrap>
                      <ApartmentOutlined />
                      <Typography.Text strong>{item.name}</Typography.Text>
                      {item.domain && <Tag color="green">{item.domain}</Tag>}
                      {item.parent_id && (
                        <Tag color="default">父概念: {item.parent_id.slice(0, 8)}...</Tag>
                      )}
                    </Space>
                  }
                  description={
                    <Space direction="vertical" size={2}>
                      {item.definition && (
                        <Typography.Text type="secondary">{item.definition}</Typography.Text>
                      )}
                      {item.synonyms?.length > 0 && (
                        <Space size={4} wrap>
                          {item.synonyms.map((s) => (
                            <Tag key={s}>{s}</Tag>
                          ))}
                        </Space>
                      )}
                    </Space>
                  }
                />
              </List.Item>
            )}
          />
        )}
      </Card>
    ),
  };

  const qualityTab = {
    key: 'quality',
    label: (
      <>
        <SafetyOutlined /> 质量检测
      </>
    ),
    children: (
      <Card
        extra={
          <Space>
            <Select
              size="small"
              value={qualityLimit}
              style={{ width: 120 }}
              onChange={(v) => setQualityLimit(v)}
              options={[
                { value: 100, label: '扫描 100 条' },
                { value: 500, label: '扫描 500 条' },
                { value: 1000, label: '扫描 1000 条' },
                { value: 2000, label: '扫描 2000 条' },
              ]}
            />
            <Button
              size="small"
              type="primary"
              icon={<ReloadOutlined />}
              loading={qualityLoading}
              onClick={() => fetchQuality()}
            >
              开始检测
            </Button>
          </Space>
        }
      >
        {qualityLoading ? (
          <Spin style={{ display: 'block', margin: '40px auto' }} />
        ) : !quality ? (
          <Empty description="点击「开始检测」检查空内容、过短、重复、注入指令与疑似密钥" />
        ) : (
          <Space direction="vertical" size={16} style={{ width: '100%' }}>
            <Row gutter={[16, 16]}>
              <Col xs={24} sm={8}>
                <Statistic title="可见条目总数" value={quality.total} />
              </Col>
              <Col xs={24} sm={8}>
                <Statistic
                  title="本次扫描"
                  value={quality.scanned}
                  suffix={`/ 上限 ${quality.scan_limit}`}
                />
              </Col>
              <Col xs={24} sm={8}>
                <Statistic
                  title="命中问题条目"
                  value={quality.flagged}
                  valueStyle={{ color: quality.flagged > 0 ? '#b4534b' : '#7d8f69' }}
                />
              </Col>
            </Row>

            {quality.scanned < quality.total && (
              <Alert
                type="info"
                showIcon
                message={`为控制单次开销，本次只统计了最近 ${quality.scanned} 条（共 ${quality.total} 条可见）。调大扫描上限可覆盖更多条目。`}
              />
            )}

            <div>
              <Typography.Text strong>问题分布</Typography.Text>
              <div style={{ marginTop: 8 }}>
                <Space size={6} wrap>
                  {(Object.keys(issueMeta) as KnowledgeIssueType[]).map((key) => (
                    <Tag
                      key={key}
                      color={quality.issue_counts[key] ? issueMeta[key].color : 'default'}
                    >
                      {issueMeta[key].label}: {quality.issue_counts[key] || 0}
                    </Tag>
                  ))}
                </Space>
              </div>
            </div>

            <div>
              <Typography.Text strong>重复内容分组（同指纹视为重复）</Typography.Text>
              {quality.duplicates.length === 0 ? (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="未发现重复内容" />
              ) : (
                <List
                  data-i18n-ignore
                  size="small"
                  dataSource={quality.duplicates}
                  renderItem={(d) => (
                    <List.Item>
                      <Space size={6} wrap>
                        <Tag style={{ fontFamily: 'monospace' }}>
                          {d.content_hash.slice(0, 12)}...
                        </Tag>
                        <Typography.Text>{d.count} 条内容完全相同</Typography.Text>
                        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                          {d.article_ids.length} 条条目
                        </Typography.Text>
                      </Space>
                    </List.Item>
                  )}
                />
              )}
            </div>

            <div>
              <Typography.Text strong>问题样例（最多 20 条）</Typography.Text>
              {quality.samples.length === 0 ? (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="扫描范围内未发现问题" />
              ) : (
                <List
                  data-i18n-ignore
                  size="small"
                  dataSource={quality.samples}
                  renderItem={(s) => (
                    <List.Item>
                      <Space size={6} wrap>
                        <Typography.Text>{s.title || '(无标题)'}</Typography.Text>
                        {s.issues.map((issue) => (
                          <Tag key={issue} color={issueMeta[issue]?.color}>
                            {issueMeta[issue]?.label || issue}
                          </Tag>
                        ))}
                      </Space>
                    </List.Item>
                  )}
                />
              )}
            </div>

            <Descriptions size="small" column={1}>
              <Descriptions.Item label="生成时间">
                {dayjs(quality.generated_at).format('YYYY-MM-DD HH:mm:ss')}
              </Descriptions.Item>
            </Descriptions>
          </Space>
        )}
      </Card>
    ),
  };

  const graphTab = {
    key: 'graph',
    label: <>关系图谱 (Neo4j)</>,
    children: (
      <Space direction="vertical" size={16} style={{ width: '100%' }}>
        <Alert
          type="info"
          showIcon
          message="第四层是派生投影：查询直接读图库，未启用（NEO4J_ENABLED=false）或图服务异常时返回空结果，不影响前三层与任务执行。"
        />

        <Card size="small" title="概念多跳追溯：概念 → 文章 → 证据 → 子任务 → 项目">
          <Space wrap style={{ marginBottom: 12 }}>
            <Input
              placeholder="concept_id"
              value={graphConceptId}
              onChange={(e) => setGraphConceptId(e.target.value)}
              onPressEnter={handleGraphTrace}
              style={{ width: 260 }}
              allowClear
            />
            <Button
              type="primary"
              icon={<ApartmentOutlined />}
              loading={graphBusy === 'trace'}
              onClick={handleGraphTrace}
            >
              追溯
            </Button>
          </Space>

          {graphTrace &&
            (graphTrace.enabled === false ? (
              <Alert
                type="warning"
                showIcon
                message="图投影未启用或查询失败"
                description={graphTrace.error || '后端未开启 Neo4j（NEO4J_ENABLED=false）'}
              />
            ) : graphTrace.nodes.length === 0 ? (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description="图中没有该概念（未投影或 concept_id 不正确）"
              />
            ) : (
              <>
                <Space size={16} style={{ marginBottom: 8 }}>
                  <Typography.Text type="secondary">
                    节点 <Typography.Text strong>{graphTrace.nodes.length}</Typography.Text>
                  </Typography.Text>
                  <Typography.Text type="secondary">
                    关系 <Typography.Text strong>{graphTrace.relationships.length}</Typography.Text>
                  </Typography.Text>
                </Space>
                <Space size={4} wrap style={{ marginBottom: 8 }}>
                  {graphTrace.nodes.slice(0, 30).map((node, index) => (
                    <Tag key={`trace-node-${index}`} color="geekblue">
                      {graphNodeLabel(node)}
                    </Tag>
                  ))}
                </Space>
                <Table
                  size="small"
                  pagination={false}
                  dataSource={graphTrace.relationships}
                  rowKey={(r) => `${r.type}-${r.start}-${r.end}`}
                  columns={[
                    { title: '关系', dataIndex: 'type', key: 'type', width: 160 },
                    {
                      title: '起点',
                      dataIndex: 'start',
                      key: 'start',
                      render: (v: string) => (
                        <Typography.Text code>{graphValue(v)}</Typography.Text>
                      ),
                    },
                    {
                      title: '终点',
                      dataIndex: 'end',
                      key: 'end',
                      render: (v: string) => (
                        <Typography.Text code>{graphValue(v)}</Typography.Text>
                      ),
                    },
                  ]}
                />
              </>
            ))}
          {!graphTrace && (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="输入 concept_id 查看它在图中的多跳关联"
            />
          )}
        </Card>

        <Card size="small" title="概念关联路径：两个概念之间经知识与证据形成的路径">
          <Space wrap style={{ marginBottom: 12 }}>
            <Input
              placeholder="概念 A 的 concept_id"
              value={graphConceptA}
              onChange={(e) => setGraphConceptA(e.target.value)}
              style={{ width: 240 }}
              allowClear
            />
            <Input
              placeholder="概念 B 的 concept_id"
              value={graphConceptB}
              onChange={(e) => setGraphConceptB(e.target.value)}
              style={{ width: 240 }}
              allowClear
              onPressEnter={handleGraphRelated}
            />
            <Button
              type="primary"
              icon={<PartitionOutlined />}
              loading={graphBusy === 'related'}
              onClick={handleGraphRelated}
            >
              查询路径
            </Button>
          </Space>

          {graphRelated &&
            (graphRelated.enabled === false ? (
              <Alert
                type="warning"
                showIcon
                message="图投影未启用或查询失败"
                description={graphRelated.error || '后端未开启 Neo4j（NEO4J_ENABLED=false）'}
              />
            ) : graphRelated.paths.length === 0 ? (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="两个概念之间没有可达路径" />
            ) : (
              <Space direction="vertical" size={12} style={{ width: '100%' }}>
                {graphRelated.paths.map((path, index) => (
                  <div key={`path-${index}`}>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      路径 {index + 1} · {path.length} 跳
                    </Typography.Text>
                    <div style={{ marginTop: 4 }}>
                      {path.nodes.map((node, nodeIndex) => (
                        <span key={`${index}-${nodeIndex}`}>
                          {nodeIndex > 0 && (
                            <Typography.Text type="secondary" style={{ margin: '0 4px' }}>
                              →
                            </Typography.Text>
                          )}
                          <Tag color="geekblue">{graphNodeLabel(node)}</Tag>
                        </span>
                      ))}
                    </div>
                  </div>
                ))}
              </Space>
            ))}
          {!graphRelated && (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="填写两个概念的 ID 后查询它们在图上的关联路径"
            />
          )}
        </Card>

        <Card size="small" title="项目概念视图：项目产物用到的概念与知识来源">
          <Space.Compact style={{ width: '100%', marginBottom: 12 }}>
            <Input
              placeholder="项目 ID"
              value={graphProjectId}
              onChange={(e) => setGraphProjectId(e.target.value)}
              onPressEnter={handleGraphProject}
              allowClear
            />
            <Button
              type="primary"
              icon={<ApartmentOutlined />}
              loading={graphBusy === 'project'}
              onClick={handleGraphProject}
            >
              查询项目概念
            </Button>
          </Space.Compact>

          {graphProject &&
            (graphProject.enabled === false ? (
              <Alert
                type="warning"
                showIcon
                message="图投影未启用或查询失败"
                description={graphProject.error || '后端未开启 Neo4j（NEO4J_ENABLED=false）'}
              />
            ) : (
              <Table
                size="small"
                rowKey="concept_id"
                pagination={false}
                dataSource={graphProject.concepts}
                locale={{ emptyText: '该项目的产物未在图投影中关联到概念' }}
                columns={[
                  {
                    title: '概念',
                    dataIndex: 'name',
                    key: 'name',
                    render: (v: string, row) => v || row.concept_id,
                  },
                  {
                    title: 'concept_id',
                    dataIndex: 'concept_id',
                    key: 'concept_id',
                    render: (v: string) => <Typography.Text code>{v}</Typography.Text>,
                  },
                  {
                    title: '知识来源',
                    dataIndex: 'articles',
                    key: 'articles',
                    render: (v: string[]) =>
                      v?.length ? (
                        <Space size={4} wrap>
                          {v.slice(0, 3).map((id) => (
                            <Tag key={id}>{id}</Tag>
                          ))}
                          {v.length > 3 && <Tag>+{v.length - 3}</Tag>}
                        </Space>
                      ) : (
                        <Typography.Text type="secondary">无</Typography.Text>
                      ),
                  },
                ]}
              />
            ))}
          {!graphProject && (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="输入项目 ID 查看项目产物涉及的概念及其知识来源"
            />
          )}
        </Card>

        <Card size="small" title="任务执行血缘：Task → SubTask → Agent / File">
          <Space.Compact style={{ width: '100%', marginBottom: 12 }}>
            <Input
              placeholder="任务 ID"
              value={graphTaskId}
              onChange={(e) => setGraphTaskId(e.target.value)}
              onPressEnter={handleGraphTask}
              allowClear
            />
            <Button
              type="primary"
              icon={<ApartmentOutlined />}
              loading={graphBusy === 'task'}
              onClick={handleGraphTask}
            >
              查询任务血缘
            </Button>
          </Space.Compact>

          {graphTask &&
            (graphTask.enabled === false ? (
              <Alert
                type="warning"
                showIcon
                message="图投影未启用或查询失败"
                description={graphTask.error || '后端未开启 Neo4j（NEO4J_ENABLED=false）'}
              />
            ) : graphTask.task === null ? (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description="图中没有该任务（未投影、已被清理或不属于当前账号）"
              />
            ) : (
              <>
                <Descriptions size="small" column={3}>
                  <Descriptions.Item label="任务">
                    {graphValue(graphTask.task.task_id)}
                  </Descriptions.Item>
                  <Descriptions.Item label="状态">
                    <Tag>{graphValue(graphTask.task.status)}</Tag>
                  </Descriptions.Item>
                  <Descriptions.Item label="档位">
                    {graphValue(graphTask.task.runtime_profile)}
                  </Descriptions.Item>
                </Descriptions>
                <Table
                  size="small"
                  pagination={false}
                  rowKey={(r) => graphValue(r.subtask_id)}
                  dataSource={graphTask.subtasks}
                  locale={{ emptyText: '该任务暂无子任务节点' }}
                  columns={[
                    {
                      title: '子任务',
                      dataIndex: 'subtask_id',
                      key: 'subtask_id',
                      render: (v: unknown) => (
                        <Typography.Text code>{graphValue(v)}</Typography.Text>
                      ),
                    },
                    { title: '节点', dataIndex: 'node_id', key: 'node_id', render: graphValue },
                    {
                      title: '状态',
                      dataIndex: 'status',
                      key: 'status',
                      width: 100,
                      render: (v: unknown) => <Tag>{graphValue(v)}</Tag>,
                    },
                    {
                      title: 'Agent',
                      dataIndex: 'agent_type',
                      key: 'agent_type',
                      render: graphValue,
                    },
                  ]}
                />
                <Space size={4} wrap style={{ marginTop: 8 }}>
                  <Typography.Text type="secondary">触及文件：</Typography.Text>
                  {graphTask.files.length === 0 ? (
                    <Typography.Text type="secondary">无</Typography.Text>
                  ) : (
                    graphTask.files.slice(0, 12).map((file) => (
                      <Tag key={graphValue(file.path)} color="cyan">
                        {graphValue(file.path)}
                      </Tag>
                    ))
                  )}
                </Space>
              </>
            ))}
          {!graphTask && (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="输入任务 ID 查看它用到的子任务、Agent 与文件"
            />
          )}
        </Card>

        <Card size="small" title="文件影响面：哪些任务与节点改过这个文件">
          <Space.Compact style={{ width: '100%', marginBottom: 12 }}>
            <Input
              placeholder="项目内相对路径，如 src/main.py"
              value={graphPath}
              onChange={(e) => setGraphPath(e.target.value)}
              onPressEnter={handleGraphImpact}
              allowClear
            />
            <Button
              type="primary"
              icon={<SearchOutlined />}
              loading={graphBusy === 'impact'}
              onClick={handleGraphImpact}
            >
              查询影响面
            </Button>
          </Space.Compact>

          {graphImpact &&
            (graphImpact.enabled === false ? (
              <Alert
                type="warning"
                showIcon
                message="图投影未启用或查询失败"
                description={graphImpact.error || '后端未开启 Neo4j（NEO4J_ENABLED=false）'}
              />
            ) : (
              <Table
                size="small"
                rowKey={(r) => `${r.task_id}-${r.subtask_id}`}
                dataSource={graphImpact.tasks}
                pagination={false}
                locale={{ emptyText: '没有任务改过这个文件（或图投影中暂无该文件）' }}
                columns={[
                  {
                    title: '任务',
                    dataIndex: 'task_id',
                    key: 'task_id',
                    render: (v: string) => (
                      <Typography.Text code>{v.slice(0, 10)}...</Typography.Text>
                    ),
                  },
                  {
                    title: '任务状态',
                    dataIndex: 'task_status',
                    key: 'task_status',
                    width: 110,
                    render: (v: string) => <Tag>{v || '-'}</Tag>,
                  },
                  {
                    title: '子任务 / 节点',
                    key: 'subtask',
                    render: (_: unknown, r) => (
                      <Space size={4}>
                        <Tag color="default">{r.node_id || r.subtask_id.slice(0, 8)}</Tag>
                        {r.agent_type && <Tag color="purple">{r.agent_type}</Tag>}
                      </Space>
                    ),
                  },
                ]}
              />
            ))}
          {!graphImpact && (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="填写文件路径后查询受影响的任务与节点，用于判断修复范围"
            />
          )}
        </Card>

        {isAdmin && (
          <Card
            size="small"
            title="图投影维护（管理员）"
            extra={
              <Popconfirm
                title="从 PostgreSQL 全量重建图投影？"
                description="幂等 MERGE，不会删除前三层数据；任务较多时耗时较长。"
                onConfirm={handleGraphRebuild}
                okText="开始重建"
                cancelText="取消"
              >
                <Button
                  icon={<ReloadOutlined />}
                  loading={graphBusy === 'rebuild'}
                  aria-label="重建图投影"
                >
                  重建图投影
                </Button>
              </Popconfirm>
            }
          >
            <Typography.Text type="secondary">
              图投影丢失或与业务库不一致时，可在此从概念、文章、证据、任务、子任务、Agent
              与文件重建，不依赖 Kafka 事件保留期。
            </Typography.Text>
            {graphRebuild && (
              <Alert
                style={{ marginTop: 12 }}
                type={graphRebuild.enabled ? 'success' : 'warning'}
                showIcon
                message={
                  graphRebuild.enabled
                    ? `重建完成：概念 ${graphRebuild.concepts ?? 0} · 文章 ${graphRebuild.articles ?? 0} · 证据 ${graphRebuild.evidence ?? 0} · 任务 ${graphRebuild.tasks ?? 0} · 子任务 ${graphRebuild.subtasks ?? 0} · Agent ${graphRebuild.agents ?? 0} · 文件 ${graphRebuild.files ?? 0}`
                    : graphRebuild.reason || graphRebuild.error || '图投影未启用，未执行重建'
                }
              />
            )}
          </Card>
        )}
      </Space>
    ),
  };

  const triQueryTab = {
    key: 'query',
    label: '事实知识查询',
    children: (
      <Card>
        <Space.Compact style={{ width: '100%', marginBottom: 16 }}>
          <Input
            placeholder="输入查询，返回业务概念 + 整理知识 + 原始依据..."
            value={triQuery}
            onChange={(e) => setTriQuery(e.target.value)}
            onPressEnter={handleTriQuery}
          />
          <Button
            type="primary"
            icon={<PartitionOutlined />}
            onClick={handleTriQuery}
            loading={triLoading}
          >
            查询
          </Button>
        </Space.Compact>

        {triLoading && <Spin style={{ display: 'block', margin: '20px auto' }} />}

        {!triLoading && triResult && (
          <Space direction="vertical" size={16} style={{ width: '100%' }}>
            <div>
              <Typography.Title level={5}>
                <ApartmentOutlined /> 业务概念 (Ontology)
              </Typography.Title>
              {triResult.concepts.length === 0 ? (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="无对齐概念" />
              ) : (
                <Space size={4} wrap>
                  {triResult.concepts.map((c) => (
                    <Tag key={c.id} color="geekblue">
                      {c.name}
                    </Tag>
                  ))}
                </Space>
              )}
            </div>
            <Divider style={{ margin: 0 }} />
            <div>
              <Typography.Title level={5}>
                <BookOutlined /> 整理知识 (LLMWiki)
              </Typography.Title>
              {triResult.articles.length === 0 ? (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="无匹配知识条目" />
              ) : (
                <List
                  data-i18n-ignore
                  dataSource={triResult.articles}
                  renderItem={(a) => (
                    <List.Item>
                      <List.Item.Meta title={a.title} description={a.summary} />
                    </List.Item>
                  )}
                />
              )}
            </div>
            <Divider style={{ margin: 0 }} />
            <div>
              <Typography.Title level={5}>
                <DatabaseOutlined /> 原始依据 (RAG)
              </Typography.Title>
              {triResult.evidence.length === 0 ? (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="无匹配证据" />
              ) : (
                <List
                  data-i18n-ignore
                  dataSource={triResult.evidence}
                  renderItem={(e) => (
                    <List.Item>
                      <List.Item.Meta
                        title={
                          <Space>
                            <Tag color="blue">相似度: {(e.score * 100).toFixed(0)}%</Tag>
                            {e.metadata?.agent_type && (
                              <Tag color="purple">{e.metadata.agent_type}</Tag>
                            )}
                          </Space>
                        }
                        description={renderDocument(e)}
                      />
                    </List.Item>
                  )}
                />
              )}
            </div>
          </Space>
        )}

        {!triLoading && !triResult && <Empty description="输入查询词后开始事实知识查询" />}
      </Card>
    ),
  };

  const tabItems = [
    {
      key: 'rag',
      label: '证据检索 (RAG) · 找依据',
      children: <Tabs defaultActiveKey="browse" items={[ragBrowseTab, ragSearchTab]} />,
    },
    llmWikiTab,
    qualityTab,
    ontologyTab,
    graphTab,
    triQueryTab,
  ];

  return (
    <div>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/knowledge.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Knowledge Base · 四层知识体系</div>
          <h2 className="page-art-title">知识库</h2>
          <p className="page-art-sub">
            RAG 找依据 · LLMWiki 整理知识 · Ontology 对齐业务 · Neo4j
            连关系，像丰饶角般持续沉淀软件交付经验。
          </p>
        </div>
      </div>

      <Row gutter={[16, 16]}>
        <Col xs={24} sm={8}>
          <Card>
            <Statistic
              title="证据文档数 (RAG)"
              value={loading ? '-' : stats.total_documents}
              prefix={<DatabaseOutlined />}
              valueStyle={{ color: '#a9825f' }}
            />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card>
            <Statistic
              title="知识条目 (LLMWiki)"
              value={articlesTotal}
              prefix={<BookOutlined />}
              valueStyle={{ color: '#7d8f69' }}
            />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card>
            <Statistic
              title="业务概念 (Ontology)"
              value={concepts.length}
              prefix={<ApartmentOutlined />}
              valueStyle={{ color: '#8c7a5b' }}
            />
          </Card>
        </Col>
      </Row>

      <Typography.Paragraph type="secondary" style={{ marginTop: 8, marginBottom: 0 }}>
        第四层 Neo4j
        图关联为派生投影，由意图解析自动注入；上图三张卡片对应可独立统计的前三层事实知识，
        图上的概念路径与文件影响面可在「关系图谱」Tab 直接查询。
      </Typography.Paragraph>

      <Tabs
        defaultActiveKey="rag"
        items={tabItems}
        style={{ marginTop: 16 }}
        // 质量检测是重统计，切到该 Tab 才拉一次，不在进页面时无条件扫描
        onChange={(key) => {
          if (key === 'quality' && !quality && !qualityLoading) fetchQuality();
        }}
      />

      <Card
        title="四层知识体系说明"
        size="small"
        style={{ marginTop: 16 }}
        extra={<FileTextOutlined />}
      >
        <Typography.Paragraph>IACP 知识库采用四层体系，各司其职：</Typography.Paragraph>
        <Typography.Paragraph>
          <Tag color="blue">RAG · 找依据</Tag>基于 <Tag color="purple">ChromaDB</Tag> +{' '}
          <Tag color="purple">sentence-transformers</Tag>，
          索引子任务执行产物为向量证据，提供语义检索，为上层整理与对齐提供原始依据。
        </Typography.Paragraph>
        <Typography.Paragraph>
          <Tag color="green">LLMWiki · 整理知识</Tag>用 LLM
          把零散证据去重、合并、结构化，沉淀为可复用的知识条目（存入 <code>knowledge_articles</code>
          ）。
        </Typography.Paragraph>
        <Typography.Paragraph>
          <Tag color="orange">Ontology · 对齐业务</Tag>抽取并维护业务概念、术语与层级关系（存入{' '}
          <code>ontology_concepts</code>），把知识对齐到业务语义。
        </Typography.Paragraph>
        <Typography.Paragraph>
          <Tag color="gold">Neo4j · 连关系</Tag>
          把概念、文章、证据、任务与文件连成图，作为前三层事实知识的
          <strong>可重建派生投影</strong>
          ；除意图解析自动注入外，「关系图谱」Tab
          提供概念关联路径与文件影响面的只读查询，未启用或查询失败时自动降级。
        </Typography.Paragraph>
        <Typography.Paragraph type="secondary">
          数据持久化路径：{stats.persist_dir || 'backend/chroma_db/'}
        </Typography.Paragraph>
      </Card>

      {/* 知识条目详情 */}
      <Modal
        title={articleDetail?.title}
        open={!!articleDetail}
        onCancel={() => setArticleDetail(null)}
        footer={null}
        width={720}
      >
        {articleDetail && (
          <Space direction="vertical" size={12} style={{ width: '100%' }}>
            <Space size={4} wrap>
              <Tag color={visibilityMeta[articleDetail.visibility || 'private']?.color}>
                {visibilityMeta[articleDetail.visibility || 'private']?.label}
              </Tag>
              {articleDetail.domain && <Tag color="green">{articleDetail.domain}</Tag>}
              {articleDetail.tags?.map((t) => (
                <Tag key={t} color="blue">
                  {t}
                </Tag>
              ))}
            </Space>
            {articleDetail.summary && (
              <Typography.Text type="secondary">{articleDetail.summary}</Typography.Text>
            )}
            <pre
              tabIndex={0}
              style={{
                background: '#f3eee2',
                padding: 12,
                borderRadius: 6,
                fontSize: 12,
                whiteSpace: 'pre-wrap',
                maxHeight: 400,
                overflow: 'auto',
                border: '1px solid #e0d8c5',
              }}
            >
              {articleDetail.content}
            </pre>
            <Typography.Text type="secondary" style={{ fontSize: 11 }}>
              来源证据 {articleDetail.source_count} 条 · 创建于{' '}
              {dayjs(articleDetail.created_at).format('YYYY-MM-DD HH:mm:ss')}
            </Typography.Text>
          </Space>
        )}
      </Modal>

      {/* 共享 / 可见性 */}
      <Modal
        title="共享知识条目"
        open={!!shareTarget}
        onOk={handleShare}
        confirmLoading={sharing}
        onCancel={() => setShareTarget(null)}
        okText="保存"
        cancelText="取消"
      >
        <Form form={shareForm} layout="vertical">
          <Form.Item
            name="visibility"
            label="可见范围"
            rules={[{ required: true, message: '请选择可见范围' }]}
          >
            <Select
              options={[
                { value: 'private', label: '私有：仅自己可见' },
                { value: 'project', label: '项目可见：项目成员可读' },
                { value: 'team', label: '团队可见：同团队成员可读' },
                { value: 'public', label: '公开：所有登录用户可读' },
              ]}
            />
          </Form.Item>
          <Form.Item noStyle shouldUpdate={(prev, cur) => prev.visibility !== cur.visibility}>
            {({ getFieldValue }) => {
              const visibility = getFieldValue('visibility') as KnowledgeVisibility;
              if (visibility === 'project') {
                return (
                  <Form.Item
                    name="project_id"
                    label="归属项目"
                    rules={[{ required: true, message: '请选择归属项目' }]}
                  >
                    <Select
                      showSearch
                      optionFilterProp="label"
                      placeholder="从你有权限的项目中选择"
                      notFoundContent="没有可用项目"
                      options={myProjects.map((p) => ({ value: p.id, label: p.name }))}
                    />
                  </Form.Item>
                );
              }
              if (visibility === 'team') {
                return (
                  <Form.Item
                    name="team_id"
                    label="共享目标团队"
                    rules={[{ required: true, message: '请选择团队' }]}
                    extra={
                      me?.team_id
                        ? '只能共享给本人所属团队；管理员可跨团队共享'
                        : '你尚未加入任何团队，请联系管理员分配后再共享'
                    }
                  >
                    <Select
                      placeholder="选择团队"
                      options={teams.map((team) => ({
                        value: team.id,
                        label: `${team.name}（${team.member_count} 人）`,
                        disabled: !isAdmin && team.id !== me?.team_id,
                      }))}
                    />
                  </Form.Item>
                );
              }
              return null;
            }}
          </Form.Item>
          <Alert
            type="info"
            showIcon
            message="共享只作用于整理后的知识条目；原始任务产物（RAG 证据）仍严格按归属隔离。"
          />
        </Form>
      </Modal>

      {/* 添加概念 */}
      <Modal
        title="添加业务概念"
        open={conceptModalOpen}
        onOk={handleConceptCreate}
        onCancel={() => setConceptModalOpen(false)}
        okText="保存"
        cancelText="取消"
      >
        <Form form={conceptForm} layout="vertical">
          <Form.Item
            name="name"
            label="概念名称"
            rules={[{ required: true, message: '请输入概念名称' }]}
          >
            <Input placeholder="如：JWT 认证" />
          </Form.Item>
          <Form.Item name="definition" label="定义">
            <Input.TextArea rows={2} placeholder="概念的业务含义" />
          </Form.Item>
          <Form.Item name="domain" label="所属领域">
            <Input placeholder="如：api_design / web_backend" />
          </Form.Item>
          <Form.Item name="synonyms" label="同义词（逗号分隔）">
            <Input placeholder="如：令牌认证, Token Auth" />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
