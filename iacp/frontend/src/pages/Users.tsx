import { useEffect, useMemo, useState } from 'react';
import {
  App as AntApp,
  Button,
  Card,
  Descriptions,
  Drawer,
  Input,
  Select,
  Space,
  Table,
  Tag,
  Typography,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { ReloadOutlined, SearchOutlined, UserAddOutlined } from '@ant-design/icons';
import { userApi, tokenStore, type PlatformUser } from '../api';
import { useI18n } from '../i18n';

function formatTime(value?: string | null): string {
  if (!value) return '-';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

export default function Users() {
  const { t } = useI18n();
  const { message, modal } = AntApp.useApp();
  const [items, setItems] = useState<PlatformUser[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [loading, setLoading] = useState(false);
  const [keyword, setKeyword] = useState('');
  const [detail, setDetail] = useState<PlatformUser | null>(null);
  const [pendingId, setPendingId] = useState<string | null>(null);
  const [roles, setRoles] = useState<
    { name: string; label: string; permissions: string[]; builtin: boolean }[]
  >([]);
  const [assignable, setAssignable] = useState<string[]>([]);
  const me = tokenStore.getUser();

  const loadRoles = async () => {
    try {
      const data = await userApi.roles();
      setRoles(data.items || []);
      setAssignable(data.assignable || []);
    } catch {
      // 角色配置读取失败不阻塞用户列表
    }
  };

  const load = async (nextPage = page, nextSize = pageSize) => {
    setLoading(true);
    try {
      const data = await userApi.list(nextPage, nextSize);
      setItems(data.items || []);
      setTotal(data.total || 0);
    } catch {
      message.error(t('users.loadFailed'));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load(1, pageSize);
    void loadRoles();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const filtered = useMemo(() => {
    const key = keyword.trim().toLowerCase();
    if (!key) return items;
    return items.filter(
      (u) =>
        u.username.toLowerCase().includes(key) || (u.nickname || '').toLowerCase().includes(key),
    );
  }, [items, keyword]);

  const changeStatus = async (user: PlatformUser, next: 'active' | 'disabled') => {
    setPendingId(user.id);
    try {
      await userApi.updateStatus(user.id, next);
      message.success(t('users.updated'));
      await load(page, pageSize);
    } catch (error) {
      const detailText = (error as { response?: { data?: { detail?: string } } })?.response?.data
        ?.detail;
      message.error(detailText || t('login.failed'));
    } finally {
      setPendingId(null);
    }
  };

  const roleLabel = (role: string) => {
    if (role === 'admin') return t('users.admin');
    if (role === 'user') return t('users.user');
    if (role === 'ops_admin') return t('users.opsAdmin');
    if (role === 'biz_admin') return t('users.bizAdmin');
    const found = roles.find((item) => item.name === role);
    if (found) return found.label || found.name;
    return role;
  };

  const changeRole = async (user: PlatformUser, role: string) => {
    setPendingId(user.id);
    try {
      await userApi.updateRole(user.id, role);
      message.success(t('users.updated'));
      setDetail((prev) => (prev && prev.id === user.id ? { ...prev, role } : prev));
      await load(page, pageSize);
    } catch (error) {
      const detailText = (error as { response?: { data?: { detail?: string } } })?.response?.data
        ?.detail;
      message.error(detailText || t('login.failed'));
    } finally {
      setPendingId(null);
    }
  };

  const confirmReset = (user: PlatformUser) => {
    modal.confirm({
      title: `${t('users.resetPassword')} ${user.username}?`,
      content: t('users.resetConfirm'),
      okText: t('common.ok'),
      cancelText: t('common.cancel'),
      okButtonProps: { danger: true },
      onOk: async () => {
        setPendingId(user.id);
        try {
          const result = await userApi.resetPassword(user.id);
          modal.success({
            title: t('users.resetDone'),
            content: (
              <Space direction="vertical" size={8}>
                <Typography.Text type="secondary">{t('users.resetTempHint')}</Typography.Text>
                <Typography.Text code copyable>
                  {result.temporary_password}
                </Typography.Text>
              </Space>
            ),
          });
        } catch (error) {
          const detailText = (error as { response?: { data?: { detail?: string } } })?.response
            ?.data?.detail;
          message.error(detailText || t('users.resetFailed'));
        } finally {
          setPendingId(null);
        }
      },
    });
  };

  const confirmDisable = (user: PlatformUser) => {
    modal.confirm({
      title: `${t('users.disable')} ${user.username}?`,
      content: t('users.disableConfirm'),
      okText: t('common.ok'),
      cancelText: t('common.cancel'),
      okButtonProps: { danger: true },
      onOk: () => changeStatus(user, 'disabled'),
    });
  };

  const columns: ColumnsType<PlatformUser> = [
    {
      title: t('users.username'),
      dataIndex: 'username',
      render: (value: string, row) => (
        <Space size={6}>
          <Typography.Text strong>{value}</Typography.Text>
          {row.id === me?.id && <Tag color="blue">{t('users.you')}</Tag>}
        </Space>
      ),
    },
    {
      title: t('users.nickname'),
      dataIndex: 'nickname',
      render: (v: string) => <span data-i18n-ignore>{v || '-'}</span>,
    },
    {
      title: t('users.role'),
      dataIndex: 'role',
      width: 120,
      filters: [
        { text: t('users.admin'), value: 'admin' },
        { text: t('users.user'), value: 'user' },
      ],
      onFilter: (value, row) => row.role === value,
      render: (role: string) => (
        <Tag color={role === 'admin' ? 'gold' : role === 'user' ? 'default' : 'blue'}>
          {roleLabel(role)}
        </Tag>
      ),
    },
    {
      title: t('users.status'),
      dataIndex: 'status',
      width: 120,
      render: (status: string) => (
        <Tag color={status === 'active' ? 'success' : 'error'}>
          {status === 'active' ? t('users.active') : t('users.disabled')}
        </Tag>
      ),
    },
    {
      title: t('users.createdAt'),
      dataIndex: 'created_at',
      width: 190,
      render: (v: string) => formatTime(v),
    },
    {
      title: t('users.actions'),
      key: 'actions',
      width: 190,
      render: (_, row) => {
        const isAdminRow = row.role === 'admin';
        return (
          <Space size={4}>
            <Button
              type="link"
              size="small"
              onClick={() => setDetail(row)}
              aria-label={`${t('users.detail')} ${row.username}`}
            >
              {t('users.detail')}
            </Button>
            {row.status === 'active' ? (
              <Button
                type="link"
                size="small"
                danger
                disabled={isAdminRow || pendingId === row.id}
                onClick={() => confirmDisable(row)}
                aria-label={`${t('users.disable')} ${row.username}`}
                title={isAdminRow ? t('users.disableConfirm') : undefined}
              >
                {t('users.disable')}
              </Button>
            ) : (
              <Button
                type="link"
                size="small"
                disabled={pendingId === row.id}
                onClick={() => changeStatus(row, 'active')}
                aria-label={`${t('users.enable')} ${row.username}`}
              >
                {t('users.enable')}
              </Button>
            )}
          </Space>
        );
      },
    },
  ];

  return (
    <>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/users.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Citizens · 城邦公民</div>
          <h2 className="page-art-title">用户管理</h2>
          <p className="page-art-sub">
            如同市民大会上的名册——每一位公民，皆可在此登记、查证与除名。
          </p>
        </div>
      </div>
      <Card
        title={
          <Space>
            <UserAddOutlined aria-hidden />
            <span>{t('users.title')}</span>
          </Space>
        }
        extra={
          <Space>
            <Input
              allowClear
              prefix={<SearchOutlined aria-hidden />}
              placeholder={t('users.searchPlaceholder')}
              value={keyword}
              onChange={(e) => setKeyword(e.target.value)}
              aria-label={t('users.searchPlaceholder')}
              style={{ width: 230 }}
            />
            <Button
              icon={<ReloadOutlined />}
              onClick={() => load(page, pageSize)}
              aria-label={t('users.refresh')}
            >
              {t('users.refresh')}
            </Button>
          </Space>
        }
      >
        <Typography.Paragraph type="secondary" style={{ marginTop: 0 }}>
          {t('users.subtitle')}
        </Typography.Paragraph>
        <Table<PlatformUser>
          rowKey="id"
          size="middle"
          loading={loading}
          columns={columns}
          dataSource={filtered}
          locale={{ emptyText: t('users.empty') }}
          pagination={{
            current: page,
            pageSize,
            total,
            showSizeChanger: true,
            showTotal: (count) => `${count}`,
            onChange: (nextPage, nextSize) => {
              setPage(nextPage);
              setPageSize(nextSize);
              load(nextPage, nextSize);
            },
          }}
        />
        <Drawer
          title={detail ? `${t('users.detail')} · ${detail.username}` : t('users.detail')}
          open={!!detail}
          onClose={() => setDetail(null)}
          width={420}
        >
          {detail && (
            <>
              <Descriptions column={1} size="small" bordered>
                <Descriptions.Item label={t('users.username')}>{detail.username}</Descriptions.Item>
                <Descriptions.Item label={t('users.nickname')}>
                  <span data-i18n-ignore>{detail.nickname || '-'}</span>
                </Descriptions.Item>
                <Descriptions.Item label="Email">{detail.email || '-'}</Descriptions.Item>
                <Descriptions.Item label={t('users.role')}>
                  {detail.role === 'admin' ? (
                    t('users.admin')
                  ) : (
                    <Select
                      size="small"
                      value={detail.role}
                      loading={pendingId === detail.id}
                      onChange={(value) => changeRole(detail, value)}
                      aria-label={`${t('users.role')} ${detail.username}`}
                      options={assignable.map((name) => ({ value: name, label: roleLabel(name) }))}
                      style={{ width: 140 }}
                    />
                  )}
                </Descriptions.Item>
                <Descriptions.Item label={t('users.status')}>
                  {detail.status === 'active' ? t('users.active') : t('users.disabled')}
                </Descriptions.Item>
                <Descriptions.Item label={t('users.createdAt')}>
                  {formatTime(detail.created_at)}
                </Descriptions.Item>
                <Descriptions.Item label="ID">{detail.id}</Descriptions.Item>
              </Descriptions>
              <Button
                danger
                block
                style={{ marginTop: 16 }}
                disabled={detail.id === me?.id || pendingId === detail.id}
                onClick={() => confirmReset(detail)}
                aria-label={`${t('users.resetPassword')} ${detail.username}`}
              >
                {t('users.resetPassword')}
              </Button>
            </>
          )}
        </Drawer>
      </Card>
    </>
  );
}
