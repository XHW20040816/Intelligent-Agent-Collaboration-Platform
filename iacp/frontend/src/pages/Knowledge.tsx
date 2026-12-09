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
} from '../components/GreekIcons';
import dayjs from 'dayjs';
import { knowledgeApi, tokenStore } from '../api';
import type { KnowledgeArticle, OntologyConcept, KnowledgeQueryResult } from '../types';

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
      const data = await knowledgeApi.articles(0, 200);
      setArticles(data.items || []);
      setArticlesTotal(data.total || 0);
    } catch {
      message.error('获取知识条目失败');
    } finally {
      setArticlesLoading(false);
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
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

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
      message.error('删除失败');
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
                    onClick={() => setArticleDetail(item)}
                  >
                    查看
                  </Button>,
                  ...(isAdmin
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
    ontologyTab,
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
        图关联为派生投影，由意图解析自动注入，不在此单独计数；上图三张卡片对应可独立统计的前三层事实知识。
      </Typography.Paragraph>

      <Tabs defaultActiveKey="rag" items={tabItems} style={{ marginTop: 16 }} />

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
          ；图关联由意图解析自动注入，未启用或查询失败时自动降级，不影响主链路。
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
