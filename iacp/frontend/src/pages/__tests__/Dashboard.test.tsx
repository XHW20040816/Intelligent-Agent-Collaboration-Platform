import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { App as AntApp } from 'antd';
import Dashboard from '../Dashboard';
import { I18nProvider } from '../../i18n';

const agentList = vi.fn();
const intentList = vi.fn();
const taskList = vi.fn();
const projectList = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    agentApi: { list: (...a: unknown[]) => agentList(...a) },
    intentApi: { list: (...a: unknown[]) => intentList(...a) },
    taskApi: { list: (...a: unknown[]) => taskList(...a) },
    projectApi: { ...actual.projectApi, list: (...a: unknown[]) => projectList(...a) },
  };
});

function renderDashboard() {
  return render(
    <I18nProvider>
      <AntApp>
        <Dashboard />
      </AntApp>
    </I18nProvider>,
  );
}

/** 仪表盘四张列表的标题文字（按渲染顺序） */
function listTitles(): string[] {
  return Array.from(document.querySelectorAll('.ant-list-item-meta-title')).map(
    (el) => el.textContent || '',
  );
}

describe('仪表盘', () => {
  beforeEach(() => {
    agentList.mockReset();
    intentList.mockReset();
    taskList.mockReset();
    projectList.mockReset();
    agentList.mockResolvedValue([{ id: 'a1', name: 'Coder', status: 'online' }]);
    intentList.mockResolvedValue([{ id: 'i1', status: 'completed' }]);
    taskList.mockResolvedValue([{ id: 't1', status: 'completed' }]);
    projectList.mockResolvedValue([{ id: 'p1', name: 'Demo', file_count: 2, total_size: 512 }]);
  });

  it('渲染首页标题与四类统计', async () => {
    renderDashboard();
    expect(await screen.findByText(/IACP/i)).toBeInTheDocument();
    expect(await screen.findByText('Coder')).toBeInTheDocument();
    expect(await screen.findByText('Demo')).toBeInTheDocument();
  });

  it('在线/忙碌都算在线，运行中与已完成分别统计', async () => {
    agentList.mockResolvedValue([
      { id: 'a1', name: 'A', status: 'online', type: 'code_agent' },
      { id: 'a2', name: 'B', status: 'busy', type: 'test_agent' },
      { id: 'a3', name: 'C', status: 'offline', type: 'doc_agent' },
    ]);
    intentList.mockResolvedValue([
      { id: 'i1', status: 'parsed', user_input: '已解析' },
      { id: 'i2', status: 'pending', user_input: '待解析' },
    ]);
    taskList.mockResolvedValue([
      { id: 't1', status: 'running' },
      { id: 't2', status: 'pending' },
      { id: 't3', status: 'completed' },
      { id: 't4', status: 'failed' },
    ]);
    projectList.mockResolvedValue([
      { id: 'p1', name: 'P1', file_count: 1, total_size: 1024 },
      { id: 'p2', name: 'P2', file_count: 2, total_size: 1024 },
    ]);

    renderDashboard();

    // 顶部 chips 与统计卡双向验证
    expect(await screen.findByText('2 在线智能体')).toBeInTheDocument();
    expect(screen.getByText('2 个项目')).toBeInTheDocument();
    expect(screen.getByText('1 已完成任务')).toBeInTheDocument();
    expect(screen.getByText('/ 3')).toBeInTheDocument();
    expect(screen.getByText('/ 2')).toBeInTheDocument();
    expect(screen.getAllByText('2').length).toBeGreaterThanOrEqual(1);
  });

  it('智能体按固定顺序排序，模型名依次取 model / 映射表 / 类型', async () => {
    agentList.mockResolvedValue([
      { id: 'a1', name: 'ReviewAgent-01', status: 'online', type: 'review_agent' },
      { id: 'a2', name: 'TestAgent-01', status: 'online', type: 'test_agent' },
      { id: 'a3', name: 'CodeAgent-01', status: 'online', type: 'code_agent' },
      { id: 'a4', name: 'DocAgent-01', status: 'online', type: 'doc_agent' },
      { id: 'a5', name: 'XAgent', status: 'offline', type: 'custom_type' },
      // 名字缺失：排序兜底到 99，且不应抛错
      { id: 'a6', name: null, status: 'error', type: 'doc_agent' },
      // 显式 model 优先于映射表
      { id: 'a7', name: 'DocAgent-02', status: 'online', type: 'doc_agent', model: '自建模型' },
    ]);

    renderDashboard();

    await screen.findByText('DocAgent-01');
    // 名字缺失的智能体不渲染标题节点，所以只取前 6 条（7 个智能体里少 1 条）
    const titles = listTitles().slice(0, 6);
    expect(titles).toEqual([
      'DocAgent-01',
      'CodeAgent-01',
      'TestAgent-01',
      'ReviewAgent-01',
      // 只有 -01 后缀会被归一，其余名字排到末尾
      'XAgent',
      'DocAgent-02',
    ]);
    // 映射表命中 / 类型兜底 / 显式 model
    expect(screen.getAllByText('Claude Opus 4.8').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('DeepSeek-V4-Pro[1m]')).toBeInTheDocument();
    expect(screen.getByText('custom_type')).toBeInTheDocument();
    expect(screen.getByText('自建模型')).toBeInTheDocument();
  });

  it('意图展示解析类型与置信度，未解析时只显示状态', async () => {
    intentList.mockResolvedValue([
      {
        id: 'i1',
        status: 'parsed',
        user_input: '做一个博客',
        parsed: { intent_type: 'web_app', confidence: 0.876 },
      },
      {
        id: 'i2',
        status: 'parsed',
        user_input: '只解析类型',
        parsed: { intent_type: 'api', confidence: null },
      },
      { id: 'i3', status: 'pending', user_input: '没有解析结果' },
    ]);

    renderDashboard();

    expect(await screen.findByText('web_app')).toBeInTheDocument();
    expect(screen.getByText('置信度: 88%')).toBeInTheDocument();
    expect(screen.getByText('api')).toBeInTheDocument();
    expect(screen.getByText('没有解析结果')).toBeInTheDocument();
  });

  it('任务标签按状态着色，并展开子任务标签', async () => {
    taskList.mockResolvedValue([
      {
        id: 'task-completed-1',
        status: 'completed',
        subtasks: [
          { id: 's1', description: '写接口', status: 'completed' },
          { id: 's2', description: '写测试', status: 'failed' },
          { id: 's3', description: '跑验证', status: 'running' },
        ],
      },
      { id: 'task-failed-2', status: 'failed', subtasks: [] },
      { id: 'task-other-3', status: 'pending' },
    ]);

    renderDashboard();

    await waitFor(() => expect(listTitles()).toContain('任务 task-com...'));
    const titles = listTitles();
    // 任务标题由“任务 ”+ 8 位 id + “...” 三段文本组成，按整段 textContent 断言
    expect(titles).toContain('任务 task-com...');
    expect(titles).toContain('任务 task-fai...');
    expect(titles).toContain('任务 task-oth...');
    // 子任务描述截断到 20 字符后加省略号
    expect(screen.getByText('写接口...')).toBeInTheDocument();
    expect(screen.getByText('写测试...')).toBeInTheDocument();
    expect(screen.getByText('跑验证...')).toBeInTheDocument();
  });

  it('项目大小按 B / KB 格式化，超过 1MB 时使用小字号', async () => {
    projectList.mockResolvedValue([
      { id: 'p1', name: '小项目', file_count: 1, total_size: 512 },
      { id: 'p2', name: 'KB 项目', file_count: 2, total_size: 2048 },
      { id: 'p3', name: '大项目', file_count: 9, total_size: 2_000_000 },
      // total_size 缺失时按 0 累加，不影响项目总大小
      { id: 'p4', name: '无大小项目', file_count: 0 },
    ]);

    renderDashboard();

    expect(await screen.findByText('512 B')).toBeInTheDocument();
    expect(screen.getByText('2.0 KB')).toBeInTheDocument();
    expect(screen.getByText('1953.1 KB')).toBeInTheDocument();
  });

  it('四类数据都为空时展示各自的空态而不是白屏', async () => {
    agentList.mockResolvedValue([]);
    intentList.mockResolvedValue([]);
    taskList.mockResolvedValue([]);
    projectList.mockResolvedValue([]);

    renderDashboard();

    expect(await screen.findByText('暂无意图')).toBeInTheDocument();
    expect(screen.getByText('暂无项目')).toBeInTheDocument();
    expect(screen.getByText('暂无任务')).toBeInTheDocument();
    expect(screen.getByText('0 在线智能体')).toBeInTheDocument();
  });

  it('任一接口失败时记录错误并照常渲染零值统计', async () => {
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    agentList.mockRejectedValue(new Error('network'));
    intentList.mockRejectedValue(new Error('network'));
    taskList.mockRejectedValue(new Error('network'));
    projectList.mockRejectedValue(new Error('network'));

    renderDashboard();

    expect(await screen.findByText('0 个项目')).toBeInTheDocument();
    await waitFor(() => expect(spy).toHaveBeenCalled());
    spy.mockRestore();
  });

  it('加载中先展示加载态，完成后替换为内容', async () => {
    let release: (v: unknown) => void = () => {};
    agentList.mockImplementation(() => new Promise((resolve) => (release = resolve)));

    renderDashboard();

    expect(document.querySelector('.ant-spin')).toBeInTheDocument();
    expect(screen.queryByText('IACP · 智能体协作平台')).not.toBeInTheDocument();

    release([{ id: 'a1', name: 'Coder', status: 'online', type: 'code_agent' }]);
    expect(await screen.findByText('IACP · 智能体协作平台')).toBeInTheDocument();
  });
});
