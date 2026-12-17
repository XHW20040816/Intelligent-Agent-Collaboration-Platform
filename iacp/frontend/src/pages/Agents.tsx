import { useEffect, useState, useCallback } from 'react';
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
  Form,
  Input,
  Select,
  Divider,
  Alert,
} from 'antd';
import {
  ReloadOutlined,
  ThunderboltOutlined,
  DeleteOutlined,
  PlusOutlined,
  KeyOutlined,
  EditOutlined,
  PlayCircleOutlined,
  PoweroffOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import { agentApi, configApi, tokenStore, fetchAllPages } from '../api';
import type { Agent, AgentCapability, AgentRuntimeInfo } from '../types';

/** 心跳周期（秒），与后端 Settings.agent_heartbeat_interval 一致 */
const HEARTBEAT_INTERVAL = 30;
/** 离线超时（秒），与后端 Settings.agent_offline_timeout 一致 */
const OFFLINE_TIMEOUT = 90;
/** 本地只做展示刷新，不发任何心跳请求 */
const CLOCK_TICK_MS = 5000;

const STATUS_COLORS: Record<string, string> = {
  pending: 'default',
  online: 'success',
  offline: 'error',
  busy: 'warning',
  error: 'error',
};

const API_FORMAT_LABELS: Record<string, string> = {
  openai_chat: 'OpenAI Chat Completions',
  anthropic_messages: 'Anthropic Messages',
};

/** 从 axios 错误里取出后端 detail（托管启动失败会带明确原因，如未配置模型） */
function errorDetail(err: unknown, fallback: string): string {
  return (
    (err as { response?: { data?: { detail?: string } }; message?: string })?.response?.data
      ?.detail ||
    (err as { message?: string })?.message ||
    fallback
  );
}

function HeartbeatTag({ lastHeartbeat, now }: { lastHeartbeat?: string; now: number }) {
  const timestamp = lastHeartbeat ? Date.parse(lastHeartbeat) : NaN;
  if (Number.isNaN(timestamp)) {
    return <Tag color="default">未上报</Tag>;
  }
  const elapsed = Math.max(0, Math.floor((now - timestamp) / 1000));
  if (elapsed >= OFFLINE_TIMEOUT) {
    return <Tag color="error">已失联 {elapsed}s</Tag>;
  }
  if (elapsed >= HEARTBEAT_INTERVAL) {
    return <Tag color="warning">{elapsed}s 前</Tag>;
  }
  return <Tag color="success">{elapsed}s 前</Tag>;
}

export default function Agents() {
  const [agents, setAgents] = useState<Agent[]>([]);
  const [loading, setLoading] = useState(false);
  const [selected, setSelected] = useState<Agent | null>(null);
  const [now, setNow] = useState(() => Date.now());

  // 注册弹窗
  const [regOpen, setRegOpen] = useState(false);
  const [regLoading, setRegLoading] = useState(false);
  const [regForm] = Form.useForm();

  // 管理员注册全局智能体弹窗（POST /agents）
  const [globalOpen, setGlobalOpen] = useState(false);
  const [globalLoading, setGlobalLoading] = useState(false);
  const [globalForm] = Form.useForm();
  const [approveBusy, setApproveBusy] = useState('');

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

  // 托管进程运行态：按 agent_id 缓存，未查询到的行显示"—"（内置智能体没有
  // 托管权限，后端返回 404，不应弹错误打扰用户）
  const [runtimes, setRuntimes] = useState<Record<string, AgentRuntimeInfo>>({});
  const [runtimeBusy, setRuntimeBusy] = useState('');

  const refreshRuntimes = useCallback(async (rows: Agent[]) => {
    if (typeof agentApi.runtime !== 'function') return;
    const entries = await Promise.all(
      rows.map(async (a) => {
        try {
          return [a.id, await agentApi.runtime(a.id)] as const;
        } catch {
          return null;
        }
      }),
    );
    setRuntimes((prev) => {
      const next = { ...prev };
      for (const entry of entries) {
        if (entry) next[entry[0]] = entry[1];
      }
      return next;
    });
  }, []);

  const fetchAgents = useCallback(() => {
    setLoading(true);
    fetchAllPages<Agent>((page, size) => agentApi.list(page, size))
      .then((rows: Agent[]) => {
        setAgents(rows);
        void refreshRuntimes(rows);
      })
      .catch((error: unknown) => console.error(error))
      .finally(() => setLoading(false));
  }, [refreshRuntimes]);

  useEffect(() => {
    fetchAgents();
  }, [fetchAgents]);

  // 仅用于刷新“最近心跳”的本地计时，不向后端发送任何请求。
  // 真实心跳只由 Agent 自己带专属令牌上报，浏览器不应替它们发心跳。
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), CLOCK_TICK_MS);
    return () => clearInterval(timer);
  }, []);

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
      const result = await agentApi.create({
        name: values.name,
        type: values.type,
        model: values.model,
        api_format: values.api_format,
        base_url: values.base_url || '',
        api_key: values.api_key,
        description: values.description || '',
      });
      setCreatedApiKey(result.api_key || '');
      setCreatedName(result.name);
      message.success(`已添加智能体 ${result.name}`);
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

  const handleOpenGlobal = () => {
    globalForm.resetFields();
    globalForm.setFieldsValue({ api_format: 'openai_chat' });
    setGlobalOpen(true);
  };

  const handleCreateGlobal = async () => {
    setGlobalLoading(true);
    try {
      const values = await globalForm.validateFields();
      const result = await agentApi.createGlobal({
        name: values.name,
        type: values.type,
        model: values.model,
        api_format: values.api_format,
        base_url: values.base_url || '',
        api_key: values.api_key,
        description: values.description || '',
        endpoint: values.endpoint || '',
      });
      if (result.api_key) {
        setCreatedApiKey(result.api_key);
        setCreatedName(result.name);
      }
      message.success(`已注册全局智能体 ${result.name}`);
      setGlobalOpen(false);
      fetchAgents();
    } catch (err: unknown) {
      const fields = (err as { errorFields?: { name: (string | number)[] }[] })?.errorFields;
      if (Array.isArray(fields) && fields.length) {
        message.error(`请检查表单必填项：${fields.map((f) => f.name.join('.')).join('、')}`);
        return;
      }
      message.error(errorDetail(err, '注册全局智能体失败'));
    } finally {
      setGlobalLoading(false);
    }
  };

  const handleApprove = async (agent: Agent) => {
    setApproveBusy(agent.id);
    try {
      await agentApi.approve(agent.id);
      message.success(`已审批 ${agent.name}`);
      fetchAgents();
    } catch (err: unknown) {
      message.error(errorDetail(err, '审批失败'));
    } finally {
      setApproveBusy('');
    }
  };

  const handleOpenEdit = (agent: Agent) => {
    setEditingAgent(agent);
    const caps = (agent.capabilities || []).map((c) => ({
      ...c,
      // 后端历史数据里的 runtime 能力没有 description（值为 null），
      // 原样塞进表单会让"能力描述"这个必填项校验失败，表现为保存时
      // 只弹一句"编辑失败，请检查后端服务"，且请求根本没发出去。
      name: c.name || '',
      description: c.description || '',
      tags: Array.isArray(c.tags) ? c.tags.join(', ') : c.tags || '',
    }));
    editForm.setFieldsValue({
      name: agent.name,
      type: agent.type,
      model: agent.model,
      api_format: agent.api_format,
      base_url: agent.base_url || '',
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
        base_url: values.base_url || '',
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
      // 表单校验失败时 antd 抛的是 { errorFields }（没有 response/message），
      // 之前会被当成后端错误，提示成"请检查后端服务"，实际请求根本没发出去。
      const fields = (err as { errorFields?: { name: (string | number)[] }[] })?.errorFields;
      if (Array.isArray(fields) && fields.length) {
        message.error(`请检查表单必填项：${fields.map((f) => f.name.join('.')).join('、')}`);
        return;
      }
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
      const result = await configApi.activateAll();
      message.success(`已审批 ${result.activated ?? 0} 个待上线智能体`);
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

  const handleStartRuntime = async (agent: Agent) => {
    setRuntimeBusy(agent.id);
    try {
      const res = await agentApi.startRuntime(agent.id);
      setRuntimes((prev) => ({
        ...prev,
        [agent.id]: { ...res.runtime, supported: true },
      }));
      message.success(`已启动 ${agent.name} 的托管服务`);
      // 端点由后端起进程后回填，刷新一次列表才能看到新的 endpoint
      fetchAgents();
    } catch (err: unknown) {
      console.error('[启动托管失败]', err);
      message.error(errorDetail(err, '启动托管服务失败'));
    } finally {
      setRuntimeBusy('');
    }
  };

  const handleStopRuntime = async (agent: Agent) => {
    setRuntimeBusy(agent.id);
    try {
      const res = await agentApi.stopRuntime(agent.id);
      setRuntimes((prev) => ({
        ...prev,
        [agent.id]: { ...(prev[agent.id] || { running: false }), running: false, supported: true },
      }));
      message.success(
        res.stopped ? `已停止 ${agent.name} 的托管服务` : `${agent.name} 的托管服务当前未运行`,
      );
      fetchAgents();
    } catch (err: unknown) {
      console.error('[停止托管失败]', err);
      message.error(errorDetail(err, '停止托管服务失败'));
    } finally {
      setRuntimeBusy('');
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
      render: (_: unknown, r: Agent) => r.model || '-',
    },
    {
      title: '最近心跳',
      key: 'heartbeat',
      render: (_: unknown, r: Agent) => <HeartbeatTag lastHeartbeat={r.last_heartbeat} now={now} />,
    },
    {
      title: '托管',
      key: 'runtime',
      width: 96,
      render: (_: unknown, r: Agent) => {
        const rt = runtimes[r.id];
        if (!rt) return <Typography.Text type="secondary">—</Typography.Text>;
        if (rt.supported === false) return <Tag>不支持</Tag>;
        return rt.running ? <Tag color="success">运行中</Tag> : <Tag>未运行</Tag>;
      },
    },
    {
      title: '操作',
      key: 'action',
      width: 260,
      render: (_, r: Agent) => (
        <Space>
          <Button size="small" onClick={() => setSelected(r)}>
            详情
          </Button>
          {isAdmin && String(r.status) === 'pending' && (
            <Button
              size="small"
              type="primary"
              loading={approveBusy === r.id}
              onClick={() => handleApprove(r)}
            >
              审批
            </Button>
          )}
          <Button
            size="small"
            icon={runtimes[r.id]?.running ? <PoweroffOutlined /> : <PlayCircleOutlined />}
            loading={runtimeBusy === r.id}
            onClick={() => (runtimes[r.id]?.running ? handleStopRuntime(r) : handleStartRuntime(r))}
          >
            {runtimes[r.id]?.running ? '停止服务' : '启动服务'}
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
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/agents.jpg')" }}>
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
          <Button icon={<ThunderboltOutlined />} onClick={handleActivateAll}>
            审批待上线
          </Button>
        )}
        {isAdmin && <Button onClick={handleOpenGlobal}>注册全局智能体</Button>}
        <Button type="primary" icon={<PlusOutlined />} onClick={handleOpenRegister}>
          新增我的智能体
        </Button>
      </Space>

      <Card size="small">
        <Table
          dataSource={agents}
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
            <Descriptions.Item label="API 地址">
              <Typography.Text code>{selected.base_url || '自动推断'}</Typography.Text>
            </Descriptions.Item>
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

      {/* 新增我的智能体弹窗 */}
      <Modal
        title={
          <Space>
            <PlusOutlined />
            新增我的智能体
          </Space>
        }
        open={regOpen}
        onOk={handleRegister}
        onCancel={() => setRegOpen(false)}
        confirmLoading={regLoading}
        okText="创建"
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
            tooltip="由用户填写实际模型名，例如 gpt-4o、claude-sonnet-4-5 或中转站模型名"
          >
            <Input placeholder="gpt-4o / claude-sonnet-4-5 / 你的模型名" />
          </Form.Item>

          <Form.Item
            name="api_format"
            label="API 格式"
            rules={[{ required: true }]}
            tooltip="只支持这两种格式：OpenAI 兼容接口选 Chat Completions；Claude/Anthropic 接口选 Messages"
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

          <Form.Item
            name="base_url"
            label="API 地址（Base URL）"
            tooltip="OpenAI 兼容接口填到 /v1，如 https://api.openai.com/v1；Anthropic 格式必须填写，如 https://api.anthropic.com"
          >
            <Input placeholder="https://api.openai.com/v1 或 https://api.anthropic.com" />
          </Form.Item>

          <Form.Item name="description" label="描述">
            <Input.TextArea rows={2} placeholder="智能体功能描述" />
          </Form.Item>
        </Form>
      </Modal>

      {/* 管理员：注册全局智能体（对所有用户可见，由管理员维护模型配置） */}
      <Modal
        title="注册全局智能体"
        open={globalOpen}
        onOk={handleCreateGlobal}
        onCancel={() => setGlobalOpen(false)}
        confirmLoading={globalLoading}
        okText="注册"
        width={600}
      >
        <Alert
          type="info"
          showIcon
          message="全局智能体归属系统（owner 为空），所有用户共享；模型密钥仅管理员可配置。"
          style={{ marginBottom: 16 }}
        />
        <Form form={globalForm} layout="vertical">
          <Form.Item
            name="name"
            label="智能体名称"
            rules={[{ required: true, message: '请输入智能体名称' }]}
          >
            <Input placeholder="例如：GlobalCodeAgent" />
          </Form.Item>
          <Form.Item
            name="type"
            label="智能体类型"
            rules={[{ required: true, message: '请输入智能体类型' }]}
          >
            <Input placeholder="code_agent / test_agent / doc_agent ..." />
          </Form.Item>
          <Form.Item
            name="model"
            label="LLM 模型"
            rules={[{ required: true, message: '请输入模型名称' }]}
          >
            <Input placeholder="gpt-4o / claude-sonnet-4-5" />
          </Form.Item>
          <Form.Item name="api_format" label="API 格式" rules={[{ required: true }]}>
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
          >
            <Input.Password prefix={<KeyOutlined />} placeholder="sk-..." />
          </Form.Item>
          <Form.Item name="base_url" label="API 地址（Base URL）">
            <Input placeholder="https://api.openai.com/v1 或 https://api.anthropic.com" />
          </Form.Item>
          <Form.Item
            name="endpoint"
            label="Agent 服务端点"
            tooltip="留空表示注册后等待 Agent 进程自注册上报端点"
          >
            <Input placeholder="http://localhost:8001" />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input.TextArea rows={2} placeholder="智能体功能描述" />
          </Form.Item>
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
            tooltip="由用户填写实际模型名，例如 gpt-4o、claude-sonnet-4-5 或中转站模型名"
          >
            <Input placeholder="gpt-4o / claude-sonnet-4-5 / 你的模型名" />
          </Form.Item>

          <Form.Item
            name="api_format"
            label="API 格式"
            rules={[{ required: true }]}
            tooltip="只支持这两种格式：OpenAI 兼容接口选 Chat Completions；Claude/Anthropic 接口选 Messages"
          >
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

          <Form.Item
            name="base_url"
            label="API 地址（Base URL）"
            tooltip="OpenAI 兼容接口填到 /v1；Anthropic 格式必须填写。OpenAI 兼容格式留空时可按常见模型名推断"
          >
            <Input placeholder="https://api.openai.com/v1 或 https://api.anthropic.com" />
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
                      <Form.Item {...rest} name={[name, 'description']} noStyle>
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
