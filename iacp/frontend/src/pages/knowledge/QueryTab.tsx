import { Button, Card, Divider, Empty, Input, List, Space, Spin, Tag, Typography } from 'antd';
import {
  Amphora as DatabaseOutlined,
  Codex as BookOutlined,
  Constellation as ApartmentOutlined,
  Hierarchia as PartitionOutlined,
} from '../../components/GreekIcons';

import { useKnowledge } from './context';
import { EvidenceBlock } from './EvidenceBlock';

/** 事实知识统一查询：概念 / 整理知识 / 原始依据 三段结果 */
export function QueryTab() {
  const { triQuery, setTriQuery, triLoading, triResult, handleTriQuery } = useKnowledge();

  return (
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
                      description={<EvidenceBlock doc={e} />}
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
  );
}
