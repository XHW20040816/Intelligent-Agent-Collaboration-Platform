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
  Table,
  Alert,
  App as AntApp,
  Drawer,
  Input,
  InputNumber,
  Popconfirm,
} from 'antd';
import {
  CheckCircleOutlined,
  CloseCircleOutlined,
  ReloadOutlined,
  DatabaseOutlined,
  ApiOutlined,
  ThunderboltOutlined,
  ClockCircleOutlined,
  SafetyCertificateOutlined,
  DeleteOutlined,
} from '@ant-design/icons';
import { auditApi, healthApi, opsApi, tokenStore } from '../api';
import type { OpsMetrics } from '../api';
import type { AuditChainVerifyResult, AuditLogItem } from '../types';
import dayjs from 'dayjs';

const { Text } = Typography;

/** 兼容 FastAPI 的 422 数组 detail 与普通字符串 detail */
function errorDetail(err: unknown, fallback: string): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === 'string' && detail) return detail;
  if (Array.isArray(detail) && detail.length) {
    const first = detail[0] as { msg?: string; loc?: unknown[] };
    if (typeof first?.msg === 'string') {
      const field = Array.isArray(first.loc) ? first.loc[first.loc.length - 1] : '';
      return field ? `${String(field)}: ${first.msg}` : first.msg;
    }
  }
  return (err as { message?: string })?.message || fallback;
}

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
  const { message } = AntApp.useApp();
  const [health, setHealth] = useState<HealthData | null>(null);
  const [loading, setLoading] = useState(false);
  const [apiLatency, setApiLatency] = useState<number | null>(null);
  const [checks, setChecks] = useState<CheckRecord[]>([]);
  const user = tokenStore.getUser();
  const isAdmin = user?.role === 'admin';
  const permissions: string[] = user?.permissions || [];
  // 与后端一致：清理审计日志看 audit:purge，而不是硬编码角色
  const canAuditPurge = isAdmin || permissions.includes('*') || permissions.includes('audit:purge');
  const canAuditRead = isAdmin || permissions.includes('*') || permissions.includes('audit:read');

  // 运行指标（管理员）：分档成功率、Outbox 延迟、幂等规模与隔离检查
  const [metrics, setMetrics] = useState<OpsMetrics | null>(null);
  const [metricsLoading, setMetricsLoading] = useState(false);
  const [metricsError, setMetricsError] = useState('');

  // 审计日志清理（audit:purge）：不可逆，管理员 + 强确认
  const [purgeDays, setPurgeDays] = useState(180);
  const [purging, setPurging] = useState(false);

  // 审计哈希链：手动触发，避免每次进页面都全链重放
  const [chain, setChain] = useState<AuditChainVerifyResult | null>(null);
  const [auditLogs, setAuditLogs] = useState<AuditLogItem[]>([]);
  const [chainLoading, setChainLoading] = useState(false);
  const [chainError, setChainError] = useState('');

  // 审计日志筛选与服务端分页（需要 audit:read）
  const [auditAction, setAuditAction] = useState('');
  const [auditTargetType, setAuditTargetType] = useState('');
  const [auditActorId, setAuditActorId] = useState('');
  const [auditFilters, setAuditFilters] = useState<{
    action?: string;
    target_type?: string;
    actor_id?: string;
  }>({});
  const [auditPage, setAuditPage] = useState(1);
  const [auditPageSize, setAuditPageSize] = useState(10);
  const [auditTotal, setAuditTotal] = useState(0);
  const [auditLoading, setAuditLoading] = useState(false);
  const [auditError, setAuditError] = useState('');
  // 单条日志详情抽屉：后端已返回 status_code/ip/detail/actor_role
  const [detailLog, setDetailLog] = useState<AuditLogItem | null>(null);
  // 全链重放范围：日志量大时可按需扩大（后端上限 10000）
  const [verifyLimit, setVerifyLimit] = useState(1000);

  const loadAudit = useCallback(
    async (
      page: number,
      size: number,
      filters: { action?: string; target_type?: string; actor_id?: string },
    ) => {
      setAuditLoading(true);
      setAuditError('');
      try {
        // 空筛选项不传给后端，保持 URL 干净
        const params: {
          page: number;
          page_size: number;
          action?: string;
          target_type?: string;
          actor_id?: string;
        } = { page, page_size: size };
        if (filters.action) params.action = filters.action;
        if (filters.target_type) params.target_type = filters.target_type;
        if (filters.actor_id) params.actor_id = filters.actor_id;
        const data = await auditApi.list(params);
        setAuditLogs(data.items || []);
        setAuditTotal(data.total ?? data.items?.length ?? 0);
        setAuditPage(data.page ?? page);
        setAuditPageSize(data.page_size ?? size);
      } catch (err: unknown) {
        const status = (err as { response?: { status?: number } })?.response?.status;
        setAuditLogs([]);
        setAuditTotal(0);
        setAuditError(
          status === 403
            ? '当前账号没有 audit:read 权限，无法查看审计日志'
            : errorDetail(err, '读取审计日志失败'),
        );
      } finally {
        setAuditLoading(false);
      }
    },
    [],
  );

  const verifyChain = useCallback(async () => {
    setChainLoading(true);
    setChainError('');
    try {
      const result = await auditApi.verifyChain(verifyLimit);
      setChain(result);
      // 校验通过后按当前筛选/页码刷新一次列表
      await loadAudit(auditPage, auditPageSize, auditFilters);
    } catch (err: unknown) {
      const detail = errorDetail(err, '校验失败');
      // 403 = 没有 audit:read，属正常权限边界，不是系统故障
      const status = (err as { response?: { status?: number } })?.response?.status;
      setChainError(status === 403 ? '当前账号没有 audit:read 权限，无法校验审计链' : detail);
      setChain(null);
    } finally {
      setChainLoading(false);
    }
  }, [loadAudit, auditPage, auditPageSize, auditFilters, verifyLimit]);

  const applyAuditFilters = () => {
    const next = {
      action: auditAction.trim() || undefined,
      target_type: auditTargetType.trim() || undefined,
      actor_id: auditActorId.trim() || undefined,
    };
    setAuditFilters(next);
    void loadAudit(1, auditPageSize, next);
  };

  const resetAuditFilters = () => {
    setAuditAction('');
    setAuditTargetType('');
    setAuditActorId('');
    setAuditFilters({});
    void loadAudit(1, auditPageSize, {});
  };

  const loadMetrics = useCallback(async () => {
    setMetricsLoading(true);
    setMetricsError('');
    try {
      setMetrics(await opsApi.metrics());
    } catch (err: unknown) {
      const status = (err as { response?: { status?: number } })?.response?.status;
      const detail = errorDetail(err, '运行指标读取失败');
      setMetricsError(status === 403 ? '当前账号没有管理员权限，无法查看运行指标' : detail);
      setMetrics(null);
    } finally {
      setMetricsLoading(false);
    }
  }, []);

  const purgeAudit = async () => {
    setPurging(true);
    try {
      const result = await auditApi.purge(purgeDays);
      message.success(`已清理 ${result.deleted ?? 0} 条 ${purgeDays} 天前的审计日志`);
      // 清理会截断链头，旧校验结论已失效，重新拉一次列表
      await verifyChain();
    } catch (err: unknown) {
      message.error(errorDetail(err, '清理审计日志失败'));
    } finally {
      setPurging(false);
    }
  };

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

  useEffect(() => {
    if (isAdmin) void loadMetrics();
  }, [isAdmin, loadMetrics]);

  // 有 audit:read 权限时首屏直接拉第一页，避免空表被误读成“没有日志”
  useEffect(() => {
    if (canAuditRead) void loadAudit(1, auditPageSize, {});
    // auditPageSize 只作为初始页大小，后续翻页由表格触发
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [canAuditRead, loadAudit]);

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

      {/* 运行指标（管理员）：分档成功率、Outbox 发布延迟、幂等规模与跨档隔离 */}
      {isAdmin && (
        <Card
          size="small"
          title={
            <Space>
              <ThunderboltOutlined />
              运行指标（/ops/metrics）
            </Space>
          }
          extra={
            <Button
              size="small"
              icon={<ReloadOutlined />}
              loading={metricsLoading}
              onClick={loadMetrics}
            >
              刷新指标
            </Button>
          }
          style={{ marginBottom: 24 }}
        >
          {metricsError ? (
            <Alert type="warning" showIcon message={metricsError} />
          ) : metrics ? (
            <>
              <Table
                size="small"
                rowKey="profile"
                pagination={false}
                style={{ marginBottom: 16 }}
                locale={{ emptyText: '暂无任务数据' }}
                dataSource={Object.entries(metrics.tasks_by_profile).map(([profile, bucket]) => ({
                  profile,
                  ...bucket,
                }))}
                columns={[
                  { title: '运行档', dataIndex: 'profile', key: 'profile' },
                  { title: '任务数', dataIndex: 'total', key: 'total', width: 100 },
                  {
                    title: '已完成',
                    key: 'completed',
                    width: 100,
                    render: (_: unknown, row) => row.by_status?.completed ?? 0,
                  },
                  {
                    title: '失败',
                    key: 'failed',
                    width: 100,
                    render: (_: unknown, row) => row.by_status?.failed ?? 0,
                  },
                  {
                    title: '成功率',
                    key: 'rate',
                    width: 110,
                    render: (_: unknown, row) => (
                      <Tag color={row.success_rate >= 0.9 ? 'success' : 'warning'}>
                        {(row.success_rate * 100).toFixed(1)}%
                      </Tag>
                    ),
                  },
                ]}
              />
              <Descriptions column={{ xs: 1, sm: 2, lg: 4 }} bordered size="small">
                <Descriptions.Item label="Outbox 状态">
                  {Object.keys(metrics.outbox.by_status).length
                    ? Object.entries(metrics.outbox.by_status)
                        .map(([status, count]) => `${status}: ${count}`)
                        .join(' / ')
                    : '-'}
                </Descriptions.Item>
                <Descriptions.Item label="发布延迟（均值 / 峰值）">
                  {metrics.outbox.publish_latency.samples
                    ? `${metrics.outbox.publish_latency.avg_seconds ?? '-'}s / ${
                        metrics.outbox.publish_latency.max_seconds ?? '-'
                      }s（${metrics.outbox.publish_latency.samples} 样本）`
                    : '暂无样本'}
                </Descriptions.Item>
                <Descriptions.Item label="幂等记录">
                  {metrics.idempotency_records}
                </Descriptions.Item>
                <Descriptions.Item label="跨档隔离违规">
                  <Tag color={metrics.cross_profile_violations > 0 ? 'error' : 'success'}>
                    {metrics.cross_profile_violations}
                  </Tag>
                </Descriptions.Item>
                <Descriptions.Item label="图投影最近同步">
                  {metrics.neo4j_sync ? `${metrics.neo4j_sync.lag_seconds}s 前` : '未同步'}
                </Descriptions.Item>
                <Descriptions.Item label="被吞异常">
                  {Object.values(metrics.swallowed_exceptions || {}).reduce(
                    (sum, count) => sum + count,
                    0,
                  )}{' '}
                  次
                </Descriptions.Item>
                <Descriptions.Item label="生成时间">
                  {metrics.generated_at
                    ? dayjs(metrics.generated_at).format('MM-DD HH:mm:ss')
                    : '-'}
                </Descriptions.Item>
              </Descriptions>
            </>
          ) : (
            <Text type="secondary">正在读取运行指标...</Text>
          )}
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

      {/* 审计哈希链：一键重放，检测历史审计记录是否被篡改 */}
      <Row gutter={[16, 16]} style={{ marginTop: 24 }}>
        <Col span={24}>
          <Card
            size="small"
            title={
              <Space>
                <SafetyCertificateOutlined />
                审计哈希链
              </Space>
            }
            extra={
              <Space wrap>
                {canAuditPurge && (
                  <>
                    <Space size={4}>
                      <span>保留</span>
                      <InputNumber
                        size="small"
                        min={1}
                        max={3650}
                        value={purgeDays}
                        onChange={(value) => setPurgeDays(Number(value) || 180)}
                        aria-label="审计日志保留天数"
                        style={{ width: 80 }}
                      />
                      <span>天</span>
                    </Space>
                    <Popconfirm
                      title={`清理 ${purgeDays} 天前的审计日志？`}
                      description="该操作不可逆，会截断审计哈希链并刷新校验锚点。"
                      okText="确认清理"
                      cancelText="取消"
                      okButtonProps={{ danger: true }}
                      onConfirm={purgeAudit}
                    >
                      <Button size="small" danger icon={<DeleteOutlined />} loading={purging}>
                        清理过期日志
                      </Button>
                    </Popconfirm>
                  </>
                )}
                <Space size={4}>
                  <span>校验范围</span>
                  <InputNumber
                    size="small"
                    min={1}
                    max={10000}
                    value={verifyLimit}
                    onChange={(value) => setVerifyLimit(Number(value) || 1000)}
                    aria-label="审计链校验范围"
                    style={{ width: 90 }}
                  />
                  <span>条</span>
                </Space>
                <Button
                  type="primary"
                  size="small"
                  icon={<SafetyCertificateOutlined />}
                  loading={chainLoading}
                  onClick={verifyChain}
                >
                  校验完整性
                </Button>
              </Space>
            }
          >
            <Space wrap style={{ marginBottom: 12 }}>
              <Input
                size="small"
                allowClear
                value={auditAction}
                onChange={(e) => setAuditAction(e.target.value)}
                placeholder="动作，如 agent.start"
                aria-label="按动作筛选"
                style={{ width: 170 }}
              />
              <Input
                size="small"
                allowClear
                value={auditTargetType}
                onChange={(e) => setAuditTargetType(e.target.value)}
                placeholder="对象类型，如 agent"
                aria-label="按对象类型筛选"
                style={{ width: 150 }}
              />
              <Input
                size="small"
                allowClear
                value={auditActorId}
                onChange={(e) => setAuditActorId(e.target.value)}
                placeholder="操作者 ID"
                aria-label="按操作者筛选"
                style={{ width: 140 }}
              />
              <Button size="small" onClick={applyAuditFilters}>
                查询
              </Button>
              <Button size="small" onClick={resetAuditFilters}>
                重置
              </Button>
            </Space>
            {chainError && (
              <Alert type="warning" showIcon message={chainError} style={{ marginBottom: 12 }} />
            )}
            {auditError && (
              <Alert type="warning" showIcon message={auditError} style={{ marginBottom: 12 }} />
            )}
            {chain && (
              <Descriptions
                column={{ xs: 1, sm: 2, lg: 4 }}
                bordered
                size="small"
                style={{ marginBottom: 16 }}
              >
                <Descriptions.Item label="校验结论">
                  <Tag color={chain.valid ? 'success' : 'error'}>
                    {chain.valid ? '未发现篡改' : '发现断裂'}
                  </Tag>
                </Descriptions.Item>
                <Descriptions.Item label="校验行数">{chain.checked}</Descriptions.Item>
                <Descriptions.Item label="校验范围上限">{verifyLimit}</Descriptions.Item>
                <Descriptions.Item label="断裂位置">
                  {chain.broken_at ? <Text code>{chain.broken_at}</Text> : '-'}
                </Descriptions.Item>
                <Descriptions.Item label="原因">
                  {chain.reason || '-'}
                  {typeof chain.orphans === 'number' && chain.orphans > 0
                    ? `（另有 ${chain.orphans} 条历史盖章行不在主链）`
                    : ''}
                </Descriptions.Item>
              </Descriptions>
            )}
            <Table
              size="small"
              rowKey="id"
              loading={auditLoading}
              dataSource={auditLogs}
              pagination={{
                current: auditPage,
                pageSize: auditPageSize,
                total: auditTotal,
                size: 'small',
                showSizeChanger: true,
                pageSizeOptions: [10, 20, 50],
                showTotal: (total) => `共 ${total} 条`,
                onChange: (page, size) => {
                  void loadAudit(page, size, auditFilters);
                },
              }}
              locale={{ emptyText: '暂无审计日志' }}
              columns={[
                {
                  title: '时间',
                  dataIndex: 'created_at',
                  key: 'created_at',
                  render: (v: string) => (v ? dayjs(v).format('MM-DD HH:mm:ss') : '-'),
                },
                {
                  title: '操作者',
                  key: 'actor',
                  render: (_: unknown, r: AuditLogItem) => r.actor_name || r.actor_id || '-',
                },
                { title: '动作', dataIndex: 'action', key: 'action' },
                {
                  title: '对象',
                  key: 'target',
                  render: (_: unknown, r: AuditLogItem) =>
                    `${r.target_type || '-'}${r.target_id ? `:${r.target_id}` : ''}`,
                },
                {
                  title: '详情',
                  key: 'detail',
                  width: 80,
                  render: (_: unknown, r: AuditLogItem) => (
                    <Button type="link" size="small" onClick={() => setDetailLog(r)}>
                      详情
                    </Button>
                  ),
                },
              ]}
            />
            {!chain && (
              <Text type="secondary">
                点击「校验完整性」重放审计日志的哈希链，检测历史记录是否被篡改。
              </Text>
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

      {/* 单条审计日志详情：失败状态码、来源 IP 与请求明细 */}
      <Drawer
        title="审计日志详情"
        width={520}
        open={!!detailLog}
        onClose={() => setDetailLog(null)}
      >
        {detailLog && (
          <Space direction="vertical" size="middle" style={{ width: '100%' }}>
            <Descriptions column={1} size="small" bordered>
              <Descriptions.Item label="时间">
                {detailLog.created_at
                  ? dayjs(detailLog.created_at).format('YYYY-MM-DD HH:mm:ss')
                  : '-'}
              </Descriptions.Item>
              <Descriptions.Item label="操作者">
                {detailLog.actor_name || detailLog.actor_id || '-'}
                {detailLog.actor_role ? `（${detailLog.actor_role}）` : ''}
              </Descriptions.Item>
              <Descriptions.Item label="动作">
                <Text code>{detailLog.action}</Text>
              </Descriptions.Item>
              <Descriptions.Item label="对象">
                {`${detailLog.target_type || '-'}${detailLog.target_id ? `:${detailLog.target_id}` : ''}`}
              </Descriptions.Item>
              <Descriptions.Item label="状态码">
                {typeof detailLog.status_code === 'number' ? (
                  <Tag color={detailLog.status_code < 400 ? 'success' : 'error'}>
                    {detailLog.status_code}
                  </Tag>
                ) : (
                  '-'
                )}
              </Descriptions.Item>
              <Descriptions.Item label="来源 IP">{detailLog.ip || '-'}</Descriptions.Item>
            </Descriptions>
            <div>
              <Text strong>请求明细</Text>
              <pre
                style={{
                  marginTop: 8,
                  marginBottom: 0,
                  padding: 12,
                  maxHeight: 320,
                  overflow: 'auto',
                  background: '#faf7ef',
                  border: '1px solid #e6ddc7',
                  borderRadius: 6,
                  fontSize: 12,
                  whiteSpace: 'pre-wrap',
                  wordBreak: 'break-all',
                }}
              >
                {detailLog.detail
                  ? typeof detailLog.detail === 'string'
                    ? detailLog.detail
                    : JSON.stringify(detailLog.detail, null, 2)
                  : '该条日志没有附加明细'}
              </pre>
            </div>
          </Space>
        )}
      </Drawer>
    </div>
  );
}
