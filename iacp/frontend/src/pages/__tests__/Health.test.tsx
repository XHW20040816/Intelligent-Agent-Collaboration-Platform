import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import Health from '../Health';

const details = vi.fn();
const check = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    healthApi: {
      details: () => details(),
      check: () => check(),
    },
  };
});

function renderHealth() {
  return render(
    <AntApp>
      <Health />
    </AntApp>,
  );
}

describe('系统健康页', () => {
  beforeEach(() => {
    details.mockReset();
    check.mockReset();
  });

  it('展示数据库/Redis/存储与关闭态的图投影', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
      storage: { backend: 'local', ok: true },
    });

    renderHealth();

    expect(await screen.findByText('图投影：已关闭')).toBeInTheDocument();
    expect(screen.getByText('可写')).toBeInTheDocument();
    expect(screen.getByText('local')).toBeInTheDocument();
    expect(screen.getAllByText('connected')).toHaveLength(2);
  });

  it('托管图投影显示为托管实例，并标注不参与就绪判定的关闭态说明', async () => {
    details.mockResolvedValue({
      status: 'degraded',
      database: 'connected',
      redis: 'disconnected',
      graph: 'managed',
      storage: { backend: 'oss', ok: false },
    });

    renderHealth();

    expect(await screen.findByText('图投影：托管实例')).toBeInTheDocument();
    expect(screen.getByText('降级')).toBeInTheDocument();
    expect(screen.getByText('disconnected')).toBeInTheDocument();
    // Redis 卡片与存储标签各有一个“异常”
    expect(screen.getAllByText('异常').length).toBeGreaterThanOrEqual(1);
  });

  it('明细接口不可用时退回公开探活，仍能看到整体状态', async () => {
    details.mockRejectedValue(new Error('401'));
    check.mockResolvedValue({ status: 'ok', graph: 'in-cluster' });

    renderHealth();

    expect(await screen.findByText('图投影：集群内投影')).toBeInTheDocument();
    // 公开探活没有 DB/Redis 明细，展示为"未提供"
    expect(screen.getAllByText('未提供').length).toBeGreaterThanOrEqual(1);
  });

  it('两者的接口都失败时展示检查失败', async () => {
    details.mockRejectedValue(new Error('down'));
    check.mockRejectedValue(new Error('down'));

    renderHealth();

    expect(await screen.findByText('error')).toBeInTheDocument();
    expect(screen.getAllByText('检查失败').length).toBeGreaterThanOrEqual(1);
  });

  it('展示执行并发闸门与排队数量', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
      storage: { backend: 'local', ok: true },
      concurrency: {
        tasks: { limit: 8, in_flight: 2, waiting: 3, peak: 5, admitted: 12, rejected: 1 },
        subtasks: { limit: 32, in_flight: 7, waiting: 0, peak: 9 },
        evidence: { limit: 4, in_flight: 0, waiting: 0, peak: 0 },
      },
    });

    renderHealth();

    expect(await screen.findByText('执行并发闸门')).toBeInTheDocument();
    expect(screen.getByText(/有 3 个任务在排队/)).toBeInTheDocument();
    expect(screen.getByText('12 / 1')).toBeInTheDocument();
  });

  it('无排队时并发卡片不显示排队提示', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
      concurrency: {
        tasks: { limit: 8, in_flight: 1, waiting: 0, peak: 5 },
        subtasks: { limit: 32, in_flight: 2, waiting: 0, peak: 5 },
        evidence: { limit: 4, in_flight: 0, waiting: 0, peak: 0 },
      },
    });

    renderHealth();

    expect(await screen.findByText('无排队')).toBeInTheDocument();
    // admitted/rejected 缺省时补 0
    expect(screen.getByText('0 / 0')).toBeInTheDocument();
  });

  it('点击刷新会重新拉取明细', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
      storage: { backend: 'local', ok: true },
    });

    renderHealth();
    await screen.findByText('图投影：已关闭');

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /刷\s*新/ }));
    await waitFor(() => expect(details).toHaveBeenCalledTimes(2));
    // 检查历史会累积一条记录
    expect(screen.getAllByText(/API: ok/).length).toBeGreaterThanOrEqual(1);
  });
});
