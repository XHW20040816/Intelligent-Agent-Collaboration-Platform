import { useCallback, useEffect, useState } from 'react';
import {
  Alert,
  App as AntApp,
  Button,
  Card,
  Descriptions,
  Drawer,
  Input,
  InputNumber,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
} from 'antd';
import {
  CloudServerOutlined,
  DeleteOutlined,
  ReloadOutlined,
  UndoOutlined,
  WarningOutlined,
} from '@ant-design/icons';
import {
  conflictApi,
  storageAdminApi,
  tokenStore,
  type RaceConflictItem,
  type StorageTrashItem,
} from '../api';
import dayjs from 'dayjs';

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

/** 本地后端用 epoch 秒，OSS 后端可能下发 ISO 字符串或 null */
function formatStamp(value?: number | string | null): string {
  if (value === null || value === undefined || value === '') return '-';
  if (typeof value === 'number') return dayjs.unix(value).format('YYYY-MM-DD HH:mm');
  const parsed = dayjs(value);
  return parsed.isValid() ? parsed.format('YYYY-MM-DD HH:mm') : String(value);
}

function formatSize(size?: number): string {
  if (typeof size !== 'number' || size <= 0) return '-';
  if (size >= 1024 * 1024) return `${(size / (1024 * 1024)).toFixed(1)} MB`;
  if (size >= 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${size} B`;
}

/** 存储后端健康信息：本地实现返回 writable，OSS 实现返回 ok */
function storageWritable(data: { writable?: boolean; ok?: boolean } | null): boolean {
  return Boolean(data?.writable ?? data?.ok);
}

export default function Ops() {
  const { message } = AntApp.useApp();
  const isAdmin = tokenStore.getUser()?.role === 'admin';
  const permissions: string[] = tokenStore.getUser()?.permissions || [];
  // 冲突裁决接口要求 agent:manage：仅有 config:manage 的角色不展示该卡片，避免必然 403
  const canAgentManage =
    isAdmin || permissions.includes('*') || permissions.includes('agent:manage');

  const [health, setHealth] = useState<{
    backend?: string;
    bucket?: string;
    writable?: boolean;
    ok?: boolean;
    detail?: string;
  } | null>(null);
  const [healthLoading, setHealthLoading] = useState(false);

  const [trash, setTrash] = useState<StorageTrashItem[]>([]);
  const [trashLoading, setTrashLoading] = useState(false);
  const [trashKey, setTrashKey] = useState('');
  const [trashBusy, setTrashBusy] = useState('');
  const [purging, setPurging] = useState(false);
  const [lifecycleDays, setLifecycleDays] = useState(7);
  const [lifecycleBusy, setLifecycleBusy] = useState(false);

  const [conflicts, setConflicts] = useState<RaceConflictItem[]>([]);
  const [conflictStatus, setConflictStatus] = useState('pending');
  // 服务端分页：后端返回 total，避免只看得到第一页 20 条
  const [conflictPage, setConflictPage] = useState(1);
  const [conflictPageSize, setConflictPageSize] = useState(10);
  const [conflictTotal, setConflictTotal] = useState(0);
  const [conflictLoading, setConflictLoading] = useState(false);
  const [conflictError, setConflictError] = useState('');
  const [resolutions, setResolutions] = useState<Record<string, 'winner' | 'loser' | 'manual'>>({});
  const [resolveBusy, setResolveBusy] = useState('');
  // 冲突详情抽屉：detail 是后端透传的结构化排查信息
  const [detailConflict, setDetailConflict] = useState<RaceConflictItem | null>(null);

  const loadHealth = useCallback(async () => {
    setHealthLoading(true);
    try {
      setHealth(await storageAdminApi.health());
    } catch (err) {
      message.error(errorDetail(err, '存储健康检查失败'));
      setHealth(null);
    } finally {
      setHealthLoading(false);
    }
  }, [message]);

  const loadTrash = useCallback(async () => {
    setTrashLoading(true);
    try {
      const data = await storageAdminApi.trash();
      setTrash(data.items || []);
    } catch (err) {
      message.error(errorDetail(err, '读取回收站失败'));
    } finally {
      setTrashLoading(false);
    }
  }, [message]);

  const loadConflicts = useCallback(async (status: string, page: number, pageSize: number) => {
    setConflictLoading(true);
    setConflictError('');
    try {
      const data = await conflictApi.list(status, page, pageSize);
      const items = data.items || [];
      setConflicts(items);
      setConflictTotal(data.total ?? items.length);
      setConflictPage(page);
      setConflictPageSize(pageSize);
    } catch (err) {
      // 冲突裁决需要 agent:manage：仅有 config:manage 的角色会 403
      setConflicts([]);
      setConflictTotal(0);
      setConflictError(errorDetail(err, '读取竞速冲突失败'));
    } finally {
      setConflictLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadHealth();
    void loadTrash();
    if (canAgentManage) void loadConflicts('pending', 1, 10);
    // 首次进入各读一次；后续由各卡片刷新按钮触发
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleTrashObject = async () => {
    const key = trashKey.trim();
    if (!key) {
      message.error('请输入要移入回收站的对象 key');
      return;
    }
    setTrashBusy('__new__');
    try {
      await storageAdminApi.trashObject(key);
      message.success(`已移入回收站：${key}`);
      setTrashKey('');
      await loadTrash();
    } catch (err) {
      message.error(errorDetail(err, '移入回收站失败'));
    } finally {
      setTrashBusy('');
    }
  };

  const handleRestore = async (item: StorageTrashItem) => {
    setTrashBusy(item.key);
    try {
      await storageAdminApi.restore(item.key);
      message.success(`已恢复：${item.key}`);
      await loadTrash();
    } catch (err) {
      message.error(errorDetail(err, '恢复失败'));
    } finally {
      setTrashBusy('');
    }
  };

  const handlePurge = async () => {
    setPurging(true);
    try {
      const result = await storageAdminApi.purge();
      message.success(`已物理删除 ${result.purged?.length ?? 0} 个过期对象`);
      await loadTrash();
    } catch (err) {
      message.error(errorDetail(err, '清理回收站失败'));
    } finally {
      setPurging(false);
    }
  };

  const handleLifecycle = async () => {
    setLifecycleBusy(true);
    try {
      const result = await storageAdminApi.lifecycle(lifecycleDays);
      if (result.ok === false) {
        message.warning(result.detail || '生命周期规则配置失败');
      } else {
        message.success(`生命周期规则已配置：${result.rule || `trash/${lifecycleDays}d`}`);
      }
    } catch (err) {
      message.error(errorDetail(err, '配置生命周期失败'));
    } finally {
      setLifecycleBusy(false);
    }
  };

  const handleResolve = async (item: RaceConflictItem) => {
    const resolution = resolutions[item.id] || 'winner';
    setResolveBusy(item.id);
    try {
      await conflictApi.resolve(item.id, resolution);
      message.success(`冲突已裁决：${resolution}`);
      await loadConflicts(conflictStatus, conflictPage, conflictPageSize);
    } catch (err) {
      message.error(errorDetail(err, '裁决失败'));
    } finally {
      setResolveBusy('');
    }
  };

  return (
    <div>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/health.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Ops · 城邦工坊</div>
          <h2 className="page-art-title">运维中心</h2>
          <p className="page-art-sub">
            归档对象的回收与生命周期、竞速合并留下的冲突——皆在此清点与裁决。
          </p>
        </div>
      </div>

      <Card
        size="small"
        title={
          <Space>
            <CloudServerOutlined />
            存储后端
          </Space>
        }
        extra={
          <Button
            size="small"
            icon={<ReloadOutlined />}
            loading={healthLoading}
            onClick={loadHealth}
          >
            刷新
          </Button>
        }
        style={{ marginBottom: 16 }}
      >
        {health ? (
          <Descriptions column={{ xs: 1, sm: 2, lg: 3 }} size="small" bordered>
            <Descriptions.Item label="后端类型">
              <Tag>{health.backend || 'unknown'}</Tag>
            </Descriptions.Item>
            <Descriptions.Item label="Bucket">{health.bucket || '-'}</Descriptions.Item>
            <Descriptions.Item label="可写状态">
              <Tag color={storageWritable(health) ? 'success' : 'error'}>
                {storageWritable(health) ? '可写' : '不可写'}
              </Tag>
            </Descriptions.Item>
            <Descriptions.Item label="详情">{health.detail || '-'}</Descriptions.Item>
          </Descriptions>
        ) : (
          <Typography.Text type="secondary">正在检查存储后端...</Typography.Text>
        )}
      </Card>

      <Card
        size="small"
        title="回收站"
        extra={
          <Space wrap>
            <Input
              size="small"
              value={trashKey}
              onChange={(e) => setTrashKey(e.target.value)}
              placeholder="对象 key，如 archive/task-1.zip"
              aria-label="要移入回收站的对象 key"
              style={{ width: 260 }}
            />
            <Button size="small" loading={trashBusy === '__new__'} onClick={handleTrashObject}>
              移入回收站
            </Button>
            <Space size={4}>
              <span>生命周期</span>
              <Tooltip
                title={
                  health?.backend === 'oss'
                    ? ''
                    : '仅 OSS 后端支持生命周期规则，本地存储由回收站保留期控制'
                }
              >
                <InputNumber
                  size="small"
                  min={1}
                  max={365}
                  value={lifecycleDays}
                  disabled={health?.backend !== 'oss'}
                  onChange={(value) => setLifecycleDays(Number(value) || 7)}
                  aria-label="回收站生命周期天数"
                  style={{ width: 80 }}
                />
              </Tooltip>
              <span>天</span>
            </Space>
            <Button
              size="small"
              loading={lifecycleBusy}
              disabled={health?.backend !== 'oss'}
              onClick={handleLifecycle}
            >
              配置生命周期
            </Button>
            <Button
              size="small"
              icon={<ReloadOutlined />}
              loading={trashLoading}
              onClick={loadTrash}
            >
              刷新
            </Button>
            <Popconfirm
              title="物理删除全部过期对象？"
              description="该操作不可逆，只删除已超过保留期的回收站对象。"
              okText="确认清理"
              cancelText="取消"
              okButtonProps={{ danger: true }}
              onConfirm={handlePurge}
            >
              <Button size="small" danger icon={<DeleteOutlined />} loading={purging}>
                清理过期对象
              </Button>
            </Popconfirm>
          </Space>
        }
        style={{ marginBottom: 16 }}
      >
        <Table
          size="small"
          rowKey="key"
          loading={trashLoading}
          dataSource={trash}
          pagination={{ pageSize: 10, size: 'small', showSizeChanger: false }}
          locale={{ emptyText: '回收站为空' }}
          columns={[
            { title: '对象 key', dataIndex: 'key', key: 'key' },
            {
              title: '大小',
              dataIndex: 'size',
              key: 'size',
              width: 100,
              render: (value?: number) => formatSize(value),
            },
            {
              title: '删除时间',
              dataIndex: 'deleted_at',
              key: 'deleted_at',
              width: 160,
              render: (value?: number | string | null) => formatStamp(value),
            },
            {
              title: '过期时间',
              dataIndex: 'purge_at',
              key: 'purge_at',
              width: 160,
              render: (value?: number | string | null) => formatStamp(value),
            },
            {
              title: '操作',
              key: 'actions',
              width: 110,
              render: (_: unknown, row: StorageTrashItem) => (
                <Popconfirm
                  title={`恢复 ${row.key}？`}
                  okText="确认"
                  cancelText="取消"
                  onConfirm={() => handleRestore(row)}
                >
                  <Button
                    type="link"
                    size="small"
                    icon={<UndoOutlined />}
                    loading={trashBusy === row.key}
                  >
                    恢复
                  </Button>
                </Popconfirm>
              ),
            },
          ]}
        />
      </Card>

      {canAgentManage && (
        <Card
          size="small"
          title={
            <Space>
              <WarningOutlined />
              竞速冲突裁决
            </Space>
          }
          extra={
            <Space wrap>
              <Select
                size="small"
                value={conflictStatus}
                onChange={(value) => {
                  setConflictStatus(value);
                  void loadConflicts(value, 1, conflictPageSize);
                }}
                aria-label="冲突状态筛选"
                style={{ width: 140 }}
                options={[
                  { value: 'pending', label: '待裁决' },
                  { value: 'resolved', label: '已裁决' },
                  { value: 'all', label: '全部' },
                ]}
              />
              <Button
                size="small"
                icon={<ReloadOutlined />}
                loading={conflictLoading}
                onClick={() => loadConflicts(conflictStatus, conflictPage, conflictPageSize)}
              >
                刷新
              </Button>
            </Space>
          }
        >
          {conflictError && (
            <Alert type="warning" showIcon message={conflictError} style={{ marginBottom: 12 }} />
          )}
          <Table
            size="small"
            rowKey="id"
            loading={conflictLoading}
            dataSource={conflicts}
            pagination={{
              current: conflictPage,
              pageSize: conflictPageSize,
              total: conflictTotal,
              size: 'small',
              showSizeChanger: true,
              pageSizeOptions: [10, 20, 50],
              showTotal: (total) => `共 ${total} 条`,
              onChange: (page, size) => {
                void loadConflicts(conflictStatus, page, size);
              },
            }}
            locale={{ emptyText: '暂无冲突记录' }}
            columns={[
              { title: '文件路径', dataIndex: 'path', key: 'path' },
              {
                title: '任务',
                dataIndex: 'task_id',
                key: 'task_id',
                width: 160,
                render: (value: string) => <Typography.Text code>{value}</Typography.Text>,
              },
              {
                title: '智能体',
                key: 'agents',
                width: 180,
                render: (_: unknown, row: RaceConflictItem) => (
                  <Typography.Text type="secondary">
                    {row.winner_agent_id || '-'} / {row.other_agent_id || '-'}
                  </Typography.Text>
                ),
              },
              {
                title: '状态',
                dataIndex: 'status',
                key: 'status',
                width: 100,
                render: (value: string) => (
                  <Tag color={value === 'resolved' ? 'success' : 'warning'}>{value}</Tag>
                ),
              },
              {
                title: '裁决结果',
                dataIndex: 'resolution',
                key: 'resolution',
                width: 110,
                render: (value?: string | null) => value || '-',
              },
              {
                title: '操作',
                key: 'actions',
                width: 300,
                render: (_: unknown, row: RaceConflictItem) => (
                  <Space size={4} wrap>
                    <Button type="link" size="small" onClick={() => setDetailConflict(row)}>
                      详情
                    </Button>
                    {row.status === 'resolved' ? (
                      <Typography.Text type="secondary">已处理</Typography.Text>
                    ) : (
                      <>
                        <Select
                          size="small"
                          value={resolutions[row.id] || 'winner'}
                          onChange={(value) =>
                            setResolutions((prev) => ({
                              ...prev,
                              [row.id]: value as 'winner' | 'loser' | 'manual',
                            }))
                          }
                          aria-label={`冲突 ${row.id} 裁决方式`}
                          style={{ width: 120 }}
                          options={[
                            { value: 'winner', label: '保留胜出' },
                            { value: 'loser', label: '改用另一候选' },
                            { value: 'manual', label: '人工处理' },
                          ]}
                        />
                        <Popconfirm
                          title="确认按所选方式裁决？"
                          okText="确认"
                          cancelText="取消"
                          onConfirm={() => handleResolve(row)}
                        >
                          <Button size="small" loading={resolveBusy === row.id}>
                            裁决
                          </Button>
                        </Popconfirm>
                      </>
                    )}
                  </Space>
                ),
              },
            ]}
          />
        </Card>
      )}

      {/* 冲突详情：排查时查看双方候选与后端透传的原始 detail */}
      <Drawer
        title="冲突详情"
        width={520}
        open={!!detailConflict}
        onClose={() => setDetailConflict(null)}
      >
        {detailConflict && (
          <Space direction="vertical" size="middle" style={{ width: '100%' }}>
            <Descriptions column={1} size="small" bordered>
              <Descriptions.Item label="冲突 ID">{detailConflict.id}</Descriptions.Item>
              <Descriptions.Item label="任务">{detailConflict.task_id}</Descriptions.Item>
              <Descriptions.Item label="子任务">
                {detailConflict.subtask_id || '-'}
              </Descriptions.Item>
              <Descriptions.Item label="文件路径">
                <Typography.Text code>{detailConflict.path}</Typography.Text>
              </Descriptions.Item>
              <Descriptions.Item label="智能体类型">
                {detailConflict.agent_type || '-'}
              </Descriptions.Item>
              <Descriptions.Item label="胜出 / 另一候选">
                {detailConflict.winner_agent_id || '-'} / {detailConflict.other_agent_id || '-'}
              </Descriptions.Item>
              <Descriptions.Item label="状态">
                <Tag color={detailConflict.status === 'resolved' ? 'success' : 'warning'}>
                  {detailConflict.status}
                </Tag>
              </Descriptions.Item>
              <Descriptions.Item label="裁决结果">
                {detailConflict.resolution || '-'}
              </Descriptions.Item>
            </Descriptions>
            <div>
              <Typography.Text strong>原始 detail</Typography.Text>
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
                {detailConflict.detail
                  ? JSON.stringify(detailConflict.detail, null, 2)
                  : '后端未提供额外排查信息'}
              </pre>
            </div>
          </Space>
        )}
      </Drawer>
    </div>
  );
}
