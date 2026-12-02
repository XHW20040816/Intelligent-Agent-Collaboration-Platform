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
  HeartOutlined,
  DatabaseOutlined,
  ApiOutlined,
  ThunderboltOutlined,
  ClockCircleOutlined,
} from '@ant-design/icons';
import { healthApi } from '../api';
import dayjs from 'dayjs';

const { Title, Text } = Typography;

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
  database: string;
  redis: string;
  // 后端并发闸门快照：任务明明在跑却没进展时，用来区分"排队"和"卡死"
  concurrency?: {
    tasks: GateStats;
    subtasks: GateStats;
    evidence: GateStats;
    global_subtasks?: { limit: number; acquired: number; degraded: number };
  };
}

export default function Health() {
  const [health, setHealth] = useState<HealthData | null>(null);
  const [loading, setLoading] = useState(false);
  const [apiLatency, setApiLatency] = useState<number | null>(null);
  const [checks, setChecks] = useState<
    { time: string; status: string; database: string; redis: string; latency: number }[]
  >([]);

  const checkHealth = useCallback(async () => {
    setLoading(true);
    const start = performance.now();
    try {
      const data: HealthData = await healthApi.check();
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

  const backendOk =
    health?.status === 'ok' && health.database === 'connected' && health.redis === 'connected';
  const databaseOk = health?.database === 'connected';
  const redisOk = health?.redis === 'connected';

  return (
    <div>
      <Space style={{ marginBottom: 16 }}>
        <HeartOutlined style={{ fontSize: 18, color: '#a5574a' }} />
        <Title level={4} style={{ margin: 0 }}>
          系统健康检查
        </Title>
      </Space>

      {/* 状态概览 */}
      <Row gutter={[16, 16]} style={{ marginBottom: 24 }}>
        <Col xs={24} sm={6}>
          <Card>
            <Statistic
              title="后端服务"
              value={backendOk ? '正常' : '异常'}
              valueStyle={{ color: backendOk ? '#7d8f69' : '#a5574a' }}
              prefix={backendOk ? <CheckCircleOutlined /> : <CloseCircleOutlined />}
            />
          </Card>
        </Col>
        <Col xs={24} sm={6}>
          <Card>
            <Statistic
              title="数据库连接"
              value={databaseOk ? '正常' : '异常'}
              valueStyle={{ color: databaseOk ? '#7d8f69' : '#a5574a' }}
              prefix={databaseOk ? <CheckCircleOutlined /> : <CloseCircleOutlined />}
            />
          </Card>
        </Col>
        <Col xs={24} sm={6}>
          <Card>
            <Statistic
              title="Redis 连接"
              value={redisOk ? '正常' : '异常'}
              valueStyle={{ color: redisOk ? '#7d8f69' : '#a5574a' }}
              prefix={redisOk ? <DatabaseOutlined /> : <DatabaseOutlined />}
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
                  <Tag color={databaseOk ? 'success' : 'error'}>{health.database}</Tag>
                </Descriptions.Item>
                <Descriptions.Item label="Redis 状态">
                  <Tag color={redisOk ? 'success' : 'error'}>{health.redis}</Tag>
                </Descriptions.Item>
                <Descriptions.Item label="API 响应延迟">
                  {apiLatency ? `${apiLatency} ms` : 'N/A'}
                </Descriptions.Item>
                <Descriptions.Item label="API 地址">
                  <Text code>/api/v1/health</Text>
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
                        API: {c.status} | DB: {c.database} | Redis: {c.redis}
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
                { path: 'GET /health', desc: '健康检查' },
                { path: 'GET /api/v1/agents', desc: '智能体列表' },
                { path: 'POST /api/v1/intents', desc: '提交意图' },
                { path: 'GET /api/v1/tasks', desc: '任务列表' },
                { path: 'POST /api/v1/executions/{id}/start', desc: '启动任务执行' },
                { path: 'GET /api/v1/config', desc: '系统配置' },
                { path: 'GET /api/v1/knowledge/stats', desc: '知识库统计' },
                { path: 'GET /api/v1/messages', desc: '消息日志' },
                { path: 'GET /api/v1/skills', desc: '技能配置' },
                { path: 'WS /api/v1/ws', desc: 'WebSocket 实时推送' },
              ].map((ep) => (
                <Col xs={24} sm={12} md={8} key={ep.path}>
                  <Card size="small" bodyStyle={{ padding: '10px 16px' }}>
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
