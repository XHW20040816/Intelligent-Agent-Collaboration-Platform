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
    rolesMock.mockResolvedValue({
      items: [{ name: 'ops_admin', label: '运维管理员', permissions: [], builtin: false }],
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

    // 非管理员角色可下拉修改（分页页大小选择器也是 combobox，需限定在抽屉内）
    await user.click(within(screen.getByRole('dialog')).getByRole('combobox'));
    await user.click(await screen.findByText('运维管理员'));
    await waitFor(() => expect(updateRoleMock).toHaveBeenCalledWith('u2', 'ops_admin'));
  });

  it('管理员账号在详情里不可改角色', async () => {
    const user = userEvent.setup();
    renderUsers();
    await user.click(await screen.findByRole('button', { name: '详情 admin' }));

    expect(await screen.findByText('admin@example.com')).toBeInTheDocument();
    expect(within(screen.getByRole('dialog')).queryByRole('combobox')).not.toBeInTheDocument();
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

    await waitFor(() => expect(listMock).toHaveBeenCalledWith(2, 20));
  });
});
