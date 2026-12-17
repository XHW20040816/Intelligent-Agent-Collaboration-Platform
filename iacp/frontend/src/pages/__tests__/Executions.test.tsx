import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntApp } from 'antd';
import Executions from '../Executions';
import { I18nProvider } from '../../i18n';
import type { SubTask, Task } from '../../types';

const listMock = vi.fn();
const getMock = vi.fn();
const startMock = vi.fn();
const cancelMock = vi.fn();
const tokenMock = vi.fn();
const createWsMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    taskApi: {
      ...actual.taskApi,
      list: (...args: unknown[]) => listMock(...args),
      get: (...args: unknown[]) => getMock(...args),
    },
    executionApi: {
      ...actual.executionApi,
      start: (...args: unknown[]) => startMock(...args),
      cancel: (...args: unknown[]) => cancelMock(...args),
      resume: vi.fn(),
    },
    tokenStore: {
      ...actual.tokenStore,
      ensureFreshAccessToken: (...args: unknown[]) => tokenMock(...args),
    },
    createStatusWebSocket: () => createWsMock(),
  };
});

function renderExecutions() {
  return render(
    <I18nProvider>
      <AntApp>
        <Executions />
      </AntApp>
    </I18nProvider>,
  );
}

function makeSub(id: string, status: string, extra: Partial<SubTask> = {}): SubTask {
  return {
    id,
    task_id: 'task-1',
    description: `子任务-${id}-描述文本`,
    status,
    dependencies: [],
    input: {},
    ...extra,
  };
}

function makeTask(overrides: Partial<Task> = {}): Task {
  return {
    id: 'task-abcdef123456',
    intent_id: 'intent-1',
    dag: { nodes: [], edges: [] },
    subtasks: [],
    status: 'pending',
    created_at: '2026-11-01T02:00:00Z',
    ...overrides,
  };
}

function clickButton(name: RegExp) {
  fireEvent.click(screen.getByRole('button', { name }));
}

function clickRowCancel() {
  fireEvent.click(document.querySelector('.anticon-stop')?.closest('button') as HTMLElement);
}

/** 仅拦截组件 2000ms 的状态轮询，其余计时器透传，避免影响 Testing Library 的 waitFor。 */
function mockPolling() {
  const realSetInterval = globalThis.setInterval.bind(globalThis);
  const realClearInterval = globalThis.clearInterval.bind(globalThis);
  const timers: Array<{ id: number; cb: () => void }> = [];
  let nextId = 1_000_000;
  vi.spyOn(globalThis, 'setInterval').mockImplementation(((
    cb: TimerHandler,
    delay?: number,
    ...args: unknown[]
  ) => {
    if (delay === 2000) {
      const id = nextId++;
      timers.push({ id, cb: cb as () => void });
      return id as unknown as ReturnType<typeof setInterval>;
    }
    return realSetInterval(cb as never, delay, ...args);
  }) as unknown as typeof setInterval);
  const clearSpy = vi.spyOn(globalThis, 'clearInterval').mockImplementation(((
    id?: ReturnType<typeof setInterval>,
  ) => {
    if (typeof id === 'number' && id >= 1_000_000) return;
    realClearInterval(id as never);
  }) as unknown as typeof clearInterval);
  return {
    tick: () => timers[timers.length - 1]?.cb,
    clearSpy,
  };
}

describe('执行监控页', () => {
  beforeEach(() => {
    listMock.mockReset();
    getMock.mockReset();
    startMock.mockReset();
    cancelMock.mockReset();
    tokenMock.mockReset();
    createWsMock.mockReset();
    listMock.mockResolvedValue([]);
    startMock.mockResolvedValue({});
    cancelMock.mockResolvedValue({});
    tokenMock.mockResolvedValue(true);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('无任务时展示空态，刷新会重新拉取列表', async () => {
    renderExecutions();
    expect(
      await screen.findByText('暂无任务，请先在意图页面提交意图并创建任务'),
    ).toBeInTheDocument();
    expect(listMock).toHaveBeenCalledTimes(1);
    clickButton(/刷\s*新/);
    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2));
  });

  it('列表加载失败时打印错误并保持空态', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    listMock.mockRejectedValue(new Error('boom'));
    renderExecutions();
    await waitFor(() => expect(errorSpy).toHaveBeenCalled());
    expect(screen.getByText('暂无任务，请先在意图页面提交意图并创建任务')).toBeInTheDocument();
  });

  it('展示任务与子任务状态，点击任务后展示各状态进度与错误信息', async () => {
    const task = makeTask({
      id: 'task-abcdef123456',
      subtasks: [
        makeSub('s1', 'waiting'),
        makeSub('s2', 'running'),
        makeSub('s3', 'healing'),
        makeSub('s4', 'verifying'),
        makeSub('s5', 'completed'),
        makeSub('s6', 'failed', { error_message: '节点编译失败' }),
        makeSub('s7', 'cancelled'),
      ],
    });
    listMock.mockResolvedValue([task]);
    renderExecutions();
    expect(await screen.findByText('task-abcde...')).toBeInTheDocument();
    expect(screen.getByText('pending')).toBeInTheDocument();
    // 列表里每个子任务都会渲染一个描述标签
    expect(screen.getAllByText(/子任务-s1-描述文本/).length).toBeGreaterThanOrEqual(1);

    fireEvent.click(screen.getByText('task-abcde...'));
    expect(await screen.findByText('详情')).toBeInTheDocument();
    expect(screen.getAllByRole('progressbar')).toHaveLength(7);
    expect(screen.getByText('节点编译失败')).toBeInTheDocument();
    expect(screen.getByText('子任务-s1-描述文本')).toBeInTheDocument();
  });

  it('启动执行后轮询子任务状态并输出日志，终态时停止轮询', async () => {
    const { tick, clearSpy } = mockPolling();

    const pending = makeTask({ status: 'pending' });
    listMock.mockResolvedValue([pending]);
    renderExecutions();
    await screen.findByText('task-abcde...');

    const active = makeTask({
      status: 'running',
      subtasks: [
        makeSub('s1', 'waiting'),
        makeSub('s2', 'running'),
        makeSub('s3', 'healing'),
        makeSub('s4', 'verifying'),
        makeSub('s5', 'completed'),
        makeSub('s6', 'failed', { error_message: '编译错误' }),
        makeSub('s7', 'cancelled'),
        makeSub('s8', 'pending'),
      ],
    });
    getMock.mockResolvedValueOnce(active);
    getMock.mockResolvedValueOnce(active);
    getMock.mockResolvedValueOnce(
      makeTask({
        status: 'completed',
        subtasks: [makeSub('s1', 'completed')],
      }),
    );

    clickButton(/执\s*行/);
    await waitFor(() => expect(startMock).toHaveBeenCalledWith('task-abcdef123456'));
    await waitFor(() => expect(tick()).toBeDefined());

    await act(async () => {
      await tick()?.();
    });
    expect(screen.getByText(/等待依赖就绪/)).toBeInTheDocument();
    expect(screen.getByText(/运行中/)).toBeInTheDocument();
    expect(screen.getByText(/自愈重试中/)).toBeInTheDocument();
    expect(screen.getByText(/校验输出/)).toBeInTheDocument();
    expect(screen.getByText(/\[SUCCESS\]/)).toBeInTheDocument();
    expect(screen.getByText(/失败: 编译错误/)).toBeInTheDocument();
    expect(screen.getByText(/已取消/)).toBeInTheDocument();

    // 状态未变，不重复输出
    const logCount = document.querySelectorAll('.execution-log > div').length;
    await act(async () => {
      await tick()?.();
    });
    expect(document.querySelectorAll('.execution-log > div').length).toBe(logCount);

    await act(async () => {
      await tick()?.();
    });
    expect(screen.getByText(/任务执行结束，最终状态: completed/)).toBeInTheDocument();
    expect(clearSpy).toHaveBeenCalled();
    expect(listMock.mock.calls.length).toBeGreaterThan(1);
  });

  it('失败子任务缺少错误信息时日志仍输出失败行', async () => {
    const { tick } = mockPolling();
    listMock.mockResolvedValue([makeTask({ status: 'pending' })]);
    renderExecutions();
    await screen.findByText('task-abcde...');

    getMock.mockResolvedValue(makeTask({ status: 'running', subtasks: [makeSub('s1', 'failed')] }));
    clickButton(/执\s*行/);
    await waitFor(() => expect(tick()).toBeDefined());

    await act(async () => {
      await tick()?.();
    });
    expect(screen.getByText(/失败:\s*$/)).toBeInTheDocument();
  });

  it('对第二个任务启动执行时重置上一次的轮询', async () => {
    const { tick } = mockPolling();
    listMock.mockResolvedValue([
      makeTask({ id: 'task-aaaa1111', status: 'pending' }),
      makeTask({ id: 'task-bbbb2222', status: 'pending' }),
    ]);
    renderExecutions();
    await screen.findByText(/task-aaaa1/);

    const buttons = screen.getAllByRole('button', { name: /执\s*行/ });
    fireEvent.click(buttons[0]);
    await waitFor(() => expect(startMock).toHaveBeenCalledTimes(1));

    fireEvent.click(buttons[1]);
    await waitFor(() => expect(startMock).toHaveBeenCalledTimes(2));
    // 第二个任务接替轮询，旧的 interval 已清理
    expect(tick()).toBeDefined();
  });

  it('子任务全部取消时最终状态记为 cancelled', async () => {
    const { tick } = mockPolling();

    listMock.mockResolvedValue([makeTask({ status: 'pending' })]);
    getMock.mockResolvedValue(
      makeTask({ status: 'running', subtasks: [makeSub('s1', 'cancelled')] }),
    );
    renderExecutions();
    await screen.findByText('task-abcde...');
    clickButton(/执\s*行/);
    await waitFor(() => expect(tick()).toBeDefined());
    await act(async () => {
      await tick()?.();
    });
    expect(screen.getByText(/最终状态: cancelled/)).toBeInTheDocument();
  });

  it('轮询接口失败时停止轮询', async () => {
    const { tick, clearSpy } = mockPolling();

    listMock.mockResolvedValue([makeTask({ status: 'pending' })]);
    getMock.mockRejectedValue(new Error('boom'));
    renderExecutions();
    await screen.findByText('task-abcde...');
    clickButton(/执\s*行/);
    await waitFor(() => expect(tick()).toBeDefined());
    await act(async () => {
      await tick()?.();
    });
    expect(clearSpy).toHaveBeenCalled();
  });

  it('子任务缺失时轮询直接按终态处理', async () => {
    const { tick } = mockPolling();

    listMock.mockResolvedValue([makeTask({ status: 'pending' })]);
    getMock.mockResolvedValue(makeTask({ status: 'running', subtasks: undefined }));
    renderExecutions();
    await screen.findByText('task-abcde...');
    clickButton(/执\s*行/);
    await waitFor(() => expect(tick()).toBeDefined());
    await act(async () => {
      await tick()?.();
    });
    expect(screen.getByText(/最终状态: completed/)).toBeInTheDocument();
  });

  it('启动失败时展示后端 detail 或通用提示', async () => {
    listMock.mockResolvedValue([makeTask({ status: 'pending' })]);
    startMock.mockRejectedValueOnce({ response: { data: { detail: '已在执行中' } } });
    renderExecutions();
    await screen.findByText('task-abcde...');
    clickButton(/执\s*行/);
    expect(await screen.findByText('已在执行中')).toBeInTheDocument();

    // 没有 detail 的 HTTP 错误才走兜底文案；裸 Error 的 message 会被原样展示
    startMock.mockRejectedValueOnce({ response: { status: 500, data: {} } });
    clickButton(/执\s*行/);
    expect(await screen.findByText('启动失败')).toBeInTheDocument();
  });

  it('轮询过程中取消会同时停止轮询', async () => {
    const { tick } = mockPolling();
    listMock.mockResolvedValue([makeTask({ status: 'pending' })]);
    getMock.mockResolvedValue(
      makeTask({ status: 'running', subtasks: [makeSub('s1', 'running')] }),
    );
    renderExecutions();
    await screen.findByText('task-abcde...');
    clickButton(/执\s*行/);
    await waitFor(() => expect(tick()).toBeDefined());
    await act(async () => {
      await tick()?.();
    });

    clickRowCancel();
    await screen.findByText('确定要取消执行吗？');
    fireEvent.click(screen.getByRole('button', { name: '确认取消' }));
    await waitFor(() => expect(cancelMock).toHaveBeenCalled());
    expect(await screen.findByText(/任务执行结束，最终状态: cancelled/)).toBeInTheDocument();
  });

  it('取消执行需二次确认，确认后记录日志', async () => {
    listMock.mockResolvedValue([makeTask({ status: 'running' })]);
    renderExecutions();
    await screen.findByText('task-abcde...');
    clickRowCancel();
    expect(await screen.findByText('确定要取消执行吗？')).toBeInTheDocument();
    // 返回不会取消
    fireEvent.click(screen.getByRole('button', { name: '返 回' }));
    expect(cancelMock).not.toHaveBeenCalled();

    clickRowCancel();
    await screen.findByText('确定要取消执行吗？');
    fireEvent.click(screen.getByRole('button', { name: '确认取消' }));
    await waitFor(() => expect(cancelMock).toHaveBeenCalledWith('task-abcdef123456'));
    expect(await screen.findByText(/发送取消信号/)).toBeInTheDocument();
    expect(screen.getByText(/最终状态: cancelled/)).toBeInTheDocument();
  });

  it('取消失败时按状态码提示', async () => {
    listMock.mockResolvedValue([makeTask({ status: 'running' })]);
    cancelMock.mockRejectedValueOnce({ response: { status: 400 } });
    renderExecutions();
    await screen.findByText('task-abcde...');
    clickRowCancel();
    await screen.findByText('确定要取消执行吗？');
    fireEvent.click(screen.getByRole('button', { name: '确认取消' }));
    expect(await screen.findByText('当前状态无法取消')).toBeInTheDocument();

    cancelMock.mockRejectedValueOnce(new Error('boom'));
    clickRowCancel();
    await screen.findByText('确定要取消执行吗？');
    fireEvent.click(screen.getByRole('button', { name: '确认取消' }));
    expect(await screen.findByText('取消失败')).toBeInTheDocument();
  });

  it('WebSocket 打开、心跳、快照、增量事件与断线重连', async () => {
    const ws = {
      send: vi.fn(() => {
        throw new Error('closed');
      }),
      close: vi.fn(),
      onopen: null as null | (() => void),
      onmessage: null as null | ((e: MessageEvent) => void),
      onclose: null as null | (() => void),
      onerror: null as null | (() => void),
    };
    createWsMock.mockReturnValue(ws);
    const { unmount } = renderExecutions();

    fireEvent.click(screen.getByRole('switch', { name: '实时推送' }));
    await waitFor(() => expect(createWsMock).toHaveBeenCalled());

    act(() => ws.onopen?.());
    expect(await screen.findByText(/WebSocket 实时连接已建立/)).toBeInTheDocument();

    act(() => ws.onmessage?.({ data: JSON.stringify({ type: 'ping' }) } as MessageEvent));
    expect(ws.send).toHaveBeenCalledWith('pong');

    act(() => ws.onmessage?.({ data: JSON.stringify({ type: 'snapshot' }) } as MessageEvent));
    await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThan(1));

    act(() =>
      ws.onmessage?.({
        data: JSON.stringify({
          _channel: 'iacp:subtask:status',
          subtask_id: 's1',
          status: 'running',
        }),
      } as MessageEvent),
    );
    expect(await screen.findByText(/\[WS\] 子任务状态: running/)).toBeInTheDocument();

    act(() =>
      ws.onmessage?.({
        data: JSON.stringify({ _channel: 'iacp:task:status', task_id: 't1', status: 'completed' }),
      } as MessageEvent),
    );
    expect(await screen.findByText(/\[WS\] 任务状态: completed/)).toBeInTheDocument();

    // 无法识别的频道与非法 JSON 都会被忽略
    act(() => ws.onmessage?.({ data: JSON.stringify({ _channel: 'other' }) } as MessageEvent));
    act(() => ws.onmessage?.({ data: '{bad' } as MessageEvent));

    act(() => ws.onerror?.());
    expect(await screen.findByText(/WebSocket 连接错误/)).toBeInTheDocument();

    act(() => ws.onclose?.());
    expect(await screen.findByText(/WebSocket 已断开，1s 后重连/)).toBeInTheDocument();

    unmount();
    expect(ws.close).toHaveBeenCalled();
    // 卸载后再次触发 onclose 不应再排重连
    const before = document.querySelectorAll('.execution-log > div').length;
    act(() => ws.onclose?.());
    expect(document.querySelectorAll('.execution-log > div').length).toBe(before);
  });

  it('登录态失效时不建立 WebSocket', async () => {
    tokenMock.mockResolvedValue(false);
    renderExecutions();
    const switchEl = screen.getByRole('switch', { name: '实时推送' });
    fireEvent.click(switchEl);
    expect(await screen.findByText('登录状态已失效，无法建立实时连接')).toBeInTheDocument();
    expect(createWsMock).not.toHaveBeenCalled();
    await waitFor(() => expect(switchEl).not.toBeChecked());
  });

  it('连接建立前已卸载时不再创建 WebSocket', async () => {
    let resolveToken: (value: boolean) => void = () => {};
    tokenMock.mockImplementation(
      () =>
        new Promise<boolean>((resolve) => {
          resolveToken = resolve;
        }),
    );
    const { unmount } = renderExecutions();
    fireEvent.click(screen.getByRole('switch', { name: '实时推送' }));
    await waitFor(() => expect(tokenMock).toHaveBeenCalled());
    unmount();
    await act(async () => {
      resolveToken(true);
    });
    expect(createWsMock).not.toHaveBeenCalled();
  });
});
