import { Card, Col, Row, Statistic, Tabs, Tag, Typography } from 'antd';
import {
  Amphora as DatabaseOutlined,
  Codex as BookOutlined,
  Constellation as ApartmentOutlined,
  CheckLaurel as SafetyOutlined,
  Stele as FileTextOutlined,
} from '../../components/GreekIcons';

import { useKnowledge } from './context';
import { ArticleDetailModal, ConceptCreateModal, ShareArticleModal } from './ArticleModals';
import { GraphTab } from './GraphTab';
import { LlmWikiTab } from './LlmWikiTab';
import { OntologyTab } from './OntologyTab';
import { QualityTab } from './QualityTab';
import { QueryTab } from './QueryTab';
import { RagBrowseTab } from './RagBrowseTab';
import { RagSearchTab } from './RagSearchTab';

/** 四层知识体系的页面骨架：概览卡片 + 六个 Tab + 体系说明 */
export function KnowledgeView() {
  const {
    stats,
    loading,
    articlesTotal,
    concepts,
    docsTotal,
    quality,
    qualityLoading,
    fetchQuality,
  } = useKnowledge();

  const tabItems = [
    {
      key: 'rag',
      label: '证据检索 (RAG) · 找依据',
      children: (
        <Tabs
          defaultActiveKey="browse"
          items={[
            { key: 'browse', label: <>浏览证据 ({docsTotal})</>, children: <RagBrowseTab /> },
            { key: 'search', label: '语义检索', children: <RagSearchTab /> },
          ]}
        />
      ),
    },
    {
      key: 'llmwiki',
      label: <>知识库 (LLMWiki) · 整理知识 ({articlesTotal})</>,
      children: <LlmWikiTab />,
    },
    {
      key: 'quality',
      label: (
        <>
          <SafetyOutlined /> 质量检测
        </>
      ),
      children: <QualityTab />,
    },
    {
      key: 'ontology',
      label: <>业务本体 (Ontology) · 对齐业务 ({concepts.length})</>,
      children: <OntologyTab />,
    },
    { key: 'graph', label: <>关系图谱 (Neo4j)</>, children: <GraphTab /> },
    { key: 'query', label: '事实知识查询', children: <QueryTab /> },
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
              valueStyle={{ color: '#8a6540' }}
            />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card>
            <Statistic
              title="知识条目 (LLMWiki)"
              value={articlesTotal}
              prefix={<BookOutlined />}
              valueStyle={{ color: '#5c6b4a' }}
            />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card>
            <Statistic
              title="业务概念 (Ontology)"
              value={concepts.length}
              prefix={<ApartmentOutlined />}
              valueStyle={{ color: '#6f5f45' }}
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

      <ArticleDetailModal />
      <ShareArticleModal />
      <ConceptCreateModal />
    </div>
  );
}
