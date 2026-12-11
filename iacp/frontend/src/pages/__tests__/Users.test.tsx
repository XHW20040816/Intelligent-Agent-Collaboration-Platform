import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import Users from '../Users';
import { I18nProvider } from '../../i18n';

const listMock = vi.fn();
const updateStatusMock = vi.fn();
const rolesMock = vi.fn();
const updateRoleMock = vi.fn();
const resetPasswordMock = vi.fn();
const updateTeamMock = vi.fn();
const createRoleMock = vi.fn();
const deleteRoleMock = vi.fn();
const updateRoleDefMock = vi.fn();
const teamListMock = vi.fn();
const teamCreateMock = vi.fn();
const teamRemoveMock = vi.fn();
const pointsMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    userApi: {
      list: (...args: unknown[]) => listMock(...args),
      get: vi.fn(),
      updateStatus: (...args: unknown[]) => updateStatusMock(...args),
      updateRole: (...args: unknown[]) => updateRoleMock(...args),
      resetPassword: (...args: unknown[]) => resetPasswordMock(...args),
      roles: () => rolesMock(),
      updateTeam: (...args: unknown[]) => updateTeamMock(...args),
      createRole: (...args: unknown[]) => createRoleMock(...args),
      deleteRole: (...args: unknown[]) => deleteRoleMock(...args),
      updateRoleDef: (...args: unknown[]) => updateRoleDefMock(...args),
    },
    teamApi: {
      ...actual.teamApi,
      list: (...args: unknown[]) => teamListMock(...args),
      create: (...args: unknown[]) => teamCreateMock(...args),
      remove: (...args: unknown[]) => teamRemoveMock(...args),
    },
    permissionAdminApi: {
      ...actual.permissionAdminApi,
      listPoints: (...args: unknown[]) => pointsMock(...args),
    },
  };
});

function renderUsers() {
  return render(
    <I18nProvider>
      <AntApp>
        <Users />
      </AntApp>
    </I18nProvider>,
  );
}

describe('用户管理页', () => {
  beforeEach(() => {
    localStorage.clear();
    listMock.mockReset();
    updateStatusMock.mockReset();
    rolesMock.mockReset();
    updateRoleMock.mockReset();
    resetPasswordMock.mockReset();
    updateTeamMock.mockReset();
    createRoleMock.mockReset();
    deleteRoleMock.mockReset();
    updateRoleDefMock.mockReset();
    teamListMock.mockReset();
    teamCreateMock.mockReset();
    teamRemoveMock.mockReset();
    pointsMock.mockReset();
    updateTeamMock.mockResolvedValue({ id: 'u2', team_id: 't1' });
    createRoleMock.mockResolvedValue({});
    deleteRoleMock.mockResolvedValue({});
    updateRoleDefMock.mockResolvedValue({});
    teamListMock.mockResolvedValue({
      items: [{ id: 't1', name: '研发部', description: '核心研发', member_count: 3 }],
    });
    teamCreateMock.mockResolvedValue({
      id: 't2',
      name: '测试部',
      description: '',
      member_count: 0,
    });
    teamRemoveMock.mockResolvedValue({
      deleted: 't1',
      members_detached: 2,
      articles_demoted: 1,
    });
    pointsMock.mockResolvedValue({
      items: [{ key: 'audit:read', label: '查看审计', resource: 'audit' }],
    });
    rolesMock.mockResolvedValue({
      items: [
        { name: 'ops_admin', label: '运维管理员', permissions: ['audit:read'], builtin: false },
        { name: 'admin', label: '管理员', permissions: ['users:manage'], builtin: true },
      ],
      assignable: ['ops_admin'],
    });
    updateRoleMock.mockResolvedValue({ id: 'u2', role: 'ops_admin' });
    resetPasswordMock.mockResolvedValue({ temporary_password: 'Tmp#123456' });
    listMock.mockResolvedValue({
      items: [
        {
          id: 'u1',
          username: 'admin',
          nickname: '管理员',
          role: 'admin',
          status: 'active',
          email: 'admin@example.com',
          created_at: '2026-11-01T02:00:00Z',
        },
        {
          id: 'u2',
          username: 'bob',
          nickname: '鲍勃',
          role: 'user',
          status: 'active',
          email: 'bob@example.com',
          created_at: '2026-11-20T02:00:00Z',
        },
      ],
      total: 2,
      page: 1,
      page_size: 20,
    });
    updateStatusMock.mockResolvedValue({ id: 'u2', status: 'disabled' });
  });

  it('加载并展示用户名、角色与状态', async () => {
    renderUsers();
    expect(await screen.findByText('admin')).toBeInTheDocument();
    expect(await screen.findByText('bob')).toBeInTheDocument();
    expect(screen.getAllByText('管理员').length).toBeGreaterThan(0);
    expect(screen.getAllByText('正常').length).toBe(2);
  });

  it('管理员账户的禁用按钮不可点击', async () => {
    renderUsers();
    const disableAdmin = await screen.findByRole('button', { name: '禁用 admin' });
    expect(disableAdmin).toBeDisabled();
  });

  it('禁用普通用户前弹出确认，确认后调用状态接口', async () => {
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: '禁用 bob' }));
    expect(await screen.findByText(/刷新令牌会立即失效/)).toBeInTheDocument();
    await user.click(await screen.findByRole('button', { name: /确\s*定/ }));
    await waitFor(() => expect(updateStatusMock).toHaveBeenCalledWith('u2', 'disabled'));
  });

  it('关键词按用户名或昵称过滤', async () => {
    const user = userEvent.setup();
    renderUsers();
    await screen.findByText('bob');
    await user.type(screen.getByLabelText('按用户名或昵称筛选'), '鲍勃');
    expect(screen.queryByText('admin')).not.toBeInTheDocument();
    expect(screen.getByText('bob')).toBeInTheDocument();
  });

  it('回车后携带关键词请求服务端搜索', async () => {
    const user = userEvent.setup();
    renderUsers();
    await screen.findByText('bob');

    await user.type(screen.getByLabelText('按用户名或昵称筛选'), 'bob{Enter}');

    await waitFor(() => expect(listMock).toHaveBeenCalledWith(1, 20, 'bob'));
  });

  it('刷新按钮重新拉取列表', async () => {
    const user = userEvent.setup();
    renderUsers();
    await screen.findByText('bob');
    await user.click(screen.getByRole('button', { name: '刷新' }));

    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2));
  });

  it('列表加载失败时提示且不崩溃', async () => {
    listMock.mockRejectedValueOnce(new Error('boom'));
    renderUsers();

    expect(await screen.findByText('用户列表加载失败')).toBeInTheDocument();
  });

  it('详情抽屉展示账号信息，可改角色', async () => {
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: '详情 bob' }));

    expect(await screen.findByText('bob@example.com')).toBeInTheDocument();
    expect(screen.getByText('u2')).toBeInTheDocument();

    // 非管理员角色可下拉修改（抽屉里第一个 combobox 是角色，第二个是团队）
    await user.click(within(screen.getByRole('dialog')).getAllByRole('combobox')[0]);
    await user.click(await screen.findByText('运维管理员'));
    await waitFor(() => expect(updateRoleMock).toHaveBeenCalledWith('u2', 'ops_admin'));
  });

  it('管理员账号在详情里不可改角色', async () => {
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: '详情 admin' }));

    expect(await screen.findByText('admin@example.com')).toBeInTheDocument();
    // 只剩团队选择器，没有角色选择器
    expect(within(screen.getByRole('dialog')).getAllByRole('combobox')).toHaveLength(1);
  });

  it('重置密码后弹窗展示一次性临时密码', async () => {
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: '详情 bob' }));
    await user.click(await screen.findByRole('button', { name: '重置密码 bob' }));
    await user.click(await screen.findByRole('button', { name: /确\s*定/ }));

    expect((await screen.findAllByText('临时密码已生成')).length).toBeGreaterThan(0);
    expect(await screen.findByText('Tmp#123456')).toBeInTheDocument();
    expect(resetPasswordMock).toHaveBeenCalledWith('u2');
  });

  it('重置密码失败时提示后端原因', async () => {
    resetPasswordMock.mockRejectedValueOnce({ response: { data: { detail: '权限不足' } } });
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: '详情 bob' }));
    await user.click(await screen.findByRole('button', { name: '重置密码 bob' }));
    await user.click(await screen.findByRole('button', { name: /确\s*定/ }));

    expect(await screen.findByText('权限不足')).toBeInTheDocument();
  });

  it('已禁用账号显示启用按钮并直接调用状态接口', async () => {
    listMock.mockResolvedValue({
      items: [
        {
          id: 'u3',
          username: 'carol',
          nickname: '卡罗尔',
          role: 'user',
          status: 'disabled',
          created_at: '',
        },
      ],
      total: 1,
      page: 1,
      page_size: 20,
    });
    const user = userEvent.setup();
    renderUsers();

    await user.click(await screen.findByRole('button', { name: '启用 carol' }));
    await waitFor(() => expect(updateStatusMock).toHaveBeenCalledWith('u3', 'active'));
  });

  it('禁用失败时提示后端原因', async () => {
    updateStatusMock.mockRejectedValueOnce({ response: { data: { detail: '不能禁用自己' } } });
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: '禁用 bob' }));
    await user.click(await screen.findByRole('button', { name: /确\s*定/ }));

    expect(await screen.findByText('不能禁用自己')).toBeInTheDocument();
  });

  it('翻页时携带新的页码与页大小重新加载', async () => {
    listMock.mockResolvedValue({
      items: [
        {
          id: 'u1',
          username: 'admin',
          nickname: '管理员',
          role: 'admin',
          status: 'active',
          created_at: '2026-11-01T02:00:00Z',
        },
      ],
      total: 40,
      page: 1,
      page_size: 20,
    });
    const user = userEvent.setup();
    renderUsers();
    await screen.findByText('admin');
    await user.click(screen.getByTitle('2'));

    await waitFor(() => expect(listMock).toHaveBeenCalledWith(2, 20, ''));
  });

  it('详情里可把用户分配到团队', async () => {
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: '详情 bob' }));

    const drawer = screen.getByRole('dialog');
    await user.click(within(drawer).getAllByRole('combobox')[1]);
    await user.click(await screen.findByText('研发部（3 人）'));

    await waitFor(() => expect(updateTeamMock).toHaveBeenCalledWith('u2', 't1'));
    expect((await screen.findAllByText('所属团队已更新')).length).toBeGreaterThan(0);
  });

  it('角色管理：创建自定义角色，内置角色不可删除', async () => {
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /角色管理/ }));

    expect(await screen.findByText('新建角色')).toBeInTheDocument();
    expect(screen.getByText('内置')).toBeInTheDocument();
    const roleModal = screen.getByRole('dialog');
    const deleteButtons = within(roleModal).getAllByRole('button', { name: '删除' });
    expect(deleteButtons[1]).toBeDisabled();

    await user.type(within(roleModal).getByPlaceholderText('如 reviewer'), 'reviewer');
    await user.type(within(roleModal).getByPlaceholderText('如 审阅员'), '审阅员');
    await user.click(within(roleModal).getByRole('combobox'));
    await user.click(await screen.findByText('查看审计（audit:read）'));
    await user.click(within(roleModal).getByRole('button', { name: /创建角色/ }));

    await waitFor(() =>
      expect(createRoleMock).toHaveBeenCalledWith('reviewer', '审阅员', ['audit:read']),
    );
    expect((await screen.findAllByText('角色已创建')).length).toBeGreaterThan(0);
  });

  it('角色管理：自定义角色删除前确认', async () => {
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /角色管理/ }));
    await screen.findByText('新建角色');

    await user.click(
      within(screen.getByRole('dialog')).getAllByRole('button', { name: '删除' })[0],
    );
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));

    await waitFor(() => expect(deleteRoleMock).toHaveBeenCalledWith('ops_admin'));
    expect((await screen.findAllByText('角色 ops_admin 已删除')).length).toBeGreaterThan(0);
  });

  it('角色管理：编辑自定义角色并保留权限点，内置角色不可编辑', async () => {
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /角色管理/ }));
    await screen.findByText('新建角色');

    const roleModal = screen.getByRole('dialog');
    const editButtons = within(roleModal).getAllByRole('button', { name: '编辑' });
    expect(editButtons[1]).toBeDisabled();

    await user.click(editButtons[0]);
    const editModal = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    const label = within(editModal).getByLabelText('显示名称');
    await user.clear(label);
    await user.type(label, '运维主管');
    await user.click(within(editModal).getByRole('button', { name: /保\s*存/ }));

    await waitFor(() =>
      expect(updateRoleDefMock).toHaveBeenCalledWith('ops_admin', '运维主管', ['audit:read']),
    );
    expect((await screen.findAllByText('角色 ops_admin 已更新')).length).toBeGreaterThan(0);
  });

  it('团队管理：创建团队并展示成员数', async () => {
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /团队管理/ }));

    expect(await screen.findByText('核心研发')).toBeInTheDocument();
    await user.type(within(screen.getByRole('dialog')).getByPlaceholderText('如 研发部'), '测试部');
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: /创建团队/ }));

    await waitFor(() => expect(teamCreateMock).toHaveBeenCalledWith('测试部', ''));
    expect((await screen.findAllByText('团队已创建')).length).toBeGreaterThan(0);
  });

  it('团队管理：删除团队后提示成员与知识条目去向', async () => {
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /团队管理/ }));
    await screen.findByText('核心研发');

    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: '删除' }));
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));

    await waitFor(() => expect(teamRemoveMock).toHaveBeenCalledWith('t1'));
    expect(
      (await screen.findAllByText('团队已删除：2 名成员移出，1 条知识收回私有')).length,
    ).toBeGreaterThan(0);
  });

  it('列表项缺少可选字段与非法时间时显示占位', async () => {
    listMock.mockResolvedValue({
      items: [
        {
          id: 'u10',
          username: 'biz',
          role: 'ops_admin',
          status: 'disabled',
          created_at: 'not-a-time',
        },
        { id: 'u11', username: 'dave', nickname: '', role: 'biz_admin', status: 'active' },
      ],
      total: 2,
      page: 1,
      page_size: 20,
    });
    renderUsers();

    expect(await screen.findByText('biz')).toBeInTheDocument();
    // 非内置角色走兜底颜色，并按内置字典翻译
    expect(screen.getByText('运维管理员')).toBeInTheDocument();
    expect(screen.getByText('业务管理员')).toBeInTheDocument();
    // 非法时间原样展示，缺省昵称与时间用占位符
    expect(screen.getByText('not-a-time')).toBeInTheDocument();
    expect(screen.getAllByText('-').length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText('已禁用')).toBeInTheDocument();
    expect(screen.getByText('正常')).toBeInTheDocument();
  });

  it('详情抽屉对缺失的昵称、邮箱与禁用状态显示占位', async () => {
    listMock.mockResolvedValue({
      items: [{ id: 'u4', username: 'dave', role: 'user', status: 'disabled' }],
      total: 1,
      page: 1,
      page_size: 20,
    });
    const user = userEvent.setup();
    renderUsers();

    await user.click(await screen.findByRole('button', { name: '详情 dave' }));
    const drawer = await screen.findByRole('dialog');

    expect(within(drawer).getAllByText('-').length).toBeGreaterThanOrEqual(2);
    expect(within(drawer).getByText('已禁用')).toBeInTheDocument();
    expect(within(drawer).getByText('u4')).toBeInTheDocument();
  });

  it('登录用户在自己账号上显示「我」且不可自行重置密码', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u2', username: 'bob', role: 'user' }));
    const user = userEvent.setup();
    renderUsers();

    expect(await screen.findByText('我')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '详情 bob' }));

    expect(await screen.findByRole('button', { name: '重置密码 bob' })).toBeDisabled();
  });

  it('清空搜索框后立即按空关键词重新加载全量', async () => {
    const user = userEvent.setup();
    renderUsers();
    await screen.findByText('bob');

    const input = screen.getByLabelText('按用户名或昵称筛选');
    await user.type(input, 'bob');
    await user.clear(input);

    await waitFor(() => expect(listMock).toHaveBeenLastCalledWith(1, 20, ''));
  });

  it('昵称缺省的用户按用户名过滤时也能命中', async () => {
    listMock.mockResolvedValue({
      items: [
        { id: 'u5', username: 'dave', role: 'user', status: 'active' },
        { id: 'u6', username: 'erin', nickname: '艾琳', role: 'user', status: 'active' },
      ],
      total: 2,
      page: 1,
      page_size: 20,
    });
    const user = userEvent.setup();
    renderUsers();
    await screen.findByText('dave');

    await user.type(screen.getByLabelText('按用户名或昵称筛选'), 'erin');

    expect(screen.getByText('erin')).toBeInTheDocument();
    expect(screen.queryByText('dave')).not.toBeInTheDocument();
  });

  it('自定义角色按内置字典或角色配置里的显示名展示', async () => {
    listMock.mockResolvedValue({
      items: [
        { id: 'u7', username: 'frank', role: 'auditor', status: 'active' },
        { id: 'u8', username: 'gina', role: 'reviewer', status: 'active' },
        { id: 'u9', username: 'hank', role: 'viewer', status: 'active' },
      ],
      total: 3,
      page: 1,
      page_size: 20,
    });
    rolesMock.mockResolvedValue({
      items: [
        { name: 'auditor', label: '审计员', permissions: [], builtin: false },
        { name: 'viewer', label: '', permissions: [], builtin: false },
      ],
      assignable: ['auditor', 'viewer'],
    });
    renderUsers();

    // 配置里有显示名时用显示名；显示名为空或未配置时回退到角色标识
    expect(await screen.findByText('审计员')).toBeInTheDocument();
    expect(screen.getAllByText('reviewer').length).toBeGreaterThan(0);
    expect(screen.getAllByText('viewer').length).toBeGreaterThan(0);
  });

  it('列表/角色/团队接口缺省字段时按空集合处理', async () => {
    listMock.mockResolvedValue({});
    rolesMock.mockResolvedValue({});
    teamListMock.mockResolvedValue({});
    renderUsers();

    expect(await screen.findByText('暂无用户')).toBeInTheDocument();
    expect(screen.queryByText('用户列表加载失败')).not.toBeInTheDocument();
  });

  it('角色配置读取失败不影响用户列表展示', async () => {
    rolesMock.mockRejectedValue(new Error('boom'));
    renderUsers();

    expect(await screen.findByText('bob')).toBeInTheDocument();
    expect(screen.queryByText('用户列表加载失败')).not.toBeInTheDocument();
  });

  it('团队列表读取失败时团队弹窗显示暂无团队', async () => {
    teamListMock.mockRejectedValue(new Error('boom'));
    const user = userEvent.setup();
    renderUsers();
    await screen.findByText('bob');

    await user.click(screen.getByRole('button', { name: /团队管理/ }));

    expect(await screen.findByText('暂无团队')).toBeInTheDocument();
  });

  it('团队缺少成员数与描述时显示占位', async () => {
    teamListMock.mockResolvedValue({ items: [{ id: 't9', name: '空团队' }] });
    const user = userEvent.setup();
    renderUsers();
    await screen.findByText('bob');

    await user.click(screen.getByRole('button', { name: /团队管理/ }));
    const modal = await screen.findByRole('dialog');

    expect(await within(modal).findByText('空团队')).toBeInTheDocument();
    expect(within(modal).getByText('0')).toBeInTheDocument();
    expect(within(modal).getByText('-')).toBeInTheDocument();
  });

  it('禁用接口失败且无后端明细时使用兜底文案', async () => {
    updateStatusMock.mockRejectedValueOnce({});
    const user = userEvent.setup();
    renderUsers();

    await user.click(await screen.findByRole('button', { name: '禁用 bob' }));
    await user.click(await screen.findByRole('button', { name: /确\s*定/ }));

    expect(await screen.findByText('操作失败，请稍后重试')).toBeInTheDocument();
  });

  it('修改角色失败时提示后端原因', async () => {
    updateRoleMock.mockRejectedValueOnce({ response: { data: { detail: '不能修改该用户角色' } } });
    const user = userEvent.setup();
    renderUsers();

    await user.click(await screen.findByRole('button', { name: '详情 bob' }));
    const drawer = screen.getByRole('dialog');
    await user.click(within(drawer).getAllByRole('combobox')[0]);
    await user.click(await screen.findByText('运维管理员'));

    expect(await screen.findByText('不能修改该用户角色')).toBeInTheDocument();
  });

  it('清空所属团队时以 null 提交，失败时提示兜底文案', async () => {
    listMock.mockResolvedValue({
      items: [
        {
          id: 'u2',
          username: 'bob',
          nickname: '鲍勃',
          role: 'user',
          status: 'active',
          team_id: 't1',
        },
      ],
      total: 1,
      page: 1,
      page_size: 20,
    });
    updateTeamMock.mockRejectedValue({});
    const user = userEvent.setup();
    renderUsers();

    await user.click(await screen.findByRole('button', { name: '详情 bob' }));
    const drawer = screen.getByRole('dialog');
    const clear = drawer.querySelector('.ant-select-clear');
    expect(clear).not.toBeNull();

    await user.click(clear as HTMLElement);

    await waitFor(() => expect(updateTeamMock).toHaveBeenCalledWith('u2', null));
    expect(await screen.findByText('更新团队失败')).toBeInTheDocument();
  });

  it('创建角色：必填校验拦截，未选权限点时提交空数组并提示后端原因', async () => {
    createRoleMock.mockRejectedValueOnce({ response: { data: { detail: '角色标识已存在' } } });
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /角色管理/ }));
    await screen.findByText('新建角色');

    const modal = screen.getByRole('dialog');
    await user.click(within(modal).getByRole('button', { name: /创建角色/ }));
    expect(await screen.findByText('请输入角色标识')).toBeInTheDocument();
    expect(createRoleMock).not.toHaveBeenCalled();

    await user.type(within(modal).getByPlaceholderText('如 reviewer'), 'reviewer');
    await user.type(within(modal).getByPlaceholderText('如 审阅员'), '审阅员');
    await user.click(within(modal).getByRole('button', { name: /创建角色/ }));

    await waitFor(() => expect(createRoleMock).toHaveBeenCalledWith('reviewer', '审阅员', []));
    expect(await screen.findByText('角色标识已存在')).toBeInTheDocument();
  });

  it('删除角色失败时提示兜底文案', async () => {
    deleteRoleMock.mockRejectedValueOnce({});
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /角色管理/ }));
    await screen.findByText('新建角色');

    await user.click(
      within(screen.getByRole('dialog')).getAllByRole('button', { name: '删除' })[0],
    );
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));

    expect(await screen.findByText('删除角色失败')).toBeInTheDocument();
  });

  it('角色缺少显示名与权限点时用标识占位，编辑时回填标识且权限点读取失败不阻塞', async () => {
    rolesMock.mockResolvedValue({
      items: [{ name: 'reviewer', label: '', builtin: false }],
      assignable: ['reviewer'],
    });
    pointsMock.mockRejectedValue(new Error('boom'));
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /角色管理/ }));
    await screen.findByText('新建角色');

    const roleModal = screen.getByRole('dialog');
    expect(within(roleModal).getAllByText('reviewer').length).toBeGreaterThanOrEqual(2);
    expect(within(roleModal).getByText('无')).toBeInTheDocument();

    await user.click(within(roleModal).getByRole('button', { name: '编辑' }));
    const editModal = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    expect(within(editModal).getByLabelText('显示名称')).toHaveValue('reviewer');
  });

  it('编辑角色清空权限点后提交空数组，失败提示兜底文案', async () => {
    updateRoleDefMock.mockRejectedValueOnce({});
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /角色管理/ }));
    await screen.findByText('新建角色');

    await user.click(
      within(screen.getByRole('dialog')).getAllByRole('button', { name: '编辑' })[0],
    );
    const editModal = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    const clear = editModal.querySelector('.ant-select-clear');
    expect(clear).not.toBeNull();

    await user.click(clear as HTMLElement);
    await user.click(within(editModal).getByRole('button', { name: /保\s*存/ }));

    await waitFor(() =>
      expect(updateRoleDefMock).toHaveBeenCalledWith('ops_admin', '运维管理员', []),
    );
    expect(await screen.findByText('更新角色失败')).toBeInTheDocument();
  });

  it('编辑角色清空显示名时不提交', async () => {
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /角色管理/ }));
    await screen.findByText('新建角色');

    await user.click(
      within(screen.getByRole('dialog')).getAllByRole('button', { name: '编辑' })[0],
    );
    const editModal = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    await user.clear(within(editModal).getByLabelText('显示名称'));
    await user.click(within(editModal).getByRole('button', { name: /保\s*存/ }));

    expect(await screen.findByText('请输入显示名称')).toBeInTheDocument();
    expect(updateRoleDefMock).not.toHaveBeenCalled();
  });

  it('创建团队：必填校验拦截，失败时提示兜底文案', async () => {
    teamCreateMock.mockRejectedValueOnce({});
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /团队管理/ }));
    await screen.findByText('核心研发');

    const modal = screen.getByRole('dialog');
    await user.click(within(modal).getByRole('button', { name: /创建团队/ }));
    expect(await screen.findByText('请输入团队名称')).toBeInTheDocument();
    expect(teamCreateMock).not.toHaveBeenCalled();

    await user.type(within(modal).getByPlaceholderText('如 研发部'), '测试部');
    await user.click(within(modal).getByRole('button', { name: /创建团队/ }));

    expect(await screen.findByText('创建团队失败')).toBeInTheDocument();
  });

  it('删除团队失败时提示后端原因', async () => {
    teamRemoveMock.mockRejectedValueOnce({ response: { data: { detail: '团队仍有进行中任务' } } });
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /团队管理/ }));
    await screen.findByText('核心研发');

    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: '删除' }));
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));

    expect(await screen.findByText('团队仍有进行中任务')).toBeInTheDocument();
  });

  it('重置密码失败且无后端明细时使用兜底文案', async () => {
    resetPasswordMock.mockRejectedValueOnce({});
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: '详情 bob' }));
    await user.click(await screen.findByRole('button', { name: '重置密码 bob' }));
    await user.click(await screen.findByRole('button', { name: /确\s*定/ }));

    expect(await screen.findByText('重置密码失败')).toBeInTheDocument();
  });

  it('修改角色失败且无后端明细时使用兜底文案', async () => {
    updateRoleMock.mockRejectedValueOnce({});
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: '详情 bob' }));

    const drawer = screen.getByRole('dialog');
    await user.click(within(drawer).getAllByRole('combobox')[0]);
    await user.click(await screen.findByText('运维管理员'));

    expect(await screen.findByText('操作失败，请稍后重试')).toBeInTheDocument();
  });

  it('权限点接口缺少 items 时角色弹窗仍可打开与编辑', async () => {
    pointsMock.mockResolvedValue({});
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: /角色管理/ }));
    await screen.findByText('新建角色');

    await user.click(
      within(screen.getByRole('dialog')).getAllByRole('button', { name: '编辑' })[0],
    );
    const editModal = screen.getAllByRole('dialog').at(-1) as HTMLElement;

    expect(within(editModal).getByLabelText('显示名称')).toHaveValue('运维管理员');
    await waitFor(() => expect(pointsMock).toHaveBeenCalledTimes(2));
  });
});
