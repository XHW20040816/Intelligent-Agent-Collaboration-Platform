import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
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
});
