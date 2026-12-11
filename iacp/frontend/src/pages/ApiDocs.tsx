import { useEffect, useMemo, useState } from 'react';
import { Card, Space, Typography, Button, Radio, Alert, Tag, Divider, Table, Row, Col } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { ApiOutlined, LinkOutlined, ExpandOutlined, CompressOutlined } from '@ant-design/icons';

const { Text } = Typography;

interface EndpointItem {
  method: string;
  path: string;
  desc: string;
  query?: string;
  body?: string;
}

interface OpenApiParameter {
  name?: string;
  in?: string;
}

interface OpenApiOperation {
  summary?: string;
  description?: string;
  tags?: string[];
  parameters?: OpenApiParameter[];
  requestBody?: {
    content?: Record<string, unknown>;
  };
}

interface OpenApiDocument {
  paths?: Record<string, Record<string, OpenApiOperation>>;
}

/** 与 backend/app/api/v1 路由逐项对应的离线回退列表。 */
const FALLBACK_ENDPOINTS: EndpointItem[] = [
  { method: 'GET', path: '/health', desc: '公开探活（整体状态 + 图投影三态）' },
  { method: 'GET', path: '/health/ready', desc: '就绪探针（依赖不可用时 503）' },
  { method: 'GET', path: '/api/v1/health', desc: 'API v1 公开探活' },
  {
    method: 'GET',
    path: '/api/v1/system/health',
    desc: '登录后系统健康明细（DB/Redis/存储/并发/图投影）',
  },
  {
    method: 'POST',
    path: '/api/v1/auth/register',
    desc: '用户注册',
    body: '{username, password, nickname?, bootstrap_token?}',
  },
  { method: 'POST', path: '/api/v1/auth/login', desc: '用户登录', body: '{username, password}' },
  { method: 'POST', path: '/api/v1/auth/refresh', desc: '刷新访问令牌', body: '{refresh_token}' },
  { method: 'POST', path: '/api/v1/auth/logout', desc: '用户注销', body: '{refresh_token}' },
  { method: 'GET', path: '/api/v1/users', desc: '获取用户列表' },
  { method: 'GET', path: '/api/v1/users/{user_id}', desc: '获取用户详情' },
  { method: 'PUT', path: '/api/v1/users/{user_id}/status', desc: '更新用户状态', body: '{status}' },
  {
    method: 'PUT',
    path: '/api/v1/users/{user_id}/team',
    desc: '分配/移出团队（team_id 为 null 表示移出）',
    body: '{team_id}',
  },
  { method: 'GET', path: '/api/v1/teams', desc: '获取团队列表（登录可读）' },
  { method: 'POST', path: '/api/v1/teams', desc: '新建团队', body: '{name, description?}' },
  {
    method: 'DELETE',
    path: '/api/v1/teams/{team_id}',
    desc: '删除团队（成员移出、团队条目收回私有）',
  },
  {
    method: 'POST',
    path: '/api/v1/agents',
    desc: '注册智能体',
    body: '{name, type, model, api_format, ...}',
  },
  { method: 'GET', path: '/api/v1/agents', desc: '获取智能体列表', query: 'page, page_size' },
  { method: 'GET', path: '/api/v1/agents/{agent_id}', desc: '获取智能体详情' },
  {
    method: 'PUT',
    path: '/api/v1/agents/{agent_id}',
    desc: '更新智能体配置',
    body: '{name?, type?, model?, ...}',
  },
  { method: 'POST', path: '/api/v1/agents/{agent_id}/heartbeat', desc: '发送智能体心跳' },
  { method: 'DELETE', path: '/api/v1/agents/{agent_id}', desc: '删除智能体' },
  {
    method: 'POST',
    path: '/api/v1/intents',
    desc: '提交用户意图',
    body: '{user_input, project_id?, new_project_name?}',
  },
  { method: 'GET', path: '/api/v1/intents', desc: '获取意图列表', query: 'page, page_size' },
  { method: 'GET', path: '/api/v1/intents/{intent_id}', desc: '获取意图详情' },
  { method: 'DELETE', path: '/api/v1/intents/{intent_id}', desc: '删除意图' },
  {
    method: 'POST',
    path: '/api/v1/projects/upload',
    desc: '上传项目（zip / 文件夹）',
    body: 'multipart/form-data: file|files, name, description',
  },
  { method: 'GET', path: '/api/v1/projects', desc: '获取项目列表', query: 'page, page_size' },
  { method: 'GET', path: '/api/v1/projects/{project_id}', desc: '获取项目详情' },
  { method: 'PUT', path: '/api/v1/projects/{project_id}/name', desc: '重命名项目', body: '{name}' },
  { method: 'GET', path: '/api/v1/projects/{project_id}/tree', desc: '获取项目文件树' },
  {
    method: 'GET',
    path: '/api/v1/projects/{project_id}/download/{file_path}',
    desc: '下载项目文件',
  },
  {
    method: 'GET',
    path: '/api/v1/projects/{project_id}/files/{file_path}',
    desc: '读取项目文件内容',
  },
  {
    method: 'PUT',
    path: '/api/v1/projects/{project_id}/files/{file_path}',
    desc: '保存项目文件内容',
    body: '{content}',
  },
  { method: 'DELETE', path: '/api/v1/projects/{project_id}', desc: '删除项目及文件' },
  { method: 'POST', path: '/api/v1/tasks', desc: '从意图创建任务', body: '{intent_id}' },
  { method: 'GET', path: '/api/v1/tasks', desc: '获取任务列表', query: 'page, page_size' },
  { method: 'GET', path: '/api/v1/tasks/{task_id}', desc: '获取任务详情（含子任务与 DAG）' },
  { method: 'POST', path: '/api/v1/executions/{task_id}/start', desc: '启动任务执行' },
  { method: 'POST', path: '/api/v1/executions/{task_id}/cancel', desc: '取消任务执行' },
  { method: 'GET', path: '/api/v1/knowledge/stats', desc: '知识库统计' },
  {
    method: 'GET',
    path: '/api/v1/knowledge/documents',
    desc: '知识库文档列表',
    query: 'offset, limit',
  },
  {
    method: 'GET',
    path: '/api/v1/knowledge/search',
    desc: '知识库语义检索',
    query: 'q, top_k, agent_type',
  },
  { method: 'POST', path: '/api/v1/knowledge/clear', desc: '清空知识库' },
  { method: 'POST', path: '/api/v1/knowledge/organize', desc: '整理知识库', body: '{top_n}' },
  {
    method: 'GET',
    path: '/api/v1/knowledge/articles',
    desc: '获取知识文章列表',
    query: 'offset, limit',
  },
  { method: 'GET', path: '/api/v1/knowledge/articles/{article_id}', desc: '获取知识文章详情' },
  {
    method: 'PATCH',
    path: '/api/v1/knowledge/articles/{article_id}',
    desc: '调整文章可见范围（仅所有者/管理员）',
    body: '{visibility, project_id?, team_id?}',
  },
  { method: 'DELETE', path: '/api/v1/knowledge/articles/{article_id}', desc: '删除知识文章' },
  {
    method: 'GET',
    path: '/api/v1/knowledge/quality',
    desc: '知识质量报告（空内容/过短/重复/注入指令/疑似密钥）',
    query: 'limit（默认 500，上限 5000）',
  },
  { method: 'GET', path: '/api/v1/knowledge/ontology', desc: '获取本体概念' },
  {
    method: 'POST',
    path: '/api/v1/knowledge/ontology',
    desc: '创建本体概念',
    body: '{name, definition?, synonyms?, domain?, parent_id?}',
  },
  { method: 'GET', path: '/api/v1/knowledge/query', desc: '知识库综合查询', query: 'q, top_k' },
  {
    method: 'GET',
    path: '/api/v1/messages',
    desc: '获取消息日志',
    query: 'session_id, page, page_size',
  },
  { method: 'GET', path: '/api/v1/skills', desc: '获取技能列表' },
  { method: 'GET', path: '/api/v1/skills/{skill_id}', desc: '获取技能详情' },
  { method: 'POST', path: '/api/v1/skills', desc: '创建技能', body: '{name, display_name, ...}' },
  {
    method: 'PUT',
    path: '/api/v1/skills/{skill_id}',
    desc: '更新技能',
    body: '{display_name?, description?, enabled?, content?, config?}',
  },
  { method: 'DELETE', path: '/api/v1/skills/{skill_id}', desc: '删除技能' },
  { method: 'POST', path: '/api/v1/skills/{skill_id}/toggle', desc: '启用/禁用技能' },
  {
    method: 'POST',
    path: '/api/v1/skills/upload',
    desc: '上传 SKILL.md',
    body: 'multipart/form-data: file',
  },
  { method: 'POST', path: '/api/v1/config/activate-all', desc: '批量激活智能体' },
  { method: 'WS', path: '/api/v1/ws', desc: 'WebSocket 实时推送' },
  { method: 'GET', path: '/docs', desc: 'Swagger UI' },
  { method: 'GET', path: '/openapi.json', desc: 'OpenAPI JSON 描述' },
];

const METHOD_COLORS: Record<string, string> = {
  GET: 'green',
  POST: 'blue',
  PUT: 'orange',
  PATCH: 'cyan',
  DELETE: 'red',
  WS: 'purple',
};

const HTTP_METHODS = new Set(['get', 'post', 'put', 'patch', 'delete', 'options', 'head']);
const BACKEND_ORIGIN = (import.meta.env.VITE_BACKEND_ORIGIN || '').replace(/\/$/, '');

function endpointsFromOpenApi(doc: OpenApiDocument): EndpointItem[] {
  const fallback = new Map(FALLBACK_ENDPOINTS.map((item) => [`${item.method} ${item.path}`, item]));
  const endpoints: EndpointItem[] = [];

  Object.entries(doc.paths || {}).forEach(([path, operations]) => {
    Object.entries(operations).forEach(([rawMethod, operation]) => {
      const method = rawMethod.toUpperCase();
      if (!HTTP_METHODS.has(rawMethod)) return;
      const key = `${method} ${path}`;
      const staticItem = fallback.get(key);
      const queryNames = [
        ...new Set(
          (operation.parameters || [])
            .filter((parameter) => parameter.in === 'query' && parameter.name)
            .map((parameter) => parameter.name as string),
        ),
      ];
      const contentTypes = Object.keys(operation.requestBody?.content || {});
      const body =
        contentTypes.length > 0
          ? contentTypes.some((type) => type.includes('multipart/form-data'))
            ? `multipart/form-data${staticItem?.body ? `: ${staticItem.body.split(':').slice(1).join(':').trim()}` : ''}`
            : contentTypes.includes('application/json')
              ? staticItem?.body || 'JSON Body'
              : contentTypes.join(' | ')
          : staticItem?.body;

      endpoints.push({
        method,
        path,
        desc:
          staticItem?.desc ||
          operation.summary ||
          operation.description?.split('\n')[0] ||
          operation.tags?.[0] ||
          'API 接口',
        query: queryNames.length > 0 ? queryNames.join(', ') : staticItem?.query,
        body,
      });
    });
  });

  endpoints.push({ method: 'WS', path: '/api/v1/ws', desc: 'WebSocket 实时推送' });
  return endpoints;
}

type ViewMode = 'table' | 'swagger';

export default function ApiDocs() {
  const [viewMode, setViewMode] = useState<ViewMode>('table');
  const [iframeFull, setIframeFull] = useState(false);
  const [openapiEndpoints, setOpenapiEndpoints] = useState<EndpointItem[] | null>(null);
  const [openapiError, setOpenapiError] = useState(false);
  const endpoints = useMemo(() => openapiEndpoints || FALLBACK_ENDPOINTS, [openapiEndpoints]);

  useEffect(() => {
    let active = true;
    fetch(`${BACKEND_ORIGIN}/openapi.json`)
      .then((response) => {
        if (!response.ok) throw new Error('OpenAPI 加载失败');
        return response.json() as Promise<OpenApiDocument>;
      })
      .then((doc) => {
        if (!active) return;
        setOpenapiEndpoints(endpointsFromOpenApi(doc));
        setOpenapiError(false);
      })
      .catch(() => {
        if (active) setOpenapiError(true);
      });
    return () => {
      active = false;
    };
  }, []);

  const columns: ColumnsType<EndpointItem> = [
    {
      title: '方法',
      dataIndex: 'method',
      key: 'method',
      width: 80,
      render: (method: string) => (
        <Tag
          color={METHOD_COLORS[method] || 'default'}
          style={{ fontWeight: 'bold', fontFamily: 'monospace' }}
        >
          {method}
        </Tag>
      ),
    },
    {
      title: '路径',
      dataIndex: 'path',
      key: 'path',
      render: (path: string) => (
        <Text code style={{ fontSize: 13 }}>
          {path}
        </Text>
      ),
    },
    { title: '说明', dataIndex: 'desc', key: 'desc' },
    {
      title: '参数 / Body',
      key: 'params',
      width: 320,
      render: (_: unknown, item: EndpointItem) => {
        const value = item.query || item.body || '-';
        if (value === '-') return <Text type="secondary">-</Text>;
        const isMultipart = value.startsWith('multipart');
        return (
          <Text
            type={isMultipart ? 'warning' : 'secondary'}
            style={{ fontSize: 12, fontFamily: 'monospace', wordBreak: 'break-all' }}
          >
            {value}
          </Text>
        );
      },
    },
  ];

  const swaggerUrl = `${BACKEND_ORIGIN}/docs`;

  return (
    <div>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/apidocs.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Api Reference · 碑铭契约</div>
          <h2 className="page-art-title">API 接口文档</h2>
          <p className="page-art-sub">
            每一条接口都如碑铭般庄重镌刻——契约稳定、语义清晰，代代智能体由此对齐。
          </p>
        </div>
      </div>

      <Alert
        type={openapiError ? 'warning' : 'info'}
        showIcon
        message="IACP API v1.0.0"
        description={`共 ${endpoints.length} 个接口 · ${openapiError ? 'OpenAPI 加载失败，当前显示静态路由清单' : '列表由后端 OpenAPI 实时生成'}`}
        style={{ marginBottom: 16 }}
      />

      <Row gutter={[12, 12]} style={{ marginBottom: 16 }} align="middle">
        <Col>
          <Radio.Group
            value={viewMode}
            onChange={(event) => setViewMode(event.target.value)}
            size="small"
            optionType="button"
          >
            <Radio.Button value="table">接口列表</Radio.Button>
            <Radio.Button value="swagger">Swagger UI</Radio.Button>
          </Radio.Group>
        </Col>
        <Col flex="auto" />
        <Col>
          <Space>
            <a href={swaggerUrl} target="_blank" rel="noopener noreferrer">
              <Button icon={<LinkOutlined />} size="small">
                新窗口打开 Swagger
              </Button>
            </a>
            <a href={`${BACKEND_ORIGIN}/openapi.json`} target="_blank" rel="noopener noreferrer">
              <Button icon={<LinkOutlined />} size="small">
                OpenAPI JSON
              </Button>
            </a>
          </Space>
        </Col>
      </Row>

      {viewMode === 'table' ? (
        <Card data-i18n-ignore>
          <Table
            dataSource={endpoints}
            columns={columns}
            rowKey={(item) => `${item.method}-${item.path}`}
            pagination={{ pageSize: 50, showSizeChanger: false }}
            size="small"
          />
        </Card>
      ) : (
        <Card
          title={
            <Space>
              <ApiOutlined />
              Swagger UI
            </Space>
          }
          extra={
            <Button
              size="small"
              icon={iframeFull ? <CompressOutlined /> : <ExpandOutlined />}
              onClick={() => setIframeFull(!iframeFull)}
            />
          }
          styles={{ body: { padding: 0 } }}
        >
          <iframe
            src={swaggerUrl}
            style={{
              width: '100%',
              height: iframeFull ? 'calc(100vh - 220px)' : 600,
              border: 'none',
            }}
            title="Swagger UI"
          />
        </Card>
      )}

      <Divider />

      <Card title="数据模型一览" size="small" data-i18n-ignore>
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
          ].map((model) => (
            <Col xs={12} sm={8} md={6} key={model.name}>
              <Card size="small" styles={{ body: { padding: '10px 14px' } }}>
                <Text strong>{model.name}</Text>
                <br />
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {model.desc}
                </Text>
                <br />
                <Text code style={{ fontSize: 11 }}>
                  {model.table}
                </Text>
              </Card>
            </Col>
          ))}
        </Row>
      </Card>
    </div>
  );
}
