import { useState } from 'react';
import {
  Card, Space, Typography, Button, Radio, Alert, Tag, Divider,
  Table, Row, Col,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import {
  FileTextOutlined, ApiOutlined, LinkOutlined,
  ExpandOutlined, CompressOutlined,
} from '@ant-design/icons';

const { Title, Text } = Typography;

interface EndpointItem {
  method: string;
  path: string;
  desc: string;
  query?: string;
  body?: string;
}

const ENDPOINTS: EndpointItem[] = [
  // agents
  { method: 'GET', path: '/api/v1/agents', desc: '获取智能体列表', query: 'page, page_size' },
  { method: 'GET', path: '/api/v1/agents/{id}', desc: '获取智能体详情', body: '-' },
  { method: 'POST', path: '/api/v1/agents/{id}/heartbeat', desc: '手动发送心跳', body: '-' },
  { method: 'GET', path: '/api/v1/agents/{id}/register', desc: '注册智能体', body: '-' },
  // intents
  { method: 'POST', path: '/api/v1/intents', desc: '提交用户意图', body: '{user_input, project_id?, new_project_name?}' },
  { method: 'GET', path: '/api/v1/intents', desc: '获取意图列表', query: 'page, page_size' },
  { method: 'GET', path: '/api/v1/intents/{id}', desc: '获取意图详情', body: '-' },
  { method: 'DELETE', path: '/api/v1/intents/{id}', desc: '删除意图', body: '-' },
  // projects
  { method: 'POST', path: '/api/v1/projects/upload', desc: '上传项目 (zip / 文件夹)', body: 'multipart: file|files, name, description' },
  { method: 'GET', path: '/api/v1/projects', desc: '获取项目列表', query: 'page, page_size' },
  { method: 'GET', path: '/api/v1/projects/{id}', desc: '获取项目详情', body: '-' },
  { method: 'PUT', path: '/api/v1/projects/{id}/name', desc: '重命名项目', body: '{"name": "string"}' },
  { method: 'GET', path: '/api/v1/projects/{id}/tree', desc: '获取项目文件树', body: '-' },
  { method: 'GET', path: '/api/v1/projects/{id}/files/{path}', desc: '读取项目文件内容', body: '-' },
  { method: 'DELETE', path: '/api/v1/projects/{id}', desc: '删除项目及文件', body: '-' },
  // tasks
  { method: 'POST', path: '/api/v1/tasks', desc: '创建任务 (从意图)', body: '{"intent_id": "string"}' },
  { method: 'GET', path: '/api/v1/tasks', desc: '获取任务列表', query: 'page, page_size' },
  { method: 'GET', path: '/api/v1/tasks/{id}', desc: '获取任务详情 (含子任务)', body: '-' },
  { method: 'GET', path: '/api/v1/tasks/{id}/dag', desc: '获取任务 DAG 流程图', body: '-' },
  // executions
  { method: 'POST', path: '/api/v1/executions/{id}/start', desc: '启动任务执行', body: '-' },
  { method: 'POST', path: '/api/v1/executions/{id}/cancel', desc: '取消任务执行', body: '-' },
  // knowledge
  { method: 'GET', path: '/api/v1/knowledge/stats', desc: '知识库统计', body: '-' },
  { method: 'GET', path: '/api/v1/knowledge/search', desc: '知识库语义检索', query: 'q, top_k, agent_type' },
  { method: 'POST', path: '/api/v1/knowledge/clear', desc: '清空知识库', body: '-' },
  // messages
  { method: 'GET', path: '/api/v1/messages', desc: '获取消息日志', query: 'session_id, page, page_size' },
  // skills
  { method: 'GET', path: '/api/v1/skills', desc: '获取技能列表', body: '-' },
  { method: 'POST', path: '/api/v1/skills', desc: '创建技能', body: '{name, display_name, ...}' },
  { method: 'GET', path: '/api/v1/skills/{id}', desc: '获取技能详情', body: '-' },
  { method: 'PUT', path: '/api/v1/skills/{id}', desc: '更新技能', body: '{display_name, ...}' },
  { method: 'DELETE', path: '/api/v1/skills/{id}', desc: '删除技能', body: '-' },
  { method: 'POST', path: '/api/v1/skills/{id}/toggle', desc: '启用/禁用技能', body: '-' },
  { method: 'POST', path: '/api/v1/skills/upload', desc: '上传 SKILL.md', body: 'multipart/form-data' },
  // config
  { method: 'GET', path: '/api/v1/config', desc: '获取系统配置', body: '-' },
  { method: 'PUT', path: '/api/v1/config', desc: '更新系统配置', body: '{"mode": "demo|standard"}' },
  { method: 'POST', path: '/api/v1/config/activate-all', desc: '批量激活智能体', body: '-' },
  // websocket
  { method: 'WS', path: '/api/v1/ws', desc: 'WebSocket 实时推送', body: '-' },
  // health
  { method: 'GET', path: '/health', desc: '系统健康检查', body: '-' },
  { method: 'GET', path: '/openapi.json', desc: 'OpenAPI JSON 描述', body: '-' },
];

const METHOD_COLORS: Record<string, string> = {
  GET: 'green', POST: 'blue', PUT: 'orange', DELETE: 'red', WS: 'purple',
};

type ViewMode = 'table' | 'swagger';

export default function ApiDocs() {
  const [viewMode, setViewMode] = useState<ViewMode>('table');
  const [iframeFull, setIframeFull] = useState(false);

  const columns: ColumnsType<EndpointItem> = [
    {
      title: '方法', dataIndex: 'method', key: 'method', width: 80,
      render: (m: string) => (
        <Tag color={METHOD_COLORS[m] || 'default'} style={{ fontWeight: 'bold', fontFamily: 'monospace' }}>{m}</Tag>
      ),
    },
    {
      title: '路径', dataIndex: 'path', key: 'path',
      render: (p: string) => <Text code style={{ fontSize: 13 }}>{p}</Text>,
    },
    { title: '说明', dataIndex: 'desc', key: 'desc' },
    {
      title: '参数 / Body', key: 'params', width: 320,
      render: (_: unknown, r: EndpointItem) => {
        const val = r.query || r.body || '-';
        if (val === '-') return <Text type="secondary">-</Text>;
        const isMultipart = val.startsWith('multipart');
        return (
          <Text
            type={isMultipart ? 'warning' : 'secondary'}
            style={{ fontSize: 12, fontFamily: 'monospace', wordBreak: 'break-all' }}
          >
            {val}
          </Text>
        );
      },
    },
  ];

  const swaggerUrl = 'http://localhost:8000/docs';

  return (
    <div>
      <Space style={{ marginBottom: 16 }}>
        <FileTextOutlined style={{ fontSize: 18, color: '#a9825f' }} />
        <Title level={4} style={{ margin: 0 }}>API 接口文档</Title>
      </Space>

      <Alert
        type="info" showIcon
        message="IACP API v1.0.0"
        description={`共 ${ENDPOINTS.length} 个接口 · 基于 FastAPI + IoA 协议 · 遵循 RESTful 风格`}
        style={{ marginBottom: 16 }}
      />

      <Row gutter={[12, 12]} style={{ marginBottom: 16 }} align="middle">
        <Col>
          <Radio.Group value={viewMode} onChange={(e) => setViewMode(e.target.value)} size="small" optionType="button">
            <Radio.Button value="table">接口列表</Radio.Button>
            <Radio.Button value="swagger">Swagger UI</Radio.Button>
          </Radio.Group>
        </Col>
        <Col flex="auto" />
        <Col>
          <Space>
            <a href={swaggerUrl} target="_blank" rel="noopener noreferrer">
              <Button icon={<LinkOutlined />} size="small">新窗口打开 Swagger</Button>
            </a>
            <a href="http://localhost:8000/openapi.json" target="_blank" rel="noopener noreferrer">
              <Button icon={<LinkOutlined />} size="small">OpenAPI JSON</Button>
            </a>
          </Space>
        </Col>
      </Row>

      {viewMode === 'table' ? (
        <Card>
          <Table
            dataSource={ENDPOINTS} columns={columns}
            rowKey={(r) => `${r.method}-${r.path}`}
            pagination={{ pageSize: 50, showSizeChanger: false }}
            size="small"
          />
        </Card>
      ) : (
        <Card
          title={<Space><ApiOutlined />Swagger UI (localhost:8000/docs)</Space>}
          extra={
            <Button size="small" icon={iframeFull ? <CompressOutlined /> : <ExpandOutlined />}
              onClick={() => setIframeFull(!iframeFull)} />
          }
          styles={{ body: { padding: 0 } }}
        >
          <iframe
            src={swaggerUrl}
            style={{ width: '100%', height: iframeFull ? 'calc(100vh - 220px)' : 600, border: 'none' }}
            title="Swagger UI"
          />
        </Card>
      )}

      <Divider />

      <Card title="数据模型一览" size="small">
        <Row gutter={[12, 12]}>
          {[
            { name: 'Agent', desc: '智能体', table: 'agents' },
            { name: 'Intent', desc: '用户意图', table: 'intents' },
            { name: 'Project', desc: '代码项目', table: 'projects' },
            { name: 'Task', desc: '编排任务', table: 'tasks' },
            { name: 'SubTask', desc: '子任务', table: 'subtasks' },
            { name: 'Message', desc: 'IoA 消息', table: 'messages' },
            { name: 'SystemConfig', desc: '系统配置', table: 'system_config' },
            { name: 'SkillConfig', desc: '技能配置', table: 'skill_configs' },
          ].map((m) => (
            <Col xs={12} sm={8} md={6} key={m.name}>
              <Card size="small" styles={{ body: { padding: '10px 14px' } }}>
                <Text strong>{m.name}</Text><br />
                <Text type="secondary" style={{ fontSize: 12 }}>{m.desc}</Text><br />
                <Text code style={{ fontSize: 11 }}>{m.table}</Text>
              </Card>
            </Col>
          ))}
        </Row>
      </Card>
    </div>
  );
}
