import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import Health from '../Health';

const details = vi.fn();
const check = vi.fn();
const verifyChain = vi.fn();
const auditList = vi.fn();
const purgeMock = vi.fn();
const metricsMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    healthApi: {
      details: () => details(),
      check: () => check(),
    },
    auditApi: {
      list: (...a: unknown[]) => auditList(...a),
      verifyChain: (...a: unknown[]) => verifyChain(...a),
      purge: (...a: unknown[]) => purgeMock(...a),
    },
    opsApi: {
      metrics: () => metricsMock(),
    },
    tokenStore: {
      ...actual.tokenStore,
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
    verifyChain.mockReset();
    auditList.mockReset();
    purgeMock.mockReset();
    metricsMock.mockReset();
    localStorage.clear();
    verifyChain.mockResolvedValue({ valid: true, checked: 0, broken_at: '', reason: '' });
    auditList.mockResolvedValue({ total: 0, page: 1, page_size: 10, items: [] });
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

  it('审计链面板默认只展示操作提示，不自动重放', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });

    renderHealth();

    expect(await screen.findByText('审计哈希链')).toBeInTheDocument();
    expect(
      screen.getByText('点击「校验完整性」重放审计日志的哈希链，检测历史记录是否被篡改。'),
    ).toBeInTheDocument();
    expect(verifyChain).not.toHaveBeenCalled();
    expect(auditList).not.toHaveBeenCalled();
  });

  it('点击校验完整性展示未发现篡改与最近审计记录', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    verifyChain.mockResolvedValue({ valid: true, checked: 12, broken_at: '', reason: '' });
    auditList.mockResolvedValue({
      total: 1,
      page: 1,
      page_size: 10,
      items: [
        {
          id: 'l1',
          actor_id: 'u1',
          actor_name: 'root',
          actor_role: 'admin',
          action: 'agent start',
          target_type: 'agent',
          target_id: 'a1',
          detail: null,
          created_at: '2026-12-01T10:00:00Z',
        },
      ],
    });

    renderHealth();
    await screen.findByText('审计哈希链');

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /校验完整性/ }));

    expect(await screen.findByText('未发现篡改')).toBeInTheDocument();
    // 校验行数在统计卡片与明细里各出现一次，按“至少一处”断言
    expect(screen.getAllByText('12').length).toBeGreaterThan(0);
    expect(verifyChain).toHaveBeenCalledTimes(1);
    expect(auditList).toHaveBeenCalledWith({ page: 1, page_size: 10 });
    expect(await screen.findByText('agent start')).toBeInTheDocument();
    expect(screen.getByText('root')).toBeInTheDocument();
  });

  it('发现断裂时展示断裂位置、原因与链外存量行数', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    verifyChain.mockResolvedValue({
      valid: false,
      checked: 3,
      broken_at: 'l9',
      reason: 'hash mismatch',
      orphans: 2,
    });

    renderHealth();
    await screen.findByText('审计哈希链');

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /校验完整性/ }));

    expect(await screen.findByText('发现断裂')).toBeInTheDocument();
    expect(screen.getByText('l9')).toBeInTheDocument();
    expect(screen.getByText(/hash mismatch/)).toBeInTheDocument();
    expect(screen.getByText(/另有 2 条历史盖章行不在主链/)).toBeInTheDocument();
  });

  it('无 audit:read 权限时提示权限边界而不是报故障', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    verifyChain.mockRejectedValue({ response: { status: 403, data: { detail: 'forbidden' } } });
    auditList.mockRejectedValue({ response: { status: 403, data: { detail: 'forbidden' } } });

    renderHealth();
    await screen.findByText('审计哈希链');

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /校验完整性/ }));

    expect(
      await screen.findByText('当前账号没有 audit:read 权限，无法校验审计链'),
    ).toBeInTheDocument();
    expect(screen.queryByText('未发现篡改')).not.toBeInTheDocument();
  });

  it('校验失败时展示后端 detail，缺少信息时回退到兜底文案', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    verifyChain.mockRejectedValueOnce({ response: { data: { detail: '审计库不可用' } } });
    auditList.mockRejectedValueOnce({ response: { data: { detail: '审计库不可用' } } });

    renderHealth();
    await screen.findByText('审计哈希链');

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /校验完整性/ }));
    expect(await screen.findByText('审计库不可用')).toBeInTheDocument();

    verifyChain.mockRejectedValueOnce({});
    auditList.mockRejectedValueOnce({});
    await user.click(screen.getByRole('button', { name: /校验完整性/ }));
    expect(await screen.findByText('校验失败')).toBeInTheDocument();
  });

  it('管理员可查看运行指标与跨档隔离结论', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    metricsMock.mockResolvedValue({
      generated_at: '2026-12-01T10:00:00Z',
      tasks_by_profile: {
        flash: { total: 4, by_status: { completed: 3, failed: 1 }, success_rate: 0.75 },
      },
      outbox: {
        by_status: { published: 5 },
        publish_latency: { samples: 5, avg_seconds: 0.2, max_seconds: 0.8 },
      },
      idempotency_records: 7,
      cross_profile_violations: 0,
      neo4j_sync: { at: '2026-12-01T09:59:00Z', lag_seconds: 12 },
      swallowed_exceptions: { worker: 2 },
    });

    renderHealth();

    expect(await screen.findByText('运行指标（/ops/metrics）')).toBeInTheDocument();
    expect(await screen.findByText('75.0%')).toBeInTheDocument();
    expect(screen.getByText('12s 前')).toBeInTheDocument();
    expect(metricsMock).toHaveBeenCalledTimes(1);
  });

  it('管理员可按保留期清理审计日志并刷新列表', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    metricsMock.mockResolvedValue({
      generated_at: '2026-12-01T10:00:00Z',
      tasks_by_profile: {},
      outbox: {
        by_status: {},
        publish_latency: { samples: 0, avg_seconds: null, max_seconds: null },
      },
      idempotency_records: 0,
      cross_profile_violations: 0,
      neo4j_sync: null,
      swallowed_exceptions: {},
    });
    purgeMock.mockResolvedValue({ deleted: 3, anchor: 'hash-1' });
    auditList.mockResolvedValue({ total: 0, page: 1, page_size: 10, items: [] });

    renderHealth();
    await screen.findByText('审计哈希链');

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /清理过期日志/ }));
    await user.click(await screen.findByRole('button', { name: /确认清理/ }));

    await waitFor(() => expect(purgeMock).toHaveBeenCalledWith(180));
    expect(await screen.findByText('已清理 3 条 180 天前的审计日志')).toBeInTheDocument();
    expect(auditList).toHaveBeenCalled();
  });

  it('可按动作筛选审计日志并展示服务端总数', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    auditList.mockResolvedValue({ total: 25, page: 1, page_size: 10, items: [] });

    renderHealth();
    await screen.findByText('审计哈希链');

    // 无 audit:purge 权限时不显示清理入口
    expect(screen.queryByRole('button', { name: /清理过期日志/ })).not.toBeInTheDocument();

    const user = userEvent.setup();
    await user.type(screen.getByLabelText('按动作筛选'), 'agent.start');
    await user.click(screen.getByRole('button', { name: /^查\s*询$/ }));

    await waitFor(() =>
      expect(auditList).toHaveBeenCalledWith({
        page: 1,
        page_size: 10,
        action: 'agent.start',
      }),
    );
    expect(await screen.findByText('共 25 条')).toBeInTheDocument();

    // 服务端分页：翻到第 2 页时带上当前筛选重新请求
    await user.click(screen.getByTitle('2'));
    await waitFor(() =>
      expect(auditList).toHaveBeenLastCalledWith({
        page: 2,
        page_size: 10,
        action: 'agent.start',
      }),
    );
  });

  it('持有 audit:purge 权限的自定义角色可见清理入口', async () => {
    localStorage.setItem(
      'iacp_user',
      JSON.stringify({ username: 'aud', role: 'auditor', permissions: ['audit:purge'] }),
    );
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });

    renderHealth();
    await screen.findByText('审计哈希链');

    expect(screen.getByRole('button', { name: /清理过期日志/ })).toBeInTheDocument();
  });

  it('持有 audit:read 权限时首屏自动加载审计日志', async () => {
    localStorage.setItem(
      'iacp_user',
      JSON.stringify({ username: 'ops', role: 'ops_admin', permissions: ['audit:read'] }),
    );
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    auditList.mockResolvedValue({
      total: 1,
      page: 1,
      page_size: 10,
      items: [
        {
          id: 'l1',
          actor_id: 'u1',
          actor_name: 'root',
          actor_role: 'admin',
          action: 'agent.start',
          target_type: 'agent',
          target_id: 'a1',
          status_code: 500,
          ip: '10.0.0.8',
          detail: { reason: 'boom' },
          created_at: '2026-12-01T10:00:00Z',
        },
      ],
    });

    renderHealth();

    expect(await screen.findByText('agent.start')).toBeInTheDocument();
    expect(auditList).toHaveBeenCalledWith({ page: 1, page_size: 10 });
  });

  it('审计日志详情展示状态码、来源 IP 与请求明细', async () => {
    localStorage.setItem(
      'iacp_user',
      JSON.stringify({ username: 'ops', role: 'ops_admin', permissions: ['audit:read'] }),
    );
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    auditList.mockResolvedValue({
      total: 1,
      page: 1,
      page_size: 10,
      items: [
        {
          id: 'l1',
          actor_id: 'u1',
          actor_name: 'root',
          actor_role: 'admin',
          action: 'agent.start',
          target_type: 'agent',
          target_id: 'a1',
          status_code: 500,
          ip: '10.0.0.8',
          detail: { reason: 'boom' },
          created_at: '2026-12-01T10:00:00Z',
        },
      ],
    });

    renderHealth();
    await screen.findByText('agent.start');

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /详\s*情/ }));

    expect(await screen.findByText('审计日志详情')).toBeInTheDocument();
    expect(screen.getByText('500')).toBeInTheDocument();
    expect(screen.getByText('10.0.0.8')).toBeInTheDocument();
    expect(screen.getByText(/"reason": "boom"/)).toBeInTheDocument();
  });

  it('可按指定范围重放审计链', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });

    renderHealth();
    await screen.findByText('审计哈希链');

    const user = userEvent.setup();
    const limitInput = screen.getByLabelText('审计链校验范围');
    await user.clear(limitInput);
    await user.type(limitInput, '2000');
    await user.click(screen.getByRole('button', { name: /校验完整性/ }));

    await waitFor(() => expect(verifyChain).toHaveBeenCalledWith(2000));
    expect(await screen.findByText('2000')).toBeInTheDocument();
  });

  it('筛选条件可重置，详情抽屉可关闭', async () => {
    localStorage.setItem(
      'iacp_user',
      JSON.stringify({ username: 'ops', role: 'ops_admin', permissions: ['audit:read'] }),
    );
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    auditList.mockResolvedValue({
      total: 1,
      page: 1,
      page_size: 10,
      items: [
        {
          id: 'l1',
          actor_id: 'u1',
          actor_name: 'root',
          action: 'agent.start',
          target_type: 'agent',
          target_id: 'a1',
          created_at: '2026-12-01T10:00:00Z',
        },
      ],
    });

    renderHealth();
    await screen.findByText('agent.start');

    const user = userEvent.setup();
    await user.type(screen.getByLabelText('按对象类型筛选'), 'agent');
    await user.type(screen.getByLabelText('按操作者筛选'), 'u1');
    await user.click(screen.getByRole('button', { name: /重\s*置/ }));

    await waitFor(() => expect(auditList).toHaveBeenLastCalledWith({ page: 1, page_size: 10 }));

    await user.click(screen.getByRole('button', { name: /详\s*情/ }));
    await screen.findByText('审计日志详情');
    await user.click(screen.getByRole('button', { name: /close/i }));
    await waitFor(() => expect(screen.queryByText('审计日志详情')).not.toBeVisible());
  });

  it('校验失败时逐层解析数组 detail，缺字段回退到兜底文案', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });

    renderHealth();
    await screen.findByText('审计哈希链');

    const user = userEvent.setup();
    // FastAPI 422：数组 detail 带字段定位与提示
    verifyChain.mockRejectedValueOnce({
      response: { data: { detail: [{ msg: '范围超出上限', loc: ['body', 'limit'] }] } },
    });
    await user.click(screen.getByRole('button', { name: /校验完整性/ }));
    expect(await screen.findByText('limit: 范围超出上限')).toBeInTheDocument();

    // 空数组：长度判空后回退
    verifyChain.mockRejectedValueOnce({ response: { data: { detail: [] } } });
    await user.click(screen.getByRole('button', { name: /校验完整性/ }));
    expect(await screen.findByText('校验失败')).toBeInTheDocument();

    // 数组元素缺 msg：继续回退
    verifyChain.mockRejectedValueOnce({ response: { data: { detail: [{ loc: ['body'] }] } } });
    await user.click(screen.getByRole('button', { name: /校验完整性/ }));
    expect(await screen.findByText('校验失败')).toBeInTheDocument();
  });

  it('运行指标接口 403 时提示管理员权限边界', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    metricsMock.mockRejectedValue({ response: { status: 403 } });

    renderHealth();

    expect(await screen.findByText('当前账号没有管理员权限，无法查看运行指标')).toBeInTheDocument();
  });

  it('运行指标读取失败时展示后端原因', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    metricsMock.mockRejectedValue({ response: { data: { detail: '指标服务不可用' } } });

    renderHealth();

    expect(await screen.findByText('指标服务不可用')).toBeInTheDocument();
  });

  it('运行指标缺省字段时用兜底值与占位展示', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    metricsMock.mockResolvedValue({
      tasks_by_profile: { flash: { total: 2, success_rate: 0.95 } },
      outbox: { by_status: {}, publish_latency: { samples: 2 } },
      idempotency_records: 0,
      cross_profile_violations: 3,
    });

    renderHealth();

    // 成功率高于 0.9 用成功标签，by_status 缺失时已完成/失败补 0
    expect(await screen.findByText('95.0%')).toBeInTheDocument();
    expect(screen.getAllByText('0').length).toBeGreaterThanOrEqual(2);
    // 延迟均值/峰值缺失用占位
    expect(screen.getByText('-s / -s（2 样本）')).toBeInTheDocument();
    // 隔离违规大于 0 用错误标签
    expect(screen.getByText('3')).toBeInTheDocument();
    expect(screen.getAllByText('-').length).toBeGreaterThanOrEqual(1);
  });

  it('后端返回未知图投影取值时回退到未知说明', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'mystery',
    });

    renderHealth();

    expect(await screen.findByText('图投影：未知')).toBeInTheDocument();
    expect(screen.getByText('后端未返回图投影状态')).toBeInTheDocument();
    // 检查历史里的图投影同样回退到未知
    expect(screen.getByText(/图:\s*未知/)).toBeInTheDocument();
  });

  it('存储缺少后端名且数据库状态缺失时显示占位', async () => {
    details.mockResolvedValue({ status: 'ok', graph: 'managed', storage: {} });

    renderHealth();

    expect(await screen.findByText('图投影：托管实例')).toBeInTheDocument();
    expect(screen.getByText('unknown')).toBeInTheDocument();
    expect(screen.getAllByText('未提供').length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText('异常')).toBeInTheDocument();
  });

  it('审计日志缺少时间/操作者/对象时表格与详情均显示占位', async () => {
    localStorage.setItem(
      'iacp_user',
      JSON.stringify({ username: 'ops', role: 'ops_admin', permissions: ['audit:read'] }),
    );
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    auditList.mockResolvedValue({ items: [{ id: 'l2', action: 'agent.start' }] });

    renderHealth();
    await screen.findByText('agent.start');

    // total/page/page_size 缺省时按 items 长度、入参回填
    expect(screen.getByText('共 1 条')).toBeInTheDocument();
    expect(screen.getAllByText('-').length).toBeGreaterThanOrEqual(3);

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /详\s*情/ }));

    expect(await screen.findByText('该条日志没有附加明细')).toBeInTheDocument();
    expect(screen.getAllByText('-').length).toBeGreaterThanOrEqual(3);
  });

  it('审计日志接口返回空对象时表格显示暂无审计日志', async () => {
    localStorage.setItem(
      'iacp_user',
      JSON.stringify({ username: 'ops', role: 'ops_admin', permissions: ['audit:read'] }),
    );
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    auditList.mockResolvedValue({});

    renderHealth();

    expect(await screen.findByText('暂无审计日志')).toBeInTheDocument();
  });

  it('按对象类型与操作者筛选，空筛选只带基础分页参数', async () => {
    localStorage.setItem(
      'iacp_user',
      JSON.stringify({ username: 'ops', role: 'ops_admin', permissions: ['audit:read'] }),
    );
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    auditList.mockResolvedValue({ total: 0, page: 1, page_size: 10, items: [] });

    renderHealth();
    await screen.findByText('审计哈希链');

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /^查\s*询$/ }));
    await waitFor(() => expect(auditList).toHaveBeenLastCalledWith({ page: 1, page_size: 10 }));

    await user.type(screen.getByLabelText('按对象类型筛选'), 'agent');
    await user.type(screen.getByLabelText('按操作者筛选'), 'u1');
    await user.click(screen.getByRole('button', { name: /^查\s*询$/ }));

    await waitFor(() =>
      expect(auditList).toHaveBeenLastCalledWith({
        page: 1,
        page_size: 10,
        target_type: 'agent',
        actor_id: 'u1',
      }),
    );
  });

  it('审计日志读取失败（非 403）时展示后端原因', async () => {
    localStorage.setItem(
      'iacp_user',
      JSON.stringify({ username: 'ops', role: 'ops_admin', permissions: ['audit:read'] }),
    );
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    auditList.mockRejectedValue({ response: { data: { detail: '审计库不可用' } } });

    renderHealth();

    expect(await screen.findByText('审计库不可用')).toBeInTheDocument();
  });

  it('清理审计日志返回缺少 deleted 时按 0 条提示', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    purgeMock.mockResolvedValue({});

    renderHealth();
    await screen.findByText('审计哈希链');

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /清理过期日志/ }));
    await user.click(await screen.findByRole('button', { name: /确认清理/ }));

    expect(await screen.findByText('已清理 0 条 180 天前的审计日志')).toBeInTheDocument();
  });

  it('清理审计日志失败时提示后端原因', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    purgeMock.mockRejectedValue({ response: { data: { detail: '清理任务被拒绝' } } });

    renderHealth();
    await screen.findByText('审计哈希链');

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /清理过期日志/ }));
    await user.click(await screen.findByRole('button', { name: /确认清理/ }));

    expect(await screen.findByText('清理任务被拒绝')).toBeInTheDocument();
  });

  it('审计明细为字符串时原样展示，正常状态码用成功标签', async () => {
    localStorage.setItem(
      'iacp_user',
      JSON.stringify({ username: 'ops', role: 'ops_admin', permissions: ['audit:read'] }),
    );
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    auditList.mockResolvedValue({
      total: 1,
      page: 1,
      page_size: 10,
      items: [
        {
          id: 'l3',
          actor_id: 'u9',
          action: 'auth.login',
          target_type: 'user',
          target_id: 'u9',
          status_code: 200,
          ip: '1.2.3.4',
          detail: 'plain detail',
          created_at: '2026-12-01T10:00:00Z',
        },
      ],
    });

    renderHealth();
    await screen.findByText('auth.login');

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /详\s*情/ }));

    expect(await screen.findByText('plain detail')).toBeInTheDocument();
    expect(screen.getByText('200')).toBeInTheDocument();
    expect(screen.getByText('1.2.3.4')).toBeInTheDocument();
  });

  it('422 detail 缺少 loc 数组时只展示提示文案', async () => {
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    verifyChain.mockRejectedValueOnce({
      response: { data: { detail: [{ msg: '校验范围不合法', loc: 'body' }] } },
    });

    renderHealth();
    await screen.findByText('审计哈希链');

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /校验完整性/ }));

    expect(await screen.findByText('校验范围不合法')).toBeInTheDocument();
  });

  it('审计日志接口 403 时提示 audit:read 权限边界', async () => {
    localStorage.setItem(
      'iacp_user',
      JSON.stringify({ username: 'ops', role: 'ops_admin', permissions: ['audit:read'] }),
    );
    details.mockResolvedValue({
      status: 'ok',
      database: 'connected',
      redis: 'connected',
      graph: 'disabled',
    });
    auditList.mockRejectedValue({ response: { status: 403 } });

    renderHealth();

    expect(
      await screen.findByText('当前账号没有 audit:read 权限，无法查看审计日志'),
    ).toBeInTheDocument();
  });

  it('后端未返回图投影字段时按未知状态展示', async () => {
    details.mockResolvedValue({ status: 'ok', database: 'connected', redis: 'connected' });

    renderHealth();

    expect(await screen.findByText('图投影：未知')).toBeInTheDocument();
    expect(screen.getByText(/图:\s*未知/)).toBeInTheDocument();
  });
});
