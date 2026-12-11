import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within, fireEvent } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import Ops from '../Ops';

const healthMock = vi.fn();
const trashListMock = vi.fn();
const trashObjectMock = vi.fn();
const restoreMock = vi.fn();
const purgeMock = vi.fn();
const lifecycleMock = vi.fn();
const conflictsMock = vi.fn();
const resolveMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    storageAdminApi: {
      ...actual.storageAdminApi,
      health: (...a: unknown[]) => healthMock(...a),
      trash: (...a: unknown[]) => trashListMock(...a),
      trashObject: (...a: unknown[]) => trashObjectMock(...a),
      restore: (...a: unknown[]) => restoreMock(...a),
      purge: (...a: unknown[]) => purgeMock(...a),
      lifecycle: (...a: unknown[]) => lifecycleMock(...a),
    },
    conflictApi: {
      ...actual.conflictApi,
      list: (...a: unknown[]) => conflictsMock(...a),
      resolve: (...a: unknown[]) => resolveMock(...a),
    },
  };
});

function renderOps() {
  return render(
    <AntApp>
      <Ops />
    </AntApp>,
  );
}

describe('运维中心页', () => {
  beforeEach(() => {
    localStorage.clear();
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    [
      healthMock,
      trashListMock,
      trashObjectMock,
      restoreMock,
      purgeMock,
      lifecycleMock,
      conflictsMock,
      resolveMock,
    ].forEach((mock) => mock.mockReset());

    healthMock.mockResolvedValue({ backend: 'oss', ok: true, bucket: 'iacp-assets' });
    trashListMock.mockResolvedValue({
      items: [
        {
          key: 'archive/task-1.zip',
          size: 2048,
          deleted_at: 1790000000,
          purge_at: 1790600000,
        },
      ],
    });
    trashObjectMock.mockResolvedValue({});
    restoreMock.mockResolvedValue({ key: 'archive/task-1.zip', restored: true });
    purgeMock.mockResolvedValue({ purged: ['archive/task-1.zip'] });
    lifecycleMock.mockResolvedValue({ ok: true, rule: 'trash/7d' });
    conflictsMock.mockResolvedValue({
      items: [
        {
          id: 'c1',
          task_id: 't1',
          agent_type: 'code_agent',
          path: 'src/a.ts',
          winner_agent_id: 'a1',
          other_agent_id: 'a2',
          resolution: null,
          status: 'pending',
          detail: { reason: 'hash changed' },
        },
      ],
      total: 1,
    });
    resolveMock.mockResolvedValue({ id: 'c1', resolution: 'loser', status: 'resolved' });
  });

  it('展示存储健康、回收站对象与竞速冲突', async () => {
    renderOps();

    expect(await screen.findByText('可写')).toBeInTheDocument();
    expect(await screen.findByText('iacp-assets')).toBeInTheDocument();
    expect(await screen.findByText('archive/task-1.zip')).toBeInTheDocument();
    expect(screen.getByText('2.0 KB')).toBeInTheDocument();
    expect(await screen.findByText('src/a.ts')).toBeInTheDocument();
    expect(healthMock).toHaveBeenCalledTimes(1);
    expect(trashListMock).toHaveBeenCalledTimes(1);
    expect(conflictsMock).toHaveBeenCalledWith('pending', 1, 10);
  });

  it('冲突列表按服务端分页，切换页码重新请求', async () => {
    conflictsMock.mockResolvedValue({ items: [], total: 25 });
    const user = userEvent.setup();
    renderOps();
    await screen.findByText('竞速冲突裁决');

    expect(await screen.findByText('共 25 条')).toBeInTheDocument();
    await user.click(screen.getByTitle('2'));

    await waitFor(() => expect(conflictsMock).toHaveBeenLastCalledWith('pending', 2, 10));
  });

  it('可移入回收站、恢复对象与清理过期对象', async () => {
    const user = userEvent.setup();
    renderOps();
    await screen.findByText('archive/task-1.zip');

    await user.type(screen.getByLabelText('要移入回收站的对象 key'), 'archive/old.zip');
    await user.click(screen.getByRole('button', { name: /移入回收站/ }));
    await waitFor(() => expect(trashObjectMock).toHaveBeenCalledWith('archive/old.zip'));

    await user.click(screen.getByRole('button', { name: /恢\s*复/ }));
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));
    await waitFor(() => expect(restoreMock).toHaveBeenCalledWith('archive/task-1.zip'));

    await user.click(screen.getByRole('button', { name: /清理过期对象/ }));
    await user.click(await screen.findByRole('button', { name: /确认清理/ }));
    await waitFor(() => expect(purgeMock).toHaveBeenCalledTimes(1));
    expect(await screen.findByText('已物理删除 1 个过期对象')).toBeInTheDocument();
  });

  it('可配置生命周期规则并裁决冲突', async () => {
    const user = userEvent.setup();
    renderOps();
    await screen.findByText('src/a.ts');

    await user.click(screen.getByRole('button', { name: /配置生命周期/ }));
    await waitFor(() => expect(lifecycleMock).toHaveBeenCalledWith(7));

    const row = screen.getByText('src/a.ts').closest('tr') as HTMLElement;
    await user.click(within(row).getByRole('combobox'));
    await user.click(await screen.findByText('改用另一候选'));
    await user.click(within(row).getByRole('button', { name: /裁\s*决/ }));
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));

    await waitFor(() => expect(resolveMock).toHaveBeenCalledWith('c1', 'loser'));
  });

  it('冲突详情抽屉展示双方候选与原始 detail', async () => {
    const user = userEvent.setup();
    renderOps();
    await screen.findByText('src/a.ts');

    const row = screen.getByText('src/a.ts').closest('tr') as HTMLElement;
    await user.click(within(row).getByRole('button', { name: /详\s*情/ }));

    expect(await screen.findByText('冲突 ID')).toBeInTheDocument();
    expect(screen.getByText('c1')).toBeInTheDocument();
    expect(screen.getByText(/"reason": "hash changed"/)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /close/i }));
    await waitFor(() => expect(screen.queryByText('冲突 ID')).not.toBeInTheDocument());
  });

  it('切换冲突状态后从第一页重新加载', async () => {
    const user = userEvent.setup();
    renderOps();
    await screen.findByText('src/a.ts');

    const selector = document.querySelector('.ant-select-selector') as HTMLElement;
    fireEvent.mouseDown(selector);
    await user.click(await screen.findByText('已裁决'));

    await waitFor(() => expect(conflictsMock).toHaveBeenLastCalledWith('resolved', 1, 10));
  });

  it('冲突接口无权限时展示提示且不崩溃', async () => {
    conflictsMock.mockRejectedValue({ response: { data: { detail: '无权限' } } });
    renderOps();

    expect(await screen.findByText('无权限')).toBeInTheDocument();
  });

  it('仅有 config:manage 的角色不显示冲突裁决卡片', async () => {
    localStorage.setItem(
      'iacp_user',
      JSON.stringify({ username: 'ops', role: 'ops_admin', permissions: ['config:manage'] }),
    );
    renderOps();
    await screen.findByText('运维中心');

    expect(screen.queryByText('竞速冲突裁决')).not.toBeInTheDocument();
    expect(conflictsMock).not.toHaveBeenCalled();
  });

  it('回收站对象的大小与时间兼容数字、ISO 字符串、空值与非法值', async () => {
    trashListMock.mockResolvedValue({
      items: [
        { key: 'archive/zero.zip', size: 0, deleted_at: null, purge_at: '2026-01-02T03:04:05' },
        { key: 'archive/big.zip', size: 3 * 1024 * 1024, deleted_at: '', purge_at: 'not-a-date' },
        { key: 'archive/mid.zip', size: 1536, deleted_at: 1790000000, purge_at: null },
        { key: 'archive/small.zip', size: 500 },
      ],
    });
    renderOps();

    expect(await screen.findByText('archive/zero.zip')).toBeInTheDocument();
    expect(screen.getByText('3.0 MB')).toBeInTheDocument();
    expect(screen.getByText('1.5 KB')).toBeInTheDocument();
    expect(screen.getByText('500 B')).toBeInTheDocument();
    expect(screen.getByText('2026-01-02 03:04')).toBeInTheDocument();
    expect(screen.getByText('not-a-date')).toBeInTheDocument();
    // 空值（null / undefined / 空串）统一渲染为占位符
    expect(screen.getAllByText('-').length).toBeGreaterThan(0);
  });

  it('后端缺省字段时健康信息回退占位，回收站与冲突列表展示空态', async () => {
    healthMock.mockResolvedValue({ writable: false });
    trashListMock.mockResolvedValue({});
    conflictsMock.mockResolvedValue({});
    renderOps();

    expect(await screen.findByText('不可写')).toBeInTheDocument();
    expect(await screen.findByText('回收站为空')).toBeInTheDocument();
    expect(await screen.findByText('暂无冲突记录')).toBeInTheDocument();
    // backend / bucket 缺省时分别回退 unknown 与 -
    expect(screen.getByText('unknown')).toBeInTheDocument();
    expect(screen.getAllByText('-').length).toBeGreaterThan(0);
  });

  it('存储健康检查失败时展示 422 数组 detail 并保留占位文案', async () => {
    healthMock.mockRejectedValue({
      response: { data: { detail: [{ msg: 'bucket 必填', loc: ['body', 'bucket'] }] } },
    });
    renderOps();

    expect(await screen.findByText('bucket: bucket 必填')).toBeInTheDocument();
    expect(screen.getByText('正在检查存储后端...')).toBeInTheDocument();
  });

  it('移入回收站：空白 key 提示，失败时展示后端 detail 或通用文案', async () => {
    const user = userEvent.setup();
    renderOps();
    await screen.findByText('archive/task-1.zip');

    await user.click(screen.getByRole('button', { name: /移入回收站/ }));
    expect(await screen.findByText('请输入要移入回收站的对象 key')).toBeInTheDocument();
    expect(trashObjectMock).not.toHaveBeenCalled();

    trashObjectMock.mockRejectedValueOnce({ response: { data: { detail: '对象不存在' } } });
    await user.type(screen.getByLabelText('要移入回收站的对象 key'), 'archive/missing.zip');
    await user.click(screen.getByRole('button', { name: /移入回收站/ }));
    expect(await screen.findByText('对象不存在')).toBeInTheDocument();

    trashObjectMock.mockRejectedValueOnce(new Error());
    await user.click(screen.getByRole('button', { name: /移入回收站/ }));
    expect(await screen.findByText('移入回收站失败')).toBeInTheDocument();
  });

  it('恢复失败与清理失败分别提示，清理结果缺少 purged 时按 0 展示', async () => {
    const user = userEvent.setup();
    restoreMock.mockRejectedValueOnce(new Error('恢复接口异常'));
    purgeMock.mockResolvedValueOnce({});
    purgeMock.mockRejectedValueOnce(new Error());
    renderOps();
    await screen.findByText('archive/task-1.zip');

    await user.click(screen.getByRole('button', { name: /恢\s*复/ }));
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('恢复接口异常')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /清理过期对象/ }));
    await user.click(await screen.findByRole('button', { name: /确认清理/ }));
    expect(await screen.findByText('已物理删除 0 个过期对象')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /清理过期对象/ }));
    await user.click(await screen.findByRole('button', { name: /确认清理/ }));
    expect(await screen.findByText('清理回收站失败')).toBeInTheDocument();
  });

  it('生命周期配置失败、缺少 rule 与接口异常时分别提示', async () => {
    const user = userEvent.setup();
    lifecycleMock
      .mockResolvedValueOnce({ ok: false, detail: '规则不支持' })
      .mockResolvedValueOnce({ ok: true })
      .mockRejectedValueOnce({ response: { data: { detail: [{ msg: '天数越界' }] } } });
    renderOps();
    await screen.findByText('可写');

    await user.click(screen.getByRole('button', { name: /配置生命周期/ }));
    expect(await screen.findByText('规则不支持')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /配置生命周期/ }));
    expect(await screen.findByText('生命周期规则已配置：trash/7d')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /配置生命周期/ }));
    expect(await screen.findByText('天数越界')).toBeInTheDocument();
  });

  it('已裁决冲突展示已处理，缺失智能体与 detail 时回退占位', async () => {
    conflictsMock.mockResolvedValue({
      items: [
        {
          id: 'c2',
          task_id: 't2',
          path: 'src/b.ts',
          status: 'resolved',
          resolution: 'winner',
          winner_agent_id: null,
          other_agent_id: null,
          detail: null,
        },
      ],
    });
    const user = userEvent.setup();
    renderOps();
    await screen.findByText('src/b.ts');

    expect(screen.getByText('已处理')).toBeInTheDocument();
    expect(screen.getByText('resolved')).toBeInTheDocument();
    expect(screen.getAllByText('-').length).toBeGreaterThan(0);
    // total 缺省时按当前页条数展示
    expect(screen.getByText('共 1 条')).toBeInTheDocument();

    const row = screen.getByText('src/b.ts').closest('tr') as HTMLElement;
    await user.click(within(row).getByRole('button', { name: /详\s*情/ }));

    expect(await screen.findByText('冲突详情')).toBeInTheDocument();
    expect(screen.getAllByText('t2').length).toBeGreaterThan(1);
    expect(screen.getAllByText('resolved').length).toBeGreaterThan(1);
    expect(screen.getByText('后端未提供额外排查信息')).toBeInTheDocument();
  });

  it('裁决默认按保留胜出提交，失败时展示后端 detail', async () => {
    resolveMock.mockRejectedValueOnce({ response: { data: { detail: '冲突已处理' } } });
    const user = userEvent.setup();
    renderOps();
    await screen.findByText('src/a.ts');

    const row = screen.getByText('src/a.ts').closest('tr') as HTMLElement;
    await user.click(within(row).getByRole('button', { name: /裁\s*决/ }));
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));

    await waitFor(() => expect(resolveMock).toHaveBeenCalledWith('c1', 'winner'));
    expect(await screen.findByText('冲突已处理')).toBeInTheDocument();
  });

  it('回收站读取失败与生命周期缺少 detail 时回退默认文案', async () => {
    trashListMock.mockRejectedValueOnce(new Error());
    lifecycleMock.mockResolvedValueOnce({ ok: false });
    const user = userEvent.setup();
    renderOps();

    expect(await screen.findByText('读取回收站失败')).toBeInTheDocument();
    expect(await screen.findByText('回收站为空')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /配置生命周期/ }));
    expect(await screen.findByText('生命周期规则配置失败')).toBeInTheDocument();
  });
});
