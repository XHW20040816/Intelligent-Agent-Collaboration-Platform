import { Button, Card, Empty, List, Popconfirm, Space, Spin, Tag, Typography } from 'antd';
import { BinUrn as ClearOutlined, ReloadArc as ReloadOutlined } from '../../components/GreekIcons';

import { useI18n } from '../../i18n';
import { useKnowledge } from './context';
import { EvidenceBlock } from './EvidenceBlock';

/** 第一层 RAG · 浏览已索引的证据文档 */
export function RagBrowseTab() {
  const { t } = useI18n();
  const { docs, docsLoading, isAdmin, fetchStats, fetchDocuments, handleClear } = useKnowledge();

  return (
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
                description={<EvidenceBlock doc={item} />}
              />
            </List.Item>
          )}
        />
      )}
    </Card>
  );
}
