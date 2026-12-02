import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import Users from '../Users';
import { I18nProvider } from '../../i18n';

const listMock = vi.fn();
const updateStatusMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    userApi: {
      list: (...args: unknown[]) => listMock(...args),
      get: vi.fn(),
      updateStatus: (...args: unknown[]) => updateStatusMock(...args),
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
        {
          id: 'u2',
          username: 'bob',
          nickname: '鲍勃',
          role: 'user',
          status: 'active',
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
});
