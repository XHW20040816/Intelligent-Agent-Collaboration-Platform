import { useEffect, useState, useCallback } from 'react';
import {
  Card,
  Row,
  Col,
  Typography,
  Tag,
  Descriptions,
  Statistic,
  Space,
  Spin,
  Timeline,
  Button,
} from 'antd';
import {
  CheckCircleOutlined,
  CloseCircleOutlined,
  ReloadOutlined,
  DatabaseOutlined,
  ApiOutlined,
  ThunderboltOutlined,
  ClockCircleOutlined,
} from '@ant-design/icons';
import { healthApi } from '../api';
import dayjs from 'dayjs';

const { Text } = Typography;

interface GateStats {
  limit: number;
  in_flight: number;
  waiting: number;
  peak: number;
  admitted?: number;
  rejected?: number;
}

interface HealthData {
  status: string;
  database?: string;
  redis?: string;
  // 图投影三态：disabled（生产默认）/ in-cluster（集群内只读投影）/ managed（托管实例）
  graph?: string;
  storage?: { backend?: string; ok?: boolean };
  // 后端并发闸门快照：任务明明在跑却没进展时，用来区分"排队"和"卡死"
  concurrency?: {
    tasks: GateStats;
    subtasks: GateStats;
    evidence: GateStats;
    global_subtasks?: { limit: number; acquired: number; degraded: number };
  };
}

const GRAPH_META: Record<string, { label: string; color: string; hint: string }> = {
  disabled: {
    label: '已关闭',
    color: 'default',
    hint: '生产默认；不参与就绪判定，不影响任务执行',
  },
  'in-cluster': {
    label: '集群内投影',
    color: 'processing',
    hint: '社区版单副本只读派生索引',
  },
  managed: {
    label: '托管实例',
    color: 'success',
    hint: '外部托管 Neo4j，只读派生投影',
  },
  unknown: {
    label: '未知',
    color: 'warning',
    hint: '后端未返回图投影状态',
  },
};

interface CheckRecord {
  time: string;
  status: string;
  database?: string;
  redis?: string;
  graph?: string;
  latency: number;
}

export default function Health() {
  const [health, setHealth] = useState<HealthData | null>(null);
  const [loading, setLoading] = useState(false);
  const [apiLatency, setApiLatency] = useState<number | null>(null);
  const [checks, setChecks] = useState<CheckRecord[]>([]);

  const checkHealth = useCallback(async () => {
    setLoading(true);
    const start = performance.now();
    try {
      // 登录后取明细；老版本后端没有该接口时退回公开探活，至少保证整体状态可见
      let data: HealthData;
      try {
        data = await healthApi.details();
      } catch {
        data = await healthApi.check();
      }
      const end = performance.now();
      const latency = Math.round(end - start);
      setHealth(data);
      setApiLatency(latency);
      setChecks((prev) => [
        {
          time: dayjs().format('HH:mm:ss'),
          status: data.status,
          database: data.database,
          redis: data.redis,
          graph: data.graph,
          latency,
        },
        ...prev.slice(0, 19),
      ]);
    } catch {
      setHealth({ status: 'error', database: '检查失败', redis: '检查失败' });
      setApiLatency(null);
      setChecks((prev) => [
        {
          time: dayjs().format('HH:mm:ss'),
          status: 'error',
          database: '检查失败',
          redis: '检查失败',
          graph: 'unknown',
          latency: 0,
        },
        ...prev.slice(0, 19),
      ]);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    checkHealth();
  }, [checkHealth]);

  const backendOk = health?.status === 'ok';
  const databaseKnown = Boolean(health?.database);
  const redisKnown = Boolean(health?.redis);
  const databaseOk = health?.database === 'connected';
  const redisOk = health?.redis === 'connected';
  const graphMeta = GRAPH_META[health?.graph || 'unknown'] || GRAPH_META.unknown;

  return (
    <div>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/health.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Hestia · 圣火长明</div>
          <h2 className="page-art-title">系统健康检查</h2>
          <p className="page-art-sub">
            祭坛之火昼夜不熄，即为城邦安泰之兆——此处监测各服务的心跳与火焰。
          </p>
          <div style={{ marginTop: 8 }}>
            <Tag color={graphMeta.color}>图投影：{graphMeta.label}</Tag>
          </div>
        </div>
      </div>

      {/* 状态概览 */}
      <Row gutter={[16, 16]} style={{ marginBottom: 24 }}>
        <Col xs={24} sm={6}>
          <Card>
            <Statistic
              title="后端服务"
              value={health?.status === 'degraded' ? '降级' : backendOk ? '正常' : '异常'}
              valueStyle={{
                color: backendOk
                  ? '#7d8f69'
                  : health?.status === 'degraded'
                    ? '#b08a45'
                    : '#a5574a',
              }}
              prefix={backendOk ? <CheckCircleOutlined /> : <CloseCircleOutlined />}
            />
          </Card>
        </Col>
        <Col xs={24} sm={6}>
          <Card>
            <Statistic
              title="数据库连接"
              value={databaseKnown ? (databaseOk ? '正常' : '异常') : '未提供'}
              valueStyle={{
                color: !databaseKnown ? '#8f8677' : databaseOk ? '#7d8f69' : '#a5574a',
              }}
              prefix={databaseOk ? <CheckCircleOutlined /> : <CloseCircleOutlined />}
            />
          </Card>
        </Col>
        <Col xs={24} sm={6}>
          <Card>
            <Statistic
              title="Redis 连接"
              value={redisKnown ? (redisOk ? '正常' : '异常') : '未提供'}
              valueStyle={{
                color: !redisKnown ? '#8f8677' : redisOk ? '#7d8f69' : '#a5574a',
              }}
              prefix={<DatabaseOutlined />}
            />
          </Card>
        </Col>
        <Col xs={24} sm={6}>
          <Card>
            <Statistic
              title="API 响应时间"
              value={apiLatency ?? '-'}
              suffix="ms"
              valueStyle={{
                color:
                  apiLatency && apiLatency < 100
                    ? '#7d8f69'
                    : apiLatency && apiLatency < 500
                      ? '#b08a45'
                      : '#a5574a',
              }}
              prefix={<ClockCircleOutlined />}
            />
          </Card>
        </Col>
      </Row>

      {/* 执行并发 */}
      {health?.concurrency && (
        <Card
          size="small"
          title={
            <Space>
              <ThunderboltOutlined />
              执行并发闸门
            </Space>
          }
          extra={
            health.concurrency.tasks.waiting + health.concurrency.subtasks.waiting > 0 ? (
              <Tag color="warning">
                有 {health.concurrency.tasks.waiting + health.concurrency.subtasks.waiting}{' '}
                个任务在排队
              </Tag>
            ) : (
              <Tag color="success">无排队</Tag>
            )
          }
          style={{ marginBottom: 24 }}
        >
          <Row gutter={[16, 16]}>
            <Col xs={12} sm={6}>
              <Statistic
                title="执行中任务"
                value={health.concurrency.tasks.in_flight}
                suffix={`/ ${health.concurrency.tasks.limit}`}
                valueStyle={{ color: '#a5574a' }}
              />
            </Col>
            <Col xs={12} sm={6}>
              <Statistic
                title="执行中子任务"
                value={health.concurrency.subtasks.in_flight}
                suffix={`/ ${health.concurrency.subtasks.limit}`}
                valueStyle={{ color: '#b08a45' }}
              />
            </Col>
            <Col xs={12} sm={6}>
              <Statistic
                title="并发峰值"
                value={Math.max(health.concurrency.tasks.peak, health.concurrency.subtasks.peak)}
              />
            </Col>
            <Col xs={12} sm={6}>
              <Statistic
                title="累计放行 / 排队超时"
                value={`${health.concurrency.tasks.admitted ?? 0} / ${health.concurrency.tasks.rejected ?? 0}`}
                valueStyle={{ fontSize: 20 }}
              />
            </Col>
          </Row>
        </Card>
      )}

      {/* 详细状态 */}
      <Row gutter={[16, 16]}>
        <Col xs={24} lg={12}>
          <Card
            title={
              <Space>
                <ApiOutlined />
                服务状态详情
              </Space>
            }
            extra={
              <Button icon={<ReloadOutlined />} loading={loading} onClick={checkHealth}>
                刷新
              </Button>
            }
          >
            {loading && !health ? (
              <Spin />
            ) : health ? (
              <Descriptions column={1} bordered size="small">
                <Descriptions.Item label="API 状态">
                  <Tag color={backendOk ? 'success' : 'error'}>{health.status}</Tag>
                </Descriptions.Item>
                <Descriptions.Item label="数据库状态">
                  <Tag color={!databaseKnown ? 'default' : databaseOk ? 'success' : 'error'}>
                    {health.database || '未提供'}
                  </Tag>
                </Descriptions.Item>
                <Descriptions.Item label="Redis 状态">
                  <Tag color={!redisKnown ? 'default' : redisOk ? 'success' : 'error'}>
                    {health.redis || '未提供'}
                  </Tag>
                </Descriptions.Item>
                <Descriptions.Item label="图投影状态">
                  <Space size={8}>
                    <Tag color={graphMeta.color}>{graphMeta.label}</Tag>
                    <Text type="secondary">{graphMeta.hint}</Text>
                  </Space>
                </Descriptions.Item>
                <Descriptions.Item label="归档存储">
                  {health.storage ? (
                    <Space size={8}>
                      <Tag color={health.storage.ok ? 'success' : 'error'}>
                        {health.storage.ok ? '可写' : '异常'}
                      </Tag>
                      <Text code>{health.storage.backend || 'unknown'}</Text>
                    </Space>
                  ) : (
                    <Text type="secondary">未提供</Text>
                  )}
                </Descriptions.Item>
                <Descriptions.Item label="API 响应延迟">
                  {apiLatency ? `${apiLatency} ms` : 'N/A'}
                </Descriptions.Item>
                <Descriptions.Item label="API 地址">
                  <Text code>/api/v1/system/health</Text>
                </Descriptions.Item>
                <Descriptions.Item label="Swagger 文档">
                  <a href="/docs" target="_blank" rel="noopener noreferrer">
                    /docs
                  </a>
                </Descriptions.Item>
                <Descriptions.Item label="OpenAPI Spec">
                  <a href="/openapi.json" target="_blank" rel="noopener noreferrer">
                    /openapi.json
                  </a>
                </Descriptions.Item>
              </Descriptions>
            ) : null}
          </Card>
        </Col>

        <Col xs={24} lg={12}>
          <Card
            title={
              <Space>
                <CheckCircleOutlined />
                检查历史
              </Space>
            }
          >
            {checks.length > 0 ? (
              <Timeline
                items={checks.map((c) => ({
                  color: c.status === 'ok' ? 'green' : 'red',
                  children: (
                    <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                      <span>
                        <Tag color={c.status === 'ok' ? 'success' : 'error'}>{c.time}</Tag>
                        API: {c.status} | DB: {c.database || '-'} | Redis: {c.redis || '-'} | 图:{' '}
                        {(GRAPH_META[c.graph || 'unknown'] || GRAPH_META.unknown).label}
                      </span>
                      <Text type="secondary">{c.latency > 0 ? `${c.latency}ms` : '-'}</Text>
                    </div>
                  ),
                }))}
              />
            ) : (
              <Text type="secondary">暂无检查记录</Text>
            )}
          </Card>
        </Col>
      </Row>

      {/* 服务跑马灯 */}
      <Row gutter={[16, 16]} style={{ marginTop: 24 }}>
        <Col span={24}>
          <Card
            title={
              <Space>
                <ThunderboltOutlined />
                后端服务端点一览
              </Space>
            }
            size="small"
          >
            <Row gutter={[12, 12]}>
              {[
                { path: 'GET /health', desc: '公开探活（整体状态 + 图投影三态）' },
                { path: 'GET /health/ready', desc: '就绪探针（依赖不可用时 503）' },
                { path: 'GET /api/v1/system/health', desc: '登录后健康明细（DB/Redis/存储/并发）' },
                { path: 'GET /api/v1/agents', desc: '智能体列表' },
                { path: 'POST /api/v1/intents', desc: '提交意图' },
                { path: 'GET /api/v1/tasks', desc: '任务列表' },
                { path: 'POST /api/v1/executions/{id}/start', desc: '启动任务执行' },
                { path: 'GET /api/v1/knowledge/stats', desc: '知识库统计' },
                { path: 'GET /api/v1/messages', desc: '消息日志' },
                { path: 'GET /api/v1/skills', desc: '技能配置' },
                { path: 'WS /api/v1/ws', desc: 'WebSocket 实时推送' },
              ].map((ep) => (
                <Col xs={24} sm={12} md={8} key={ep.path}>
                  <Card size="small" styles={{ body: { padding: '10px 16px' } }}>
                    <Text code style={{ fontSize: 13 }}>
                      {ep.path}
                    </Text>
                    <br />
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {ep.desc}
                    </Text>
                  </Card>
                </Col>
              ))}
            </Row>
          </Card>
        </Col>
      </Row>
    </div>
  );
}
