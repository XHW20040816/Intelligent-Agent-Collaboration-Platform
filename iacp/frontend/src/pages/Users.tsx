import { useEffect, useMemo, useState } from 'react';
import {
  App as AntApp,
  Button,
  Card,
  Descriptions,
  Divider,
  Drawer,
  Form,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
  Typography,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import {
  ApartmentOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  SearchOutlined,
  UserAddOutlined,
} from '@ant-design/icons';
import {
  userApi,
  teamApi,
  permissionAdminApi,
  tokenStore,
  type PermissionPoint,
  type PlatformUser,
} from '../api';
import { useI18n } from '../i18n';
import type { Team } from '../types';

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

  // 团队管理（user:manage）与角色管理：用户页是管理员线，统一放这里
  const [teams, setTeams] = useState<Team[]>([]);
  const [teamModalOpen, setTeamModalOpen] = useState(false);
  const [teamForm] = Form.useForm();
  const [teamPending, setTeamPending] = useState(false);
  const [roleModalOpen, setRoleModalOpen] = useState(false);
  const [roleForm] = Form.useForm();
  const [rolePending, setRolePending] = useState(false);
  // 编辑自定义角色的显示名与权限点
  const [roleEdit, setRoleEdit] = useState<{
    name: string;
    label: string;
    permissions: string[];
  } | null>(null);
  const [roleEditForm] = Form.useForm();
  const [roleEditPending, setRoleEditPending] = useState(false);
  const [permissionPoints, setPermissionPoints] = useState<PermissionPoint[]>([]);

  const loadTeams = async () => {
    try {
      const data = await teamApi.list();
      setTeams(data.items || []);
    } catch {
      // 团队列表读取失败不阻塞用户管理
    }
  };

  const loadRoles = async () => {
    try {
      const data = await userApi.roles();
      setRoles(data.items || []);
      setAssignable(data.assignable || []);
    } catch {
      // 角色配置读取失败不阻塞用户列表
    }
  };

  const load = async (nextPage = page, nextSize = pageSize, nextKeyword = keyword.trim()) => {
    setLoading(true);
    try {
      const data = await userApi.list(nextPage, nextSize, nextKeyword);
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
    void loadTeams();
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

  const errorDetail = (error: unknown, fallback: string) =>
    (error as { response?: { data?: { detail?: string } } })?.response?.data?.detail || fallback;

  const changeTeam = async (user: PlatformUser, teamId: string | null) => {
    setPendingId(user.id);
    try {
      const result = await userApi.updateTeam(user.id, teamId);
      message.success('所属团队已更新');
      setDetail((prev) =>
        prev && prev.id === user.id ? { ...prev, team_id: result.team_id } : prev,
      );
      await load(page, pageSize);
      await loadTeams();
    } catch (error) {
      message.error(errorDetail(error, '更新团队失败'));
    } finally {
      setPendingId(null);
    }
  };

  const openRoleModal = async () => {
    setRoleModalOpen(true);
    roleForm.resetFields();
    try {
      const data = await permissionAdminApi.listPoints();
      setPermissionPoints(data.items || []);
    } catch {
      // 权限点读取失败时仍可创建不带权限点的角色
      setPermissionPoints([]);
    }
  };

  const handleCreateRole = async () => {
    let values: { name: string; label: string; permissions?: string[] };
    try {
      values = await roleForm.validateFields();
    } catch {
      return;
    }
    setRolePending(true);
    try {
      await userApi.createRole(values.name.trim(), values.label.trim(), values.permissions || []);
      message.success('角色已创建');
      setRoleModalOpen(false);
      await loadRoles();
    } catch (error) {
      message.error(errorDetail(error, '创建角色失败'));
    } finally {
      setRolePending(false);
    }
  };

  const handleDeleteRole = async (name: string) => {
    try {
      await userApi.deleteRole(name);
      message.success(`角色 ${name} 已删除`);
      await loadRoles();
    } catch (error) {
      message.error(errorDetail(error, '删除角色失败'));
    }
  };

  const openRoleEdit = async (role: { name: string; label: string; permissions: string[] }) => {
    setRoleEdit(role);
    roleEditForm.setFieldsValue({
      label: role.label || role.name,
      permissions: role.permissions || [],
    });
    if (!permissionPoints.length) {
      try {
        const data = await permissionAdminApi.listPoints();
        setPermissionPoints(data.items || []);
      } catch {
        // 权限点读取失败时仍可改显示名
      }
    }
  };

  const handleEditRole = async () => {
    if (!roleEdit) return;
    let values: { label: string; permissions?: string[] };
    try {
      values = await roleEditForm.validateFields();
    } catch {
      return;
    }
    setRoleEditPending(true);
    try {
      await userApi.updateRoleDef(roleEdit.name, values.label.trim(), values.permissions || []);
      message.success(`角色 ${roleEdit.name} 已更新`);
      setRoleEdit(null);
      await loadRoles();
    } catch (error) {
      message.error(errorDetail(error, '更新角色失败'));
    } finally {
      setRoleEditPending(false);
    }
  };

  const handleCreateTeam = async () => {
    let values: { name: string; description?: string };
    try {
      values = await teamForm.validateFields();
    } catch {
      return;
    }
    setTeamPending(true);
    try {
      await teamApi.create(values.name.trim(), (values.description || '').trim());
      message.success('团队已创建');
      teamForm.resetFields();
      await loadTeams();
    } catch (error) {
      message.error(errorDetail(error, '创建团队失败'));
    } finally {
      setTeamPending(false);
    }
  };

  const handleDeleteTeam = async (team: Team) => {
    try {
      const result = await teamApi.remove(team.id);
      message.success(
        `团队已删除：${result.members_detached} 名成员移出，${result.articles_demoted} 条知识收回私有`,
      );
      await loadTeams();
      await load(page, pageSize);
    } catch (error) {
      message.error(errorDetail(error, '删除团队失败'));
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
              onChange={(e) => {
                setKeyword(e.target.value);
                // 清空输入立即恢复全量；输入中保留即时本地过滤，回车后再走服务端搜索
                if (!e.target.value) {
                  setPage(1);
                  void load(1, pageSize, '');
                }
              }}
              onPressEnter={() => {
                setPage(1);
                void load(1, pageSize, keyword.trim());
              }}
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
            <Button icon={<SafetyCertificateOutlined />} onClick={openRoleModal}>
              角色管理
            </Button>
            <Button icon={<ApartmentOutlined />} onClick={() => setTeamModalOpen(true)}>
              团队管理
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
                <Descriptions.Item label="所属团队">
                  <Select
                    size="small"
                    allowClear
                    value={detail.team_id || undefined}
                    placeholder="未加入团队"
                    loading={pendingId === detail.id}
                    onChange={(value) => changeTeam(detail, (value as string) || null)}
                    aria-label={`所属团队 ${detail.username}`}
                    options={teams.map((team) => ({
                      value: team.id,
                      label: `${team.name}（${team.member_count} 人）`,
                    }))}
                    style={{ width: 220 }}
                  />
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

        {/* 角色管理：查看已有角色、创建自定义角色、删除非内置角色 */}
        <Modal
          title="角色管理"
          open={roleModalOpen}
          onCancel={() => setRoleModalOpen(false)}
          footer={null}
          width={720}
        >
          <Table
            size="small"
            rowKey="name"
            dataSource={roles}
            pagination={false}
            locale={{ emptyText: '暂无角色' }}
            columns={[
              {
                title: '角色',
                dataIndex: 'label',
                key: 'label',
                render: (label: string, row) => (
                  <Space size={4}>
                    <Tag>{row.name}</Tag>
                    <span>{label || row.name}</span>
                    {row.builtin && <Tag color="gold">内置</Tag>}
                  </Space>
                ),
              },
              {
                title: '权限点',
                dataIndex: 'permissions',
                key: 'permissions',
                render: (permissions: string[]) =>
                  permissions?.length ? (
                    <Space size={4} wrap>
                      {permissions.map((p) => (
                        <Tag key={p}>{p}</Tag>
                      ))}
                    </Space>
                  ) : (
                    <Typography.Text type="secondary">无</Typography.Text>
                  ),
              },
              {
                title: '操作',
                key: 'actions',
                width: 140,
                render: (_: unknown, row) => (
                  <Space size={0}>
                    <Button
                      type="link"
                      size="small"
                      disabled={row.builtin}
                      onClick={() => openRoleEdit(row)}
                    >
                      编辑
                    </Button>
                    <Popconfirm
                      title={`删除角色 ${row.name}？`}
                      onConfirm={() => handleDeleteRole(row.name)}
                      okText="确认"
                      cancelText="取消"
                      disabled={row.builtin}
                    >
                      <Button type="link" size="small" danger disabled={row.builtin}>
                        删除
                      </Button>
                    </Popconfirm>
                  </Space>
                ),
              },
            ]}
          />
          <Divider plain>新建角色</Divider>
          <Form form={roleForm} layout="vertical">
            <Form.Item
              name="name"
              label="角色标识"
              rules={[{ required: true, message: '请输入角色标识' }]}
            >
              <Input placeholder="如 reviewer" />
            </Form.Item>
            <Form.Item
              name="label"
              label="显示名称"
              rules={[{ required: true, message: '请输入显示名称' }]}
            >
              <Input placeholder="如 审阅员" />
            </Form.Item>
            <Form.Item name="permissions" label="权限点">
              <Select
                mode="multiple"
                allowClear
                placeholder="选择该角色拥有的权限点"
                options={permissionPoints.map((point) => ({
                  value: point.key,
                  label: `${point.label}（${point.key}）`,
                }))}
              />
            </Form.Item>
          </Form>
          <Button type="primary" loading={rolePending} onClick={handleCreateRole}>
            创建角色
          </Button>
        </Modal>

        {/* 编辑自定义角色：显示名与权限点，内置角色后端拒绝修改 */}
        <Modal
          title={roleEdit ? `编辑角色 · ${roleEdit.name}` : '编辑角色'}
          open={!!roleEdit}
          onCancel={() => setRoleEdit(null)}
          onOk={handleEditRole}
          confirmLoading={roleEditPending}
          okText="保存"
          cancelText="取消"
        >
          <Form form={roleEditForm} name="roleEdit" layout="vertical">
            <Form.Item
              name="label"
              label="显示名称"
              rules={[{ required: true, message: '请输入显示名称' }]}
            >
              <Input placeholder="如 审阅员" />
            </Form.Item>
            <Form.Item name="permissions" label="权限点">
              <Select
                mode="multiple"
                allowClear
                placeholder="选择该角色拥有的权限点"
                options={permissionPoints.map((point) => ({
                  value: point.key,
                  label: `${point.label}（${point.key}）`,
                }))}
              />
            </Form.Item>
          </Form>
        </Modal>

        {/* 团队管理：新建/删除团队，删除会移出成员并收回团队可见知识 */}
        <Modal
          title="团队管理"
          open={teamModalOpen}
          onCancel={() => setTeamModalOpen(false)}
          footer={null}
          width={680}
        >
          <Table
            size="small"
            rowKey="id"
            dataSource={teams}
            pagination={false}
            locale={{ emptyText: '暂无团队' }}
            columns={[
              { title: '团队名称', dataIndex: 'name', key: 'name' },
              {
                title: '成员数',
                dataIndex: 'member_count',
                key: 'member_count',
                width: 90,
                render: (v: number) => v ?? 0,
              },
              {
                title: '描述',
                dataIndex: 'description',
                key: 'description',
                render: (v: string) => v || '-',
              },
              {
                title: '操作',
                key: 'actions',
                width: 90,
                render: (_: unknown, row) => (
                  <Popconfirm
                    title={`删除团队 ${row.name}？`}
                    description="成员会被移出，团队可见的知识条目将收回私有。"
                    onConfirm={() => handleDeleteTeam(row)}
                    okText="确认"
                    cancelText="取消"
                  >
                    <Button type="link" size="small" danger>
                      删除
                    </Button>
                  </Popconfirm>
                ),
              },
            ]}
          />
          <Divider plain>新建团队</Divider>
          <Form form={teamForm} layout="vertical">
            <Form.Item
              name="name"
              label="团队名称"
              rules={[{ required: true, message: '请输入团队名称' }]}
            >
              <Input placeholder="如 研发部" />
            </Form.Item>
            <Form.Item name="description" label="描述">
              <Input placeholder="可选" />
            </Form.Item>
          </Form>
          <Button type="primary" loading={teamPending} onClick={handleCreateTeam}>
            创建团队
          </Button>
        </Modal>
      </Card>
    </>
  );
}
