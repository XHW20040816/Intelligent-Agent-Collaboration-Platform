import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import IntentManage from '../IntentManage';
import { I18nProvider } from '../../i18n';

const listMock = vi.fn();
const deleteMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    intentApi: {
      ...actual.intentApi,
      list: (...a: unknown[]) => listMock(...a),
      delete: (...a: unknown[]) => deleteMock(...a),
    },
  };
});

function renderPage() {
  return render(
    <I18nProvider>
      <AntApp>
        <IntentManage />
      </AntApp>
    </I18nProvider>,
  );
}

const intents = [
  {
    id: 'i1',
    user_input: '帮我生成一个管理系统',
    project_id: 'p1',
    status: 'completed',
    created_at: '2026-11-01T02:00:00Z',
    parsed: {
      intent_type: 'code_generation',
      target_description: '生成管理系统',
      requirements: [],
      constraints: { language: 'TypeScript', framework: 'React' },
      subtasks: [
        { node_id: 'n1', agent_type: 'code_agent', description: '写代码', dependencies: ['n0'] },
        { node_id: 'n2', agent_type: 'test_agent', description: '写测试', dependencies: [] },
      ],
      confidence: 0.92,
    },
  },
  {
    id: 'i2',
    user_input: '未识别需求',
    status: 'pending',
    created_at: '2026-11-02T02:00:00Z',
    parsed: {
      intent_type: 'mystery_type',
      target_description: '',
      requirements: [],
      constraints: {},
      subtasks: [],
      confidence: 0.55,
    },
  },
  {
    id: 'i3',
    user_input: '旧数据无解析',
    status: 'failed',
    created_at: '2026-11-03T02:00:00Z',
  },
  {
    id: 'i4',
    user_input: '低置信度需求',
    status: 'pending',
    created_at: '2026-11-04T02:00:00Z',
    parsed: {
      intent_type: 'code_review',
      target_description: '',
      requirements: [],
      constraints: {},
      subtasks: [],
      confidence: 0.2,
    },
  },
];

describe('意图管理页', () => {
  beforeEach(() => {
    listMock.mockReset();
    deleteMock.mockReset();
    listMock.mockResolvedValue(intents);
    deleteMock.mockResolvedValue({});
  });

  it('加载并展示意图类型、置信度、子任务数与关联状态', async () => {
    renderPage();
    expect(await screen.findByText('帮我生成一个管理系统')).toBeInTheDocument();
    expect(screen.getByText('代码生成')).toBeInTheDocument();
    expect(screen.getByText('mystery_type')).toBeInTheDocument();
    expect(screen.getByText('92%')).toBeInTheDocument();
    expect(screen.getByText('55%')).toBeInTheDocument();
    expect(screen.getByText('20%')).toBeInTheDocument();
    expect(screen.getByText('代码审查')).toBeInTheDocument();
    expect(screen.getByText('2')).toBeInTheDocument();
    expect(screen.getByText('已关联')).toBeInTheDocument();
    expect(screen.getAllByText('未关联').length).toBe(3);
    expect(screen.getAllByText('-').length).toBeGreaterThan(0);
  });

  it('加载失败时提示错误', async () => {
    listMock.mockRejectedValueOnce(new Error('boom'));
    renderPage();
    expect(await screen.findByText('加载意图列表失败')).toBeInTheDocument();
  });

  it('刷新按钮重新拉取意图列表', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('帮我生成一个管理系统');
    const before = listMock.mock.calls.length;
    await user.click(screen.getByRole('button', { name: /刷\s*新/ }));
    await waitFor(() => expect(listMock.mock.calls.length).toBe(before + 1));
  });

  it('打开详情弹窗展示解析结果与子任务拆分', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('帮我生成一个管理系统');
    await user.click(screen.getAllByRole('button', { name: /详\s*情/ })[0]);
    expect(await screen.findByText('意图详情')).toBeInTheDocument();
    expect(screen.getByText('生成管理系统')).toBeInTheDocument();
    expect(screen.getByText('TypeScript')).toBeInTheDocument();
    expect(screen.getByText('React')).toBeInTheDocument();
    expect(screen.getByText('子任务拆分')).toBeInTheDocument();
    expect(screen.getByText('写代码')).toBeInTheDocument();
    expect(screen.getByText('写测试')).toBeInTheDocument();
    expect(screen.getByText('n0')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Close' }));
  });

  it('无解析数据的意图详情走占位分支且不渲染子任务表', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('旧数据无解析');
    await user.click(screen.getAllByRole('button', { name: /详\s*情/ })[2]);
    expect(await screen.findByText('意图详情')).toBeInTheDocument();
    expect(screen.queryByText('子任务拆分')).not.toBeInTheDocument();
    expect(screen.queryByText('语言')).not.toBeInTheDocument();
    expect(screen.queryByText('框架')).not.toBeInTheDocument();
  });

  it('详情弹窗的取消按钮关闭', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('未识别需求');
    await user.click(screen.getAllByRole('button', { name: /详\s*情/ })[1]);
    const dialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    await user.click(within(dialog).getByRole('button', { name: 'Close' }));
    expect(deleteMock).not.toHaveBeenCalled();
  });

  it('删除意图成功后移除该行', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('帮我生成一个管理系统');
    const row = screen.getByText('帮我生成一个管理系统').closest('tr') as HTMLElement;
    await user.click(within(row).getByRole('button', { name: /删\s*除/ }));
    await user.click(await screen.findByText('OK'));
    await waitFor(() => expect(deleteMock).toHaveBeenCalledWith('i1'));
    expect(await screen.findByText('意图已删除')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText('帮我生成一个管理系统')).not.toBeInTheDocument());
  });

  it('删除意图失败时提示错误', async () => {
    const user = userEvent.setup();
    deleteMock.mockRejectedValueOnce(new Error('boom'));
    renderPage();
    await screen.findByText('帮我生成一个管理系统');
    const row = screen.getByText('帮我生成一个管理系统').closest('tr') as HTMLElement;
    await user.click(within(row).getByRole('button', { name: /删\s*除/ }));
    await user.click(await screen.findByText('OK'));
    expect(await screen.findByText('删除失败，请确认后端服务已启动')).toBeInTheDocument();
  });
});
