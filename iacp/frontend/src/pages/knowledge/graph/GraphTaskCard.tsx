import {
  Alert,
  Button,
  Card,
  Descriptions,
  Empty,
  Input,
  Space,
  Table,
  Tag,
  Typography,
} from 'antd';
import { Constellation as ApartmentOutlined } from '../../../components/GreekIcons';

import { useKnowledge } from '../context';
import { graphValue } from '../graphHelpers';

/** 任务执行血缘：Task → SubTask → Agent / File */
export function GraphTaskCard() {
  const { graphTask, graphTaskId, setGraphTaskId, handleGraphTask, graphBusy } = useKnowledge();

  return (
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
                  render: (v: unknown) => <Typography.Text code>{graphValue(v)}</Typography.Text>,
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
  );
}
