import { Button, Card, Empty, Input, List, Space, Spin, Tag } from 'antd';
import { SearchLoupe as SearchOutlined } from '../../components/GreekIcons';

import { useKnowledge } from './context';
import { EvidenceBlock } from './EvidenceBlock';

/** 第一层 RAG · 语义检索 */
export function RagSearchTab() {
  const { query, setQuery, searching, results, handleSearch } = useKnowledge();

  return (
    <Card>
      <Space.Compact style={{ width: '100%', marginBottom: 16 }}>
        <Input
          placeholder="输入查询文本，语义检索证据..."
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onPressEnter={handleSearch}
        />
        <Button type="primary" icon={<SearchOutlined />} onClick={handleSearch} loading={searching}>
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
                description={<EvidenceBlock doc={item} />}
              />
            </List.Item>
          )}
        />
      )}
    </Card>
  );
}
