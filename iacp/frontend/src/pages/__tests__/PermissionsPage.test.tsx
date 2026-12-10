import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import PermissionsPage from '../PermissionsPage';
import { I18nProvider } from '../../i18n';

const listPointsMock = vi.fn();
const listRulesMock = vi.fn();
const upsertPointMock = vi.fn();
const deletePointMock = vi.fn();
const upsertRuleMock = vi.fn();
const deleteRuleMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    permissionAdminApi: {
      listPoints: (...a: unknown[]) => listPointsMock(...a),
      listPathRules: (...a: unknown[]) => listRulesMock(...a),
      upsertPoint: (...a: unknown[]) => upsertPointMock(...a),
      deletePoint: (...a: unknown[]) => deletePointMock(...a),
      upsertPathRule: (...a: unknown[]) => upsertRuleMock(...a),
      deletePathRule: (...a: unknown[]) => deleteRuleMock(...a),
    },
  };
});

function renderPage() {
  return render(
    <I18nProvider>
      <AntApp>
        <PermissionsPage />
      </AntApp>
    </I18nProvider>,
  );
}

const httpError = (detail: string) => ({ response: { data: { detail } } });

describe('权限管理页', () => {
  beforeEach(() => {
    listPointsMock.mockReset();
    listRulesMock.mockReset();
    upsertPointMock.mockReset();
    deletePointMock.mockReset();
    upsertRuleMock.mockReset();
    deleteRuleMock.mockReset();
    listPointsMock.mockResolvedValue({
      items: [
        { key: 'report:read', label: '读报表', resource: 'report' },
        { key: 'report:write', label: '写报表', resource: '' },
      ],
    });
    listRulesMock.mockResolvedValue({
      items: [
        {
          id: 'r1',
          prefix: '/api/v1/reports',
          method_scope: 'GET',
          permission: 'report:read',
          enabled: true,
        },
        {
          id: 'r2',
          prefix: '/api/v1/open',
          method_scope: 'ALL',
          permission: '',
          enabled: false,
        },
      ],
    });
    upsertPointMock.mockResolvedValue({ key: 'k', label: 'l', resource: '' });
    upsertRuleMock.mockResolvedValue({});
    deletePointMock.mockResolvedValue({});
    deleteRuleMock.mockResolvedValue({});
  });

  it('加载并展示权限点与路径规则（含资源/权限为空的分支）', async () => {
    renderPage();
    expect((await screen.findAllByText('report:read')).length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText('读报表')).toBeInTheDocument();
    expect(screen.getByText('report')).toBeInTheDocument();
    expect(screen.getByText('/api/v1/reports')).toBeInTheDocument();
    expect(screen.getByText('/api/v1/open')).toBeInTheDocument();
    expect(screen.getByText('登录即可')).toBeInTheDocument();
    expect(screen.getByText('是')).toBeInTheDocument();
    expect(screen.getByText('否')).toBeInTheDocument();
  });

  it('加载失败时展示后端 detail', async () => {
    listPointsMock.mockRejectedValueOnce(httpError('权限服务不可用'));
    renderPage();
    expect(await screen.findByText('权限服务不可用')).toBeInTheDocument();
  });

  it('加载失败且无 detail 时回退到通用文案', async () => {
    listPointsMock.mockRejectedValueOnce(new Error('network'));
    renderPage();
    expect(await screen.findByText('加载失败')).toBeInTheDocument();
  });

  it('新增权限点：填写后提交成功并重新加载', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('/api/v1/reports');
    await user.click(screen.getByRole('button', { name: /新增权限点/ }));
    await user.type(screen.getByLabelText('权限标识'), 'report:read');
    await user.type(screen.getByLabelText('名称'), '读报表');
    await user.type(screen.getByLabelText('资源域'), 'report');
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    await waitFor(() =>
      expect(upsertPointMock).toHaveBeenCalledWith('report:read', '读报表', 'report'),
    );
    expect(await screen.findByText('已保存，规则变更实时生效')).toBeInTheDocument();
    await waitFor(() => expect(listPointsMock.mock.calls.length).toBeGreaterThan(1));
  });

  it('新增权限点提交失败：展示 detail 与通用文案', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('/api/v1/reports');
    upsertPointMock.mockRejectedValueOnce(httpError('权限标识重复'));
    await user.click(screen.getByRole('button', { name: /新增权限点/ }));
    await user.type(screen.getByLabelText('权限标识'), 'dup:key');
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('权限标识重复')).toBeInTheDocument();

    upsertPointMock.mockRejectedValueOnce({});
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('保存失败')).toBeInTheDocument();
  });

  it('新增规则：默认方法范围与启用值提交成功', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('/api/v1/reports');
    await user.click(screen.getByRole('button', { name: /新增规则/ }));
    await user.type(screen.getByLabelText('路径前缀'), '/api/v1/reports');
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    await waitFor(() =>
      expect(upsertRuleMock).toHaveBeenCalledWith({
        prefix: '/api/v1/reports',
        method_scope: 'ALL',
        permission: '',
        enabled: true,
      }),
    );
    expect(await screen.findByText('已保存，规则变更实时生效')).toBeInTheDocument();
  });

  it('新增规则：关闭启用开关后以 enabled=false 提交', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('/api/v1/reports');
    await user.click(screen.getByRole('button', { name: /新增规则/ }));
    await user.type(screen.getByLabelText('路径前缀'), '/api/v1/off');
    await user.click(screen.getByRole('switch'));
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    await waitFor(() =>
      expect(upsertRuleMock).toHaveBeenCalledWith({
        prefix: '/api/v1/off',
        method_scope: 'ALL',
        permission: '',
        enabled: false,
      }),
    );
  });

  it('新增规则提交失败：展示 detail 与通用文案', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('/api/v1/reports');
    upsertRuleMock.mockRejectedValueOnce(httpError('前缀冲突'));
    await user.click(screen.getByRole('button', { name: /新增规则/ }));
    await user.type(screen.getByLabelText('路径前缀'), '/api/v1/x');
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('前缀冲突')).toBeInTheDocument();

    upsertRuleMock.mockRejectedValueOnce({});
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('保存失败')).toBeInTheDocument();
  });

  it('两个弹窗的取消按钮都能关闭弹窗且不提交', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('/api/v1/reports');
    await user.click(screen.getByRole('button', { name: /新增权限点/ }));
    const pointDialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    expect(within(pointDialog).getByLabelText('权限标识')).toBeInTheDocument();
    await user.click(within(pointDialog).getByRole('button', { name: /取\s*消/ }));
    await waitFor(() => expect(upsertPointMock).not.toHaveBeenCalled());

    await user.click(screen.getByRole('button', { name: /新增规则/ }));
    const ruleDialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    expect(within(ruleDialog).getByLabelText('路径前缀')).toBeInTheDocument();
    await user.click(within(ruleDialog).getByRole('button', { name: /取\s*消/ }));
    expect(upsertRuleMock).not.toHaveBeenCalled();
  });

  it('删除权限点成功与失败', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('/api/v1/reports');
    const pointRow = screen.getByText('读报表').closest('tr') as HTMLElement;
    await user.click(within(pointRow).getByRole('button', { name: /删\s*除/ }));
    await user.click(await screen.findByText('OK'));
    await waitFor(() => expect(deletePointMock).toHaveBeenCalledWith('report:read'));
    expect(await screen.findByText('已删除')).toBeInTheDocument();

    deletePointMock.mockRejectedValueOnce(new Error('boom'));
    const rowAgain = screen.getByText('读报表').closest('tr') as HTMLElement;
    await user.click(within(rowAgain).getByRole('button', { name: /删\s*除/ }));
    await user.click(await screen.findByText('OK'));
    expect(await screen.findByText('删除失败')).toBeInTheDocument();
  });

  it('删除路径规则成功与失败', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('/api/v1/reports');
    const ruleRow = screen.getByText('/api/v1/reports').closest('tr') as HTMLElement;
    await user.click(within(ruleRow).getByRole('button', { name: /删\s*除/ }));
    await user.click(await screen.findByText('OK'));
    await waitFor(() => expect(deleteRuleMock).toHaveBeenCalledWith('r1'));
    expect(await screen.findByText('已删除')).toBeInTheDocument();

    deleteRuleMock.mockRejectedValueOnce(new Error('boom'));
    const rowAgain = screen.getByText('/api/v1/reports').closest('tr') as HTMLElement;
    await user.click(within(rowAgain).getByRole('button', { name: /删\s*除/ }));
    await user.click(await screen.findByText('OK'));
    expect(await screen.findByText('删除失败')).toBeInTheDocument();
  });

  it('刷新按钮重新拉取数据', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('/api/v1/reports');
    const before = listPointsMock.mock.calls.length;
    await user.click(screen.getByRole('button', { name: '刷新' }));
    await waitFor(() => expect(listPointsMock.mock.calls.length).toBe(before + 1));
  });
});
