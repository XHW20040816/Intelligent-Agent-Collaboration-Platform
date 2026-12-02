import { useEffect, useState, useCallback, useRef } from 'react';
import {
  Card,
  Table,
  Tag,
  Button,
  Space,
  Modal,
  Descriptions,
  App,
  Typography,
  Popconfirm,
  Switch,
  Form,
  Input,
  Select,
  Divider,
  Alert,
} from 'antd';
import {
  ReloadOutlined,
  ThunderboltOutlined,
  PauseCircleOutlined,
  DeleteOutlined,
  PlusOutlined,
  KeyOutlined,
  EditOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import { agentApi, configApi, tokenStore } from '../api';
import type { Agent, AgentCapability } from '../types';

/** 心跳周期（秒），与后端 Settings.agent_heartbeat_interval 一致 */
const HEARTBEAT_INTERVAL = 30;
/** 离线超时（秒），与后端 Settings.agent_offline_timeout 一致 */
const OFFLINE_TIMEOUT = 90;

const STATUS_COLORS: Record<string, string> = {
  online: 'success',
  offline: 'error',
  busy: 'warning',
  error: 'error',
};

const API_FORMAT_LABELS: Record<string, string> = {
  openai_chat: 'OpenAI Chat Completions',
  anthropic_messages: 'Anthropic Messages',
};

/** 特定 Agent 名称 → 模型展示名称映射（仅前端列表用） */
const AGENT_MODEL_OVERRIDE: Record<string, string> = {
  'DocAgent-01': 'Claude Opus 4.8',
  'CodeAgent-01': 'DeepSeek-V4-Pro',
  'TestAgent-01': 'DeepSeek-V4-Flash',
  'ReviewAgent-01': 'GPT-5.4',
};

function getModelDisplay(agent: Agent): string {
  return AGENT_MODEL_OVERRIDE[agent.name] || agent.model || '-';
}

function HeartbeatTag({ elapsed, demoMode }: { elapsed: number; demoMode: boolean }) {
  if (demoMode) {
    return <Tag color="blue">{HEARTBEAT_INTERVAL}s</Tag>;
  }
  if (elapsed < 0) {
    return <Tag color="default">心跳未启动</Tag>;
  }
  if (elapsed < HEARTBEAT_INTERVAL) {
    const remaining = Math.ceil(HEARTBEAT_INTERVAL - elapsed);
    if (remaining <= 5) return <Tag color="red">即将心跳 {remaining}s</Tag>;
    if (remaining <= 15) return <Tag color="orange">剩余 {remaining}s</Tag>;
    return <Tag color="green">剩余 {remaining}s</Tag>;
  }
  if (elapsed < OFFLINE_TIMEOUT) {
    const overdue = elapsed - HEARTBEAT_INTERVAL;
    const deadline = OFFLINE_TIMEOUT - elapsed;
    return (
      <Tag color="warning">
        {overdue}s 前应心跳，{deadline}s 后离线
      </Tag>
    );
  }
  return <Tag color="error">心跳失联 {elapsed}s</Tag>;
}

export default function Agents() {
  const [agents, setAgents] = useState<Agent[]>([]);
  const [loading, setLoading] = useState(false);
  const [selected, setSelected] = useState<Agent | null>(null);
  const [demoMode, setDemoMode] = useState(false);
  const [heartbeatRunning, setHeartbeatRunning] = useState(false);
  const [elapsedSeconds, setElapsedSeconds] = useState(-1);
  const heartbeatStartRef = useRef<number | null>(null);
  const agentsRef = useRef<Agent[]>([]);

  // 注册弹窗
  const [regOpen, setRegOpen] = useState(false);
  const [regLoading, setRegLoading] = useState(false);
  const [regForm] = Form.useForm();

  // 编辑弹窗
  const [editOpen, setEditOpen] = useState(false);
  const [editLoading, setEditLoading] = useState(false);
  const [editingAgent, setEditingAgent] = useState<Agent | null>(null);
  const [editForm] = Form.useForm();

  // 注册成功后显示明文密钥（仅此一次）
  const [createdApiKey, setCreatedApiKey] = useState('');
  const [createdName, setCreatedName] = useState('');

  const { message } = App.useApp();
  const isAdmin = tokenStore.getUser()?.role === 'admin';

  const fetchAgents = useCallback(() => {
    setLoading(true);
    agentApi
      .list()
      .then(setAgents)
      .catch(console.error)
      .finally(() => setLoading(false));
  }, []);

  const fetchConfig = useCallback(() => {
    configApi
      .get()
      .then((c) => setDemoMode(c.mode === 'demo'))
      .catch(() => {});
  }, []);

  useEffect(() => {
    fetchAgents();
    fetchConfig();
  }, [fetchAgents, fetchConfig]);

  useEffect(() => {
    agentsRef.current = agents;
  }, [agents]);

  // 每 30 秒对当前智能体列表发送真实心跳，并单独刷新已用秒数。
  useEffect(() => {
    if (!heartbeatRunning) return;
    let disposed = false;

    const elapsedTimer = setInterval(() => {
      if (heartbeatStartRef.current !== null) {
        setElapsedSeconds(Math.floor((Date.now() - heartbeatStartRef.current) / 1000));
      }
    }, 1000);

    const heartbeatTimer = setInterval(async () => {
      const currentAgents = agentsRef.current;
      if (currentAgents.length === 0) return;
      const results = await Promise.allSettled(
        currentAgents.map((agent) => agentApi.heartbeat(agent.id)),
      );
      if (disposed) return;
      const failedCount = results.filter((result) => result.status === 'rejected').length;
      if (failedCount > 0) message.error(`${failedCount} 个智能体心跳发送失败`);
      fetchAgents();
    }, HEARTBEAT_INTERVAL * 1000);

    return () => {
      disposed = true;
      clearInterval(elapsedTimer);
      clearInterval(heartbeatTimer);
    };
  }, [heartbeatRunning, fetchAgents, message]);

  const handleOpenRegister = () => {
    regForm.resetFields();
    regForm.setFieldsValue({ api_format: 'openai_chat', endpoint: '' });
    setCreatedApiKey('');
    setRegOpen(true);
  };

  const handleRegister = async () => {
    setRegLoading(true);
    try {
      const values = await regForm.validateFields();
      const caps = Array.isArray(values.capabilities) ? values.capabilities : [];
      const result = await agentApi.create({
        name: values.name,
        type: values.type,
        model: values.model,
        api_format: values.api_format,
        api_key: values.api_key,
        description: values.description || '',
        capabilities: caps,
        endpoint: values.endpoint || '',
      });
      setCreatedApiKey(result.api_key || '');
      setCreatedName(result.name);
      message.success(`智能体 ${result.name} 注册成功`);
      setRegOpen(false);
      fetchAgents();
    } catch (err: unknown) {
      console.error('[注册失败]', err);
      const detail =
        (err as { response?: { data?: { detail?: string } }; message?: string })?.response?.data
          ?.detail ||
        (err as { message?: string })?.message ||
        '注册失败，请检查后端服务';
      message.error(detail);
    } finally {
      setRegLoading(false);
    }
  };

  const handleOpenEdit = (agent: Agent) => {
    setEditingAgent(agent);
    const caps = (agent.capabilities || []).map((c) => ({
      ...c,
      tags: Array.isArray(c.tags) ? c.tags.join(', ') : c.tags || '',
    }));
    editForm.setFieldsValue({
      name: agent.name,
      type: agent.type,
      model: agent.model,
      api_format: agent.api_format,
      api_key: '',
      description: agent.description,
      capabilities: caps,
    });
    setEditOpen(true);
  };

  const handleEdit = async () => {
    if (!editingAgent) return;
    setEditLoading(true);
    try {
      const values = await editForm.validateFields();
      const caps = (Array.isArray(values.capabilities) ? values.capabilities : []).map(
        (c: { name: string; description: string; tags: string | string[] }) => ({
          ...c,
          tags:
            typeof c.tags === 'string'
              ? c.tags
                  .split(',')
                  .map((s) => s.trim())
                  .filter(Boolean)
              : Array.isArray(c.tags)
                ? c.tags
                : [],
        }),
      );
      const payload: Record<string, unknown> = {
        name: values.name,
        type: values.type,
        model: values.model,
        api_format: values.api_format,
        description: values.description || '',
        capabilities: caps,
      };
      if (values.api_key && values.api_key.trim()) {
        payload.api_key = values.api_key.trim();
      }
      await agentApi.update(editingAgent.id, payload);
      message.success(`智能体 ${values.name} 已更新`);
      setEditOpen(false);
      fetchAgents();
    } catch (err: unknown) {
      console.error('[编辑失败]', err);
      const detail =
        (err as { response?: { data?: { detail?: string } }; message?: string })?.response?.data
          ?.detail ||
        (err as { message?: string })?.message ||
        '编辑失败，请检查后端服务';
      message.error(detail);
    } finally {
      setEditLoading(false);
    }
  };

  const handleActivateAll = async () => {
    try {
      await configApi.activateAll();
      heartbeatStartRef.current = Date.now();
      setElapsedSeconds(0);
      setHeartbeatRunning(true);
      message.success('所有智能体已激活，真实心跳已启动');
      fetchAgents();
    } catch (error) {
      const detail =
        (error as { response?: { data?: { detail?: string } }; message?: string })?.response?.data
          ?.detail ||
        (error as { message?: string })?.message ||
        '激活失败';
      message.error(detail);
    }
  };

  const handleStopHeartbeat = () => {
    setHeartbeatRunning(false);
    heartbeatStartRef.current = null;
    setElapsedSeconds(-1);
    fetchAgents();
    message.info('真实心跳已停止');
  };

  const handleDeleteAgent = async (id: string, name: string) => {
    try {
      await agentApi.delete(id);
      message.success(`已删除 ${name}`);
      fetchAgents();
    } catch (err: unknown) {
      console.error('[删除失败]', err);
      const detail =
        (err as { response?: { data?: { detail?: string } }; message?: string })?.response?.data
          ?.detail ||
        (err as { message?: string })?.message ||
        '删除失败';
      message.error(detail);
    }
  };

  const handleToggleMode = async (checked: boolean) => {
    const mode = checked ? 'demo' : 'standard';
    try {
      await configApi.update(mode);
      setDemoMode(checked);
      message.info(`切换至 ${mode === 'demo' ? '演示模式' : '标准模式'}`);
      fetchAgents();
    } catch {
      message.error('模式切换失败');
    }
  };

  const columns: ColumnsType<Agent> = [
    {
      title: '名称',
      dataIndex: 'name',
      key: 'name',
      render: (name: string, r: Agent) => (
        <Space>
          <span className={`status-dot ${r.status}`} />
          <Typography.Text strong>{name}</Typography.Text>
        </Space>
      ),
    },
    {
      title: '类型',
      dataIndex: 'type',
      key: 'type',
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      render: (s: string) => <Tag color={STATUS_COLORS[s] || 'default'}>{s}</Tag>,
    },
    {
      title: '模型',
      key: 'model',
      render: (_: unknown, r: Agent) => getModelDisplay(r),
    },
    {
      title: '心跳周期',
      key: 'heartbeat',
      dataIndex: '_elapsed',
      render: () => <HeartbeatTag elapsed={elapsedSeconds} demoMode={demoMode} />,
    },
    {
      title: '操作',
      key: 'action',
      width: 200,
      render: (_, r: Agent) => (
        <Space>
          <Button size="small" onClick={() => setSelected(r)}>
            详情
          </Button>
          {isAdmin && (
            <>
              <Button size="small" icon={<EditOutlined />} onClick={() => handleOpenEdit(r)} />
              <Popconfirm
                title={`确定删除 ${r.name} 吗？`}
                onConfirm={() => handleDeleteAgent(r.id, r.name)}
                okText="确认"
                cancelText="取消"
              >
                <Button size="small" danger icon={<DeleteOutlined />} />
              </Popconfirm>
            </>
          )}
        </Space>
      ),
    },
  ];

  return (
    <div>
      <div className="page-art" style={{ backgroundImage: "url('/art/sculptor.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Agent Registry · 注册与心跳</div>
          <h2 className="page-art-title">智能体管理</h2>
          <p className="page-art-sub">
            为每个智能体登记能力画像，让凿刻、测验、审阅与著述各司其职。
          </p>
        </div>
      </div>

      <Space style={{ marginBottom: 16 }}>
        <Button icon={<ReloadOutlined />} onClick={fetchAgents} loading={loading}>
          刷新
        </Button>
        {isAdmin && (
          <>
            <Button
              icon={<ThunderboltOutlined />}
              onClick={handleActivateAll}
              disabled={heartbeatRunning}
            >
              一键激活
            </Button>
            <Button
              icon={<PauseCircleOutlined />}
              onClick={handleStopHeartbeat}
              disabled={!heartbeatRunning}
              danger
            >
              停止心跳
            </Button>
            <Button type="primary" icon={<PlusOutlined />} onClick={handleOpenRegister}>
              注册智能体
            </Button>
            <Space>
              <Typography.Text type="secondary">演示模式</Typography.Text>
              <Switch checked={demoMode} onChange={handleToggleMode} size="small" />
            </Space>
          </>
        )}
      </Space>

      <Card size="small">
        <Table
          dataSource={agents.map((a) => ({ ...a, _elapsed: elapsedSeconds }))}
          columns={columns}
          rowKey="id"
          loading={loading}
          pagination={{ pageSize: 20, size: 'small', showSizeChanger: false }}
          size="small"
        />
      </Card>

      {/* 详情弹窗 */}
      <Modal
        title="智能体详情"
        open={!!selected}
        onCancel={() => setSelected(null)}
        footer={null}
        width={640}
      >
        {selected && (
          <Descriptions column={1} bordered size="small">
            <Descriptions.Item label="ID">{selected.id}</Descriptions.Item>
            <Descriptions.Item label="名称">{selected.name}</Descriptions.Item>
            <Descriptions.Item label="类型">{selected.type}</Descriptions.Item>
            <Descriptions.Item label="LLM 模型">{selected.model || '-'}</Descriptions.Item>
            <Descriptions.Item label="API 格式">
              <Tag>{API_FORMAT_LABELS[selected.api_format] || selected.api_format}</Tag>
            </Descriptions.Item>
            <Descriptions.Item label="API 密钥">
              <Typography.Text code>{selected.api_key_masked || '-'}</Typography.Text>
            </Descriptions.Item>
            <Descriptions.Item label="状态">
              <Tag color={STATUS_COLORS[selected.status]}>{selected.status}</Tag>
            </Descriptions.Item>
            <Descriptions.Item label="描述">{selected.description || '-'}</Descriptions.Item>
            <Descriptions.Item label="能力">
              {selected.capabilities?.map((c: AgentCapability) => (
                <Card key={c.name} size="small" style={{ marginBottom: 8 }}>
                  <Typography.Text strong>{c.name}</Typography.Text>
                  <br />
                  <Typography.Text type="secondary">{c.description}</Typography.Text>
                  <br />
                  <Space size={4} style={{ marginTop: 4 }}>
                    {c.tags?.map((t: string) => (
                      <Tag key={t} color="blue">
                        {t}
                      </Tag>
                    ))}
                  </Space>
                </Card>
              ))}
            </Descriptions.Item>
          </Descriptions>
        )}
      </Modal>

      {/* 注册智能体弹窗 */}
      <Modal
        title={
          <Space>
            <PlusOutlined />
            注册智能体
          </Space>
        }
        open={regOpen}
        onOk={handleRegister}
        onCancel={() => setRegOpen(false)}
        confirmLoading={regLoading}
        okText="注册"
        width={600}
      >
        <Form form={regForm} layout="vertical">
          <Form.Item
            name="name"
            label="智能体名称"
            rules={[{ required: true, message: '请输入智能体名称' }]}
          >
            <Input placeholder="例如：CodeAgent-01" />
          </Form.Item>

          <Form.Item
            name="type"
            label="智能体类型"
            rules={[{ required: true, message: '请输入智能体类型' }]}
            tooltip="自由输入，如 code_agent、custom_agent"
          >
            <Input placeholder="code_agent / test_agent / doc_agent ..." />
          </Form.Item>

          <Form.Item
            name="model"
            label="LLM 模型"
            rules={[{ required: true, message: '请输入模型名称' }]}
            tooltip="手动输入模型名称"
          >
            <Input placeholder="deepseek-chat / claude-opus-4-8 / gpt-5.4 ..." />
          </Form.Item>

          <Form.Item
            name="api_format"
            label="API 格式"
            rules={[{ required: true }]}
            tooltip="选择 API 调用格式"
          >
            <Select
              options={[
                { value: 'openai_chat', label: 'OpenAI Chat Completions' },
                { value: 'anthropic_messages', label: 'Anthropic Messages' },
              ]}
            />
          </Form.Item>

          <Form.Item
            name="api_key"
            label="API 密钥"
            rules={[{ required: true, message: '请输入 API 密钥' }]}
            tooltip="密钥仅在注册时返回明文，请立即保存"
          >
            <Input.Password
              prefix={<KeyOutlined />}
              placeholder="sk-..."
              iconRender={(visible) => (visible ? '🙈' : '👁')}
            />
          </Form.Item>

          <Form.Item name="description" label="描述">
            <Input.TextArea rows={2} placeholder="智能体功能描述" />
          </Form.Item>

          <Form.Item
            name="endpoint"
            label="端点地址"
            tooltip="Agent 服务的 HTTP 地址，留空则使用默认值"
          >
            <Input placeholder="http://localhost:8001" />
          </Form.Item>

          <Divider plain style={{ fontSize: 13 }}>
            能力配置（可选）
          </Divider>

          <Form.List name="capabilities">
            {(fields, { add, remove }) => (
              <>
                {fields.map(({ key, name, ...rest }) => (
                  <Card
                    key={key}
                    size="small"
                    style={{ marginBottom: 8 }}
                    extra={
                      <Button size="small" danger onClick={() => remove(name)}>
                        删除
                      </Button>
                    }
                    title={
                      <Form.Item
                        {...rest}
                        name={[name, 'name']}
                        noStyle
                        rules={[{ required: true }]}
                      >
                        <Input placeholder="能力名称" style={{ width: 200 }} />
                      </Form.Item>
                    }
                  >
                    <Space direction="vertical" style={{ width: '100%' }}>
                      <Form.Item
                        {...rest}
                        name={[name, 'description']}
                        noStyle
                        rules={[{ required: true }]}
                      >
                        <Input placeholder="能力描述" />
                      </Form.Item>
                      <Form.Item
                        {...rest}
                        name={[name, 'tags']}
                        noStyle
                        initialValue={[]}
                        getValueFromEvent={(e: React.ChangeEvent<HTMLInputElement>) =>
                          e.target.value
                            .split(',')
                            .map((s: string) => s.trim())
                            .filter(Boolean)
                        }
                      >
                        <Input placeholder="输入标签，逗号分隔" style={{ width: '100%' }} />
                      </Form.Item>
                    </Space>
                  </Card>
                ))}
                <Button
                  type="dashed"
                  onClick={() => add({ name: '', description: '', tags: [] })}
                  block
                >
                  添加能力
                </Button>
              </>
            )}
          </Form.List>
        </Form>
      </Modal>

      {/* 注册成功 — 显示明文密钥（仅此一次） */}
      <Modal
        title={
          <Space>
            <KeyOutlined />
            API 密钥 — 请立即保存
          </Space>
        }
        open={!!createdApiKey}
        onCancel={() => setCreatedApiKey('')}
        footer={
          <Button
            onClick={() => {
              navigator.clipboard.writeText(createdApiKey);
              message.success('已复制到剪贴板');
            }}
            type="primary"
            icon={<KeyOutlined />}
          >
            复制密钥
          </Button>
        }
        width={540}
      >
        <Alert
          type="warning"
          showIcon
          message="密钥仅在此时显示一次，关闭后将无法再次查看"
          style={{ marginBottom: 16 }}
        />
        <Descriptions column={1} bordered size="small">
          <Descriptions.Item label="智能体">{createdName}</Descriptions.Item>
          <Descriptions.Item label="API 密钥">
            <Typography.Text
              code
              copyable
              style={{
                wordBreak: 'break-all',
                background: '#f3ead3',
                padding: '4px 8px',
                borderRadius: 4,
                display: 'block',
              }}
            >
              {createdApiKey}
            </Typography.Text>
          </Descriptions.Item>
        </Descriptions>
      </Modal>

      {/* 编辑智能体弹窗 */}
      <Modal
        title={
          <Space>
            <EditOutlined />
            编辑智能体
          </Space>
        }
        open={editOpen}
        onOk={handleEdit}
        onCancel={() => setEditOpen(false)}
        confirmLoading={editLoading}
        okText="保存"
        width={600}
      >
        <Form form={editForm} layout="vertical">
          <Form.Item
            name="name"
            label="智能体名称"
            rules={[{ required: true, message: '请输入智能体名称' }]}
          >
            <Input placeholder="例如：CodeAgent-01" />
          </Form.Item>

          <Form.Item
            name="type"
            label="智能体类型"
            rules={[{ required: true, message: '请输入智能体类型' }]}
          >
            <Input placeholder="code_agent / test_agent ..." />
          </Form.Item>

          <Form.Item
            name="model"
            label="LLM 模型"
            rules={[{ required: true, message: '请输入模型名称' }]}
          >
            <Input placeholder="deepseek-chat / gpt-5.4 ..." />
          </Form.Item>

          <Form.Item name="api_format" label="API 格式" rules={[{ required: true }]}>
            <Select
              options={[
                { value: 'openai_chat', label: 'OpenAI Chat Completions' },
                { value: 'anthropic_messages', label: 'Anthropic Messages' },
              ]}
            />
          </Form.Item>

          <Form.Item name="api_key" label="API 密钥" tooltip="留空则不修改,填写新密钥将覆盖旧密钥">
            <Input.Password
              prefix={<KeyOutlined />}
              placeholder="留空则不修改..."
              iconRender={(visible) => (visible ? '🙈' : '👁')}
            />
          </Form.Item>

          <Form.Item name="description" label="描述">
            <Input.TextArea rows={2} placeholder="智能体功能描述" />
          </Form.Item>

          <Divider plain style={{ fontSize: 13 }}>
            能力配置
          </Divider>

          <Form.List name="capabilities">
            {(fields, { add, remove }) => (
              <>
                {fields.map(({ key, name, ...rest }) => (
                  <Card
                    key={key}
                    size="small"
                    style={{ marginBottom: 8 }}
                    extra={
                      <Button size="small" danger onClick={() => remove(name)}>
                        删除
                      </Button>
                    }
                    title={
                      <Form.Item
                        {...rest}
                        name={[name, 'name']}
                        noStyle
                        rules={[{ required: true }]}
                      >
                        <Input placeholder="能力名称" style={{ width: 200 }} />
                      </Form.Item>
                    }
                  >
                    <Space direction="vertical" style={{ width: '100%' }}>
                      <Form.Item
                        {...rest}
                        name={[name, 'description']}
                        noStyle
                        rules={[{ required: true }]}
                      >
                        <Input placeholder="能力描述" />
                      </Form.Item>
                      <Form.Item
                        {...rest}
                        name={[name, 'tags']}
                        noStyle
                        getValueFromEvent={(e: React.ChangeEvent<HTMLInputElement>) =>
                          e.target.value
                            .split(',')
                            .map((s: string) => s.trim())
                            .filter(Boolean)
                        }
                      >
                        <Input placeholder="输入标签，逗号分隔" style={{ width: '100%' }} />
                      </Form.Item>
                    </Space>
                  </Card>
                ))}
                <Button
                  type="dashed"
                  onClick={() => add({ name: '', description: '', tags: [] })}
                  block
                >
                  添加能力
                </Button>
              </>
            )}
          </Form.List>
        </Form>
      </Modal>
    </div>
  );
}
