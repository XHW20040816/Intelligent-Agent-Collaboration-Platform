import { Alert, Button, Card, Empty, Input, Space, Table, Tag, Typography } from 'antd';
import { SearchLoupe as SearchOutlined } from '../../../components/GreekIcons';

import { useKnowledge } from '../context';

/** 文件影响面：哪些任务与节点改过这个文件 */
export function GraphImpactCard() {
  const { graphImpact, graphPath, setGraphPath, handleGraphImpact, graphBusy } = useKnowledge();

  return (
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
                render: (v: string) => <Typography.Text code>{v.slice(0, 10)}...</Typography.Text>,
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
  );
}
