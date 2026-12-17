import { useEffect, useState, useCallback } from 'react';
import {
  Card,
  Table,
  Tag,
  Button,
  Space,
  Modal,
  Typography,
  App,
  Tabs,
  Popconfirm,
  Tooltip,
} from 'antd';
import {
  ReloadOutlined,
  CaretRightOutlined,
  NodeIndexOutlined,
  StopOutlined,
  RedoOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import {
  ReactFlow,
  Background,
  Controls,
  MiniMap,
  Node,
  Edge,
  useNodesState,
  useEdgesState,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import { taskApi, executionApi, fetchAllPages } from '../api';
import type { Task } from '../types';

const STATUS_COLORS: Record<string, string> = {
  pending: 'default',
  waiting: 'blue',
  running: 'processing',
  verifying: 'purple',
  healing: 'orange',
  completed: 'success',
  failed: 'error',
  cancelled: 'warning',
};

/** 从 agent 输出对象中提取可展示的代码/文本内容 */
function renderOutputContent(output: Record<string, unknown> | null | undefined): string {
  if (!output) return '';

  const contentKeys = ['code', 'tests', 'review', 'documentation'];
  for (const key of contentKeys) {
    const val = output[key];
    if (typeof val === 'string' && val.trim()) {
      return val;
    }
  }

  // 没有已知 key → 展示整个对象（过滤掉元数据字段）
  const filtered: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(output)) {
    if (!k.startsWith('_') && k !== 'language') {
      filtered[k] = v;
    }
  }
  return JSON.stringify(filtered, null, 2);
}

function buildFlowElements(task: Task): { nodes: Node[]; edges: Edge[] } {
  const dag = task.dag;

  const nodes: Node[] = [];
  const edges: Edge[] = [];

  if (dag?.nodes?.length > 0) {
    dag.nodes.forEach((n, i) => {
      const nodeId = n.node_id;
      const agent = n.agent_type || '';
      const label = n.description || '';
      const st = task.subtasks.find((s) => s.description === label);
      const status = st?.status || 'pending';
      nodes.push({
        id: nodeId,
        position: { x: 250 * (i % 3), y: 180 * Math.floor(i / 3) },
        data: {
          label: (
            <div>
              <div style={{ fontSize: 12, color: '#6b6455' }}>{agent}</div>
              <div style={{ fontWeight: 600 }}>{label.slice(0, 30)}</div>
              {n.files && n.files.length > 0 && (
                <div style={{ marginTop: 2, fontSize: 11, color: '#6b7f5e' }}>
                  {n.files.slice(0, 2).map((f) => (
                    <div key={f} title={f}>
                      📄 {f.length > 22 ? `…${f.slice(-20)}` : f}
                    </div>
                  ))}
                  {n.files.length > 2 && <div>+{n.files.length - 2} 个文件</div>}
                </div>
              )}
              <div style={{ marginTop: 4 }}>
                <Tag color={STATUS_COLORS[status] || 'default'} style={{ fontSize: 11 }}>
                  {status}
                </Tag>
              </div>
            </div>
          ),
        },
        type: 'default',
        className: `react-flow__node-dagNode ${status}`,
      });
    });

    dag.nodes.forEach((n) => {
      const nid = n.node_id;
      (n.dependencies || []).forEach((depId) => {
        edges.push({
          id: `${depId}-${nid}`,
          source: depId,
          target: nid,
          animated: true,
          style: { stroke: '#8a6540' },
        });
      });
    });
  } else if (task.subtasks?.length > 0) {
    task.subtasks.forEach((st, i) => {
      nodes.push({
        id: st.id,
        position: { x: 250 * (i % 3), y: 180 * Math.floor(i / 3) },
        data: {
          label: (
            <div>
              <div style={{ fontSize: 12, color: '#6b6455' }}>{(st.id || '').slice(0, 8)}</div>
              <div style={{ fontWeight: 600 }}>{(st.description || '').slice(0, 30)}</div>
              <div style={{ marginTop: 4 }}>
                <Tag color={STATUS_COLORS[st.status] || 'default'} style={{ fontSize: 11 }}>
                  {st.status}
                </Tag>
              </div>
            </div>
          ),
        },
        type: 'default',
        className: `react-flow__node-dagNode ${st.status}`,
      });
    });

    task.subtasks.forEach((st) => {
      (st.dependencies || []).forEach((depId) => {
        edges.push({
          id: `${depId}-${st.id}`,
          source: depId,
          target: st.id,
          animated: true,
          style: { stroke: '#8a6540' },
        });
      });
    });
  }

  return { nodes, edges };
}

function DAGViewer({ task }: { task: Task }) {
  const { nodes: initNodes, edges: initEdges } = buildFlowElements(task);
  const [nodes, setNodes, onNodesChange] = useNodesState(initNodes);
  const [edges, setEdges, onEdgesChange] = useEdgesState(initEdges);

  useEffect(() => {
    const { nodes: n, edges: e } = buildFlowElements(task);
    setNodes(n);
    setEdges(e);
  }, [task, setNodes, setEdges]);

  return (
    <div className="dag-container">
      <ReactFlow
        nodes={nodes}
        edges={edges}
        onNodesChange={onNodesChange}
        onEdgesChange={onEdgesChange}
        fitView
        attributionPosition="bottom-left"
      >
        <Background />
        <Controls />
        <MiniMap
          nodeStrokeColor="#d8d0bc"
          nodeColor={(n) => {
            const cls = n.className || '';
            if (cls.includes('completed')) return '#5c6b4a';
            if (cls.includes('running')) return '#8a6540';
            if (cls.includes('failed')) return '#8c4136';
            if (cls.includes('cancelled')) return '#86681f';
            return '#d8d0bc';
          }}
        />
      </ReactFlow>
    </div>
  );
}

export default function Tasks() {
  const [tasks, setTasks] = useState<Task[]>([]);
  const [loading, setLoading] = useState(false);
  const [selectedTask, setSelectedTask] = useState<Task | null>(null);
  const [executing, setExecuting] = useState(false);
  const { message } = App.useApp();

  const fetchTasks = useCallback(() => {
    setLoading(true);
    fetchAllPages<Task>((page, size) => taskApi.list(page, size))
      .then(setTasks)
      .catch((error: unknown) => console.error(error))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    fetchTasks();
  }, [fetchTasks]);

  const handleStartExecution = async (taskId: string) => {
    setExecuting(true);
    try {
      await executionApi.start(taskId);
      message.success('任务已开始执行');
      fetchTasks();
    } catch (err) {
      message.error(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
          '启动执行失败',
      );
    } finally {
      setExecuting(false);
    }
  };

  const handleCancelExecution = async (taskId: string) => {
    try {
      await executionApi.cancel(taskId);
      message.success('取消信号已发送');
      fetchTasks();
    } catch (e) {
      const status = (e as { response?: { status?: number } })?.response?.status;
      message.error(status === 400 ? '当前状态无法取消' : '取消失败');
    }
  };

  // 续跑：保留已完成的节点，只重跑失败/取消的节点
  const handleResumeExecution = async (taskId: string) => {
    setExecuting(true);
    try {
      const res = await executionApi.resume(taskId);
      message.success(
        `已续跑：重跑 ${res.resumed_nodes?.length || 0} 个节点，保留 ${res.kept_nodes?.length || 0} 个已完成节点`,
      );
      fetchTasks();
    } catch (err) {
      message.error(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
          '续跑失败',
      );
    } finally {
      setExecuting(false);
    }
  };

  const columns: ColumnsType<Task> = [
    {
      title: '任务ID',
      dataIndex: 'id',
      key: 'id',
      render: (v: string) => <Typography.Text code>{v.slice(0, 10)}...</Typography.Text>,
      width: 140,
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      render: (s: string) => {
        const tag = <Tag color={STATUS_COLORS[s] || 'default'}>{s}</Tag>;
        // 失败/取消不等于白跑：已完成节点的产物已经落盘到项目（半成品）
        if (s === 'failed' || s === 'cancelled') {
          return (
            <Tooltip title="已完成节点的代码已保存到项目（半成品），可在项目页查看或继续修改">
              <span>{tag}</span>
            </Tooltip>
          );
        }
        return tag;
      },
      width: 100,
    },
    {
      title: '档位',
      dataIndex: 'runtime_profile',
      key: 'runtime_profile',
      width: 100,
      render: (p?: string) => (
        <Tooltip
          title={p === 'pro' ? 'Pro：LangGraph 持久化编排、可恢复' : 'Flash：原版 DAG，低延迟轻量'}
        >
          <Tag color={p === 'pro' ? 'purple' : 'green'}>{p === 'pro' ? 'Pro' : 'Flash'}</Tag>
        </Tooltip>
      ),
    },
    {
      title: '子任务',
      key: 'subtasks',
      render: (_, r) => (
        <Space size={4} wrap>
          {r.subtasks?.map((st) => (
            // 子任务描述是业务数据（用户需求文本），不参与界面翻译
            <Tag
              key={st.id}
              color={STATUS_COLORS[st.status] || 'default'}
              style={{ fontSize: 11 }}
              data-i18n-ignore
            >
              {st.description?.slice(0, 16)}...
            </Tag>
          ))}
        </Space>
      ),
    },
    {
      title: '创建时间',
      dataIndex: 'created_at',
      key: 'created_at',
      render: (v: string) => (v ? new Date(v).toLocaleString() : '-'),
      width: 170,
    },
    {
      title: '操作',
      key: 'action',
      width: 200,
      render: (_, r) => (
        <Space>
          <Button size="small" icon={<NodeIndexOutlined />} onClick={() => setSelectedTask(r)}>
            DAG
          </Button>
          {['pending'].includes(r.status) && (
            <Button
              size="small"
              type="primary"
              icon={<CaretRightOutlined />}
              onClick={() => handleStartExecution(r.id)}
              loading={executing}
            >
              执行
            </Button>
          )}
          {['running'].includes(r.status) && (
            <Popconfirm
              title="确定要取消执行吗？"
              description="正在运行的子任务将继续完成，尚未开始的将被跳过。"
              onConfirm={() => handleCancelExecution(r.id)}
              okText="确认取消"
              cancelText="返回"
            >
              <Button size="small" danger icon={<StopOutlined />}>
                取消
              </Button>
            </Popconfirm>
          )}
          {['failed', 'cancelled'].includes(r.status) && (
            <Popconfirm
              title="从失败节点续跑？"
              description="已完成的节点不会重跑，只补没跑完的节点（产物已保存为半成品）。"
              onConfirm={() => handleResumeExecution(r.id)}
              okText="开始续跑"
              cancelText="返回"
            >
              <Button size="small" type="primary" ghost icon={<RedoOutlined />} loading={executing}>
                续跑
              </Button>
            </Popconfirm>
          )}
        </Space>
      ),
    },
  ];

  return (
    <div>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/tasks.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Task Orchestration · DAG 编排</div>
          <h2 className="page-art-title">任务编排</h2>
          <p className="page-art-sub">解析依赖、拓扑分层，令多智能体如阵列般有序推进。</p>
        </div>
      </div>

      <Space style={{ marginBottom: 16 }}>
        <Button icon={<ReloadOutlined />} onClick={fetchTasks} loading={loading}>
          刷新
        </Button>
      </Space>

      <Card size="small">
        <Table
          dataSource={tasks}
          columns={columns}
          rowKey="id"
          loading={loading}
          pagination={false}
          size="small"
        />
      </Card>

      <Modal
        title="任务 DAG 可视化"
        open={!!selectedTask}
        onCancel={() => setSelectedTask(null)}
        footer={null}
        width={900}
        styles={{ body: { padding: 0 } }}
      >
        {selectedTask && (
          <>
            <div style={{ padding: '8px 16px', background: '#f0eadc' }}>
              <Space>
                <Typography.Text strong>任务:</Typography.Text>
                <Typography.Text code>{selectedTask.id}</Typography.Text>
                <Tag color={STATUS_COLORS[selectedTask.status]}>{selectedTask.status}</Tag>
              </Space>
            </div>
            <Tabs
              defaultActiveKey="dag"
              items={[
                {
                  key: 'dag',
                  label: 'DAG 视图',
                  children: <DAGViewer task={selectedTask} />,
                },
                {
                  key: 'subtasks',
                  label: '子任务列表',
                  children: (
                    <div style={{ padding: 16, maxHeight: 450, overflow: 'auto' }}>
                      {selectedTask.subtasks?.map((st) => (
                        <Card key={st.id} size="small" style={{ marginBottom: 8 }}>
                          <Typography.Text strong>{st.description}</Typography.Text>
                          <br />
                          <Space size={4} style={{ marginTop: 4 }}>
                            <Tag color={STATUS_COLORS[st.status]}>{st.status}</Tag>
                            {st.agent_id && <Tag>agent: {st.agent_id.slice(0, 8)}</Tag>}
                            {st.dependencies?.length > 0 && (
                              <Tag color="orange">依赖: {st.dependencies.join(', ')}</Tag>
                            )}
                          </Space>
                          {st.output && (
                            <div className="code-card" style={{ marginTop: 8, maxHeight: 200 }}>
                              <pre>{renderOutputContent(st.output)}</pre>
                            </div>
                          )}
                        </Card>
                      ))}
                    </div>
                  ),
                },
              ]}
            />
          </>
        )}
      </Modal>
    </div>
  );
}
