import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import Tasks from '../Tasks';
import { I18nProvider } from '../../i18n';

const listMock = vi.fn();
const startMock = vi.fn();
const cancelMock = vi.fn();
const resumeMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    taskApi: { list: (...a: unknown[]) => listMock(...a) },
    executionApi: {
      start: (...a: unknown[]) => startMock(...a),
      cancel: (...a: unknown[]) => cancelMock(...a),
      resume: (...a: unknown[]) => resumeMock(...a),
    },
  };
});

// jsdom 里 ReactFlow 量不出节点尺寸，MiniMap 不会真正渲染节点，
// 这里用桩替换 MiniMap，显式把各状态的 className 喂给 nodeColor，
// 保证「小地图配色」这段映射逻辑本身被覆盖。
vi.mock('@xyflow/react', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@xyflow/react')>();
  const STATUSES = ['completed', 'running', 'failed', 'cancelled', 'unknown'];
  return {
    ...actual,
    MiniMap: (props: { nodeColor?: (node: { className?: string }) => string }) => (
      <div data-testid="minimap-probe">
        {[
          ...STATUSES.map((s) => props.nodeColor?.({ className: `react-flow__node-dagNode ${s}` })),
          // 没有 className 的节点走兜底色
          props.nodeColor?.({}),
        ].join('|')}
      </div>
    ),
  };
});

function renderTasks() {
  return render(
    <I18nProvider>
      <AntApp>
        <Tasks />
      </AntApp>
    </I18nProvider>,
  );
}

function task(overrides: Record<string, unknown> = {}) {
  return {
    id: 'task-1234567890',
    status: 'completed',
    created_at: '2026-11-01T02:00:00Z',
    subtasks: [{ id: 's1', status: 'completed', description: '生成接口' }],
    ...overrides,
  };
}

// 列表是异步拉取的，行定位必须等待首屏数据渲染完成
async function rowOf(idPattern: RegExp) {
  return (await screen.findByText(idPattern)).closest('tr') as HTMLElement;
}

describe('任务编排页', () => {
  beforeEach(() => {
    listMock.mockReset();
    startMock.mockReset();
    cancelMock.mockReset();
    resumeMock.mockReset();
    startMock.mockResolvedValue({});
    cancelMock.mockResolvedValue({});
    resumeMock.mockResolvedValue({ resumed_nodes: [1], kept_nodes: [2, 3] });
    listMock.mockResolvedValue([task()]);
  });

  it('加载任务并展示状态与子任务标签', async () => {
    renderTasks();
    expect(await screen.findByText('completed')).toBeInTheDocument();
    expect(await screen.findByText(/task-12345/)).toBeInTheDocument();
  });

  it('待执行任务可点击执行并刷新列表', async () => {
    listMock.mockResolvedValue([task({ status: 'pending', runtime_profile: 'flash' })]);
    const user = userEvent.setup();
    renderTasks();

    await user.click(await screen.findByRole('button', { name: /执\s*行/ }));
    expect(await screen.findByText('任务已开始执行')).toBeInTheDocument();
    expect(startMock).toHaveBeenCalledWith('task-1234567890');
    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2));
  });

  it('执行失败时优先展示后端 detail，其次使用兜底文案', async () => {
    listMock.mockResolvedValue([task({ status: 'pending' })]);
    startMock.mockRejectedValueOnce({ response: { data: { detail: '配额不足' } } });
    const user = userEvent.setup();
    renderTasks();

    await user.click(await screen.findByRole('button', { name: /执\s*行/ }));
    expect(await screen.findByText('配额不足')).toBeInTheDocument();

    startMock.mockRejectedValueOnce(new Error('boom'));
    await user.click(screen.getByRole('button', { name: /执\s*行/ }));
    expect(await screen.findByText('启动执行失败')).toBeInTheDocument();
  });

  it('运行中任务确认后可取消', async () => {
    listMock.mockResolvedValue([task({ status: 'running' })]);
    const user = userEvent.setup();
    renderTasks();

    const row = await rowOf(/task-12345/);
    await user.click(within(row).getByRole('button', { name: /取\s*消/ }));
    expect(await screen.findByText('确定要取消执行吗？')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '确认取消' }));

    expect(await screen.findByText('取消信号已发送')).toBeInTheDocument();
    expect(cancelMock).toHaveBeenCalledWith('task-1234567890');
  });

  it('取消失败区分状态不可取消与其他错误', async () => {
    listMock.mockResolvedValue([task({ status: 'running' })]);
    cancelMock.mockRejectedValueOnce({ response: { status: 400 } });
    const user = userEvent.setup();
    renderTasks();

    const row = await rowOf(/task-12345/);
    await user.click(within(row).getByRole('button', { name: /取\s*消/ }));
    await user.click(await screen.findByRole('button', { name: '确认取消' }));
    expect(await screen.findByText('当前状态无法取消')).toBeInTheDocument();
  });

  it('取消遇到其它错误时提示取消失败', async () => {
    listMock.mockResolvedValue([task({ status: 'running' })]);
    cancelMock.mockRejectedValueOnce({ response: { status: 500 } });
    const user = userEvent.setup();
    renderTasks();

    const row = await rowOf(/task-12345/);
    await user.click(within(row).getByRole('button', { name: /取\s*消/ }));
    await user.click(await screen.findByRole('button', { name: '确认取消' }));
    expect(await screen.findByText('取消失败')).toBeInTheDocument();
  });

  it('失败或取消的任务可续跑并展示节点统计', async () => {
    listMock.mockResolvedValue([task({ status: 'failed' })]);
    const user = userEvent.setup();
    renderTasks();

    const row = await rowOf(/task-12345/);
    await user.click(within(row).getByRole('button', { name: /续\s*跑/ }));
    expect(await screen.findByText('从失败节点续跑？')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '开始续跑' }));

    expect(
      await screen.findByText('已续跑：重跑 1 个节点，保留 2 个已完成节点'),
    ).toBeInTheDocument();
    expect(resumeMock).toHaveBeenCalledWith('task-1234567890');
  });

  it('续跑失败时展示 detail 或兜底文案', async () => {
    listMock.mockResolvedValue([task({ status: 'cancelled' })]);
    resumeMock.mockRejectedValueOnce({ response: { data: { detail: '没有可续跑节点' } } });
    const user = userEvent.setup();
    renderTasks();

    const row = await rowOf(/task-12345/);
    await user.click(within(row).getByRole('button', { name: /续\s*跑/ }));
    await user.click(await screen.findByRole('button', { name: '开始续跑' }));
    expect(await screen.findByText('没有可续跑节点')).toBeInTheDocument();
  });

  it('续跑失败且无 detail 时使用兜底文案', async () => {
    listMock.mockResolvedValue([task({ status: 'cancelled' })]);
    resumeMock.mockRejectedValueOnce(new Error('resume'));
    const user = userEvent.setup();
    renderTasks();

    const row = await rowOf(/task-12345/);
    await user.click(within(row).getByRole('button', { name: /续\s*跑/ }));
    await user.click(await screen.findByRole('button', { name: '开始续跑' }));
    expect(await screen.findByText('续跑失败')).toBeInTheDocument();
  });

  it('DAG 弹窗展示节点依赖与子任务产物', async () => {
    listMock.mockResolvedValue([
      task({
        status: 'running',
        runtime_profile: 'pro',
        dag: {
          nodes: [
            {
              node_id: 'n1',
              agent_type: 'CodeAgent',
              description: '生成接口',
              files: ['src/a.ts', 'src/b.ts', 'src/very/long/path/to/file.ts'],
            },
            {
              node_id: 'n2',
              agent_type: 'TestAgent',
              description: '编写测试',
              files: ['test/a.ts'],
              dependencies: ['n1'],
            },
            {
              node_id: 'n3',
              agent_type: 'ReviewAgent',
              description: '代码审查',
              dependencies: ['n1', 'n2'],
            },
          ],
        },
        subtasks: [
          {
            id: 's1',
            status: 'completed',
            description: '生成接口',
            dependencies: ['n0'],
            agent_id: 'agent-1234567890',
            output: { code: 'console.log(1)' },
          },
          {
            id: 's2',
            status: 'failed',
            description: '编写测试',
            output: { tests: 'expect(1).toBe(1)' },
          },
          {
            id: 's3',
            status: 'running',
            description: '代码审查',
            output: { review: 'looks good' },
          },
          {
            id: 's4',
            status: 'pending',
            description: '写文档',
            output: { documentation: 'usage docs' },
          },
          {
            id: 's5',
            status: 'pending',
            description: '未知字段',
            output: { foo: 'bar', _meta: 1, language: 'ts' },
          },
          { id: 's6', status: 'pending', description: '无产物', output: null },
        ],
      }),
    ]);
    const user = userEvent.setup();
    renderTasks();

    await user.click(await screen.findByRole('button', { name: /DAG/ }));
    expect(await screen.findByText('任务 DAG 可视化')).toBeInTheDocument();
    expect(screen.getAllByText('task-1234567890').length).toBeGreaterThan(0);

    // MiniMap 配色：completed/running/failed/cancelled/未知/无 className 各一色
    expect(screen.getByTestId('minimap-probe')).toHaveTextContent(
      '#5c6b4a|#8a6540|#8c4136|#86681f|#d8d0bc|#d8d0bc',
    );

    await user.click(screen.getByText('子任务列表'));
    expect(screen.getByText('console.log(1)')).toBeInTheDocument();
    expect(screen.getByText('expect(1).toBe(1)')).toBeInTheDocument();
    expect(screen.getByText('looks good')).toBeInTheDocument();
    expect(screen.getByText('usage docs')).toBeInTheDocument();
    expect(screen.getByText((content) => content.includes('"foo": "bar"'))).toBeInTheDocument();
    expect(screen.getByText('agent: agent-12')).toBeInTheDocument();
    expect(screen.getByText('依赖: n0')).toBeInTheDocument();
  });

  it('无 DAG 时用子任务构建流程图，空任务也不报错', async () => {
    listMock.mockResolvedValue([
      task({
        status: 'pending',
        subtasks: [
          { id: 's1', status: 'completed', description: '生成接口', dependencies: ['x'] },
          { id: 's2', status: 'failed', description: '编写测试' },
        ],
      }),
    ]);
    const user = userEvent.setup();
    renderTasks();
    await user.click(await screen.findByRole('button', { name: /DAG/ }));
    expect(await screen.findByText('任务 DAG 可视化')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Close/ }));

    listMock.mockResolvedValue([task({ status: 'pending', subtasks: [] })]);
    await user.click(screen.getByRole('button', { name: /刷新/ }));
    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2));
    await user.click(await screen.findByRole('button', { name: /DAG/ }));
    expect(await screen.findByText('任务 DAG 可视化')).toBeInTheDocument();
  });

  it('表格展示失败/取消提示、Flash 档位与空创建时间', async () => {
    listMock.mockResolvedValue([
      task({
        id: 'task-failed-0001',
        status: 'failed',
        created_at: '',
        subtasks: [{ id: 's1', status: 'failed', description: '生成接口' }],
      }),
      task({ id: 'task-cancel-0002', status: 'cancelled', runtime_profile: undefined }),
    ]);
    renderTasks();

    expect(await screen.findByText(/task-faile/)).toBeInTheDocument();
    expect(screen.getAllByText('Flash').length).toBeGreaterThan(0);
    expect(screen.getAllByText('-').length).toBeGreaterThan(0);
    expect(screen.getByText(/task-cance/)).toBeInTheDocument();
  });

  it('列表加载失败时记录错误但不阻塞页面', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    listMock.mockRejectedValue(new Error('list down'));
    renderTasks();

    await waitFor(() => expect(errorSpy).toHaveBeenCalled());
    expect(screen.getByText('任务编排')).toBeInTheDocument();
    errorSpy.mockRestore();
  });

  it('刷新按钮重新拉取任务', async () => {
    const user = userEvent.setup();
    renderTasks();
    await screen.findByText(/task-12345/);
    await user.click(screen.getByRole('button', { name: /刷新/ }));
    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2));
  });

  it('未知状态回退默认配色，缺失 id/描述的子任务也能画出节点', async () => {
    listMock.mockResolvedValue([
      {
        id: 'task-unknown-0001',
        status: 'queued',
        created_at: '2026-11-01T02:00:00Z',
        subtasks: [{ id: 's1', status: 'strange', description: '状态未知' }, { status: 'pending' }],
      },
    ]);
    const user = userEvent.setup();
    renderTasks();

    expect(await screen.findByText('queued')).toBeInTheDocument();
    expect(screen.getByText('状态未知...')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /DAG/ }));
    expect(await screen.findByText('任务 DAG 可视化')).toBeInTheDocument();
    expect(screen.getByTestId('minimap-probe')).toBeInTheDocument();
  });

  it('DAG 节点缺 agent_type/描述时用兜底文案，长文件名省略中间部分', async () => {
    listMock.mockResolvedValue([
      task({
        status: 'running',
        dag: {
          nodes: [{ node_id: 'n1', files: ['src/very/long/path/to/file.ts', 'b.ts', 'c.ts'] }],
        },
        subtasks: [{ id: 's1', description: '', status: 'weird', dependencies: [] }],
      }),
    ]);
    const user = userEvent.setup();
    renderTasks();

    await user.click(await screen.findByRole('button', { name: /DAG/ }));
    expect(await screen.findByText('任务 DAG 可视化')).toBeInTheDocument();
    // 超过 22 字符的文件名只保留后 20 位
    expect(screen.getByText(/…long\/path\/to\/file\.ts/)).toBeInTheDocument();
    // 只展示前 2 个文件，其余折叠成计数
    expect(screen.getByText('+1 个文件')).toBeInTheDocument();
    expect(screen.getByText(/📄 b\.ts/)).toBeInTheDocument();
  });

  it('续跑返回空数组时统计为 0 个节点', async () => {
    listMock.mockResolvedValue([task({ status: 'failed' })]);
    resumeMock.mockResolvedValueOnce({});
    const user = userEvent.setup();
    renderTasks();

    const row = await rowOf(/task-12345/);
    await user.click(within(row).getByRole('button', { name: /续\s*跑/ }));
    await user.click(await screen.findByRole('button', { name: '开始续跑' }));

    expect(
      await screen.findByText('已续跑：重跑 0 个节点，保留 0 个已完成节点'),
    ).toBeInTheDocument();
  });
});
