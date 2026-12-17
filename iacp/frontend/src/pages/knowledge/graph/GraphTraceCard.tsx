import { Alert, Button, Card, Empty, Input, Space, Table, Tag, Typography } from 'antd';
import { Constellation as ApartmentOutlined } from '../../../components/GreekIcons';

import { useKnowledge } from '../context';
import { graphNodeLabel, graphValue } from '../graphHelpers';

/** 概念多跳追溯：概念 → 文章 → 证据 → 子任务 → 项目 */
export function GraphTraceCard() {
  const { graphTrace, graphConceptId, setGraphConceptId, handleGraphTrace, graphBusy } =
    useKnowledge();

  return (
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
                  render: (v: string) => <Typography.Text code>{graphValue(v)}</Typography.Text>,
                },
                {
                  title: '终点',
                  dataIndex: 'end',
                  key: 'end',
                  render: (v: string) => <Typography.Text code>{graphValue(v)}</Typography.Text>,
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
  );
}
