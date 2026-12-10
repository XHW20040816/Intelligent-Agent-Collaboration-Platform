import { act, renderHook } from '@testing-library/react';
import { App as AntApp } from 'antd';
import { createElement, type ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useTaskNotifications } from '../hooks/useTaskNotifications';

interface FakeSocket {
  onopen: (() => void) | null;
  onmessage: ((event: { data: string }) => void) | null;
  onclose: (() => void) | null;
  onerror: (() => void) | null;
  send: ReturnType<typeof vi.fn>;
  close: ReturnType<typeof vi.fn>;
}

const apiMocks = vi.hoisted(() => ({
  ensureFresh: vi.fn(),
  sockets: [] as unknown[],
}));

let docsHidden: boolean | null = null;
let windowNotificationStubbed = false;

vi.mock('../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api')>();
  return {
    ...actual,
    tokenStore: {
      ...actual.tokenStore,
      ensureFreshAccessToken: () => apiMocks.ensureFresh(),
    },
    createStatusWebSocket: () => {
      const socket: FakeSocket = {
        onopen: null,
        onmessage: null,
        onclose: null,
        onerror: null,
        send: vi.fn(),
        close: vi.fn(),
      };
      apiMocks.sockets.push(socket);
      return socket as unknown as WebSocket;
    },
  };
});

let appApi: ReturnType<typeof AntApp.useApp> | null = null;

function Capture() {
  appApi = AntApp.useApp();
  return null;
}

function wrapper({ children }: { children: ReactNode }) {
  return createElement(AntApp, null, createElement(Capture), children);
}

function socketAt(index: number): FakeSocket {
  return apiMocks.sockets[index] as FakeSocket;
}

async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

async function renderNotifications(enabled = true) {
  const view = renderHook(() => useTaskNotifications(enabled), { wrapper });
  await flush();
  return view;
}

function emit(index: number, payload: unknown) {
  act(() => {
    socketAt(index).onmessage?.({
      data: typeof payload === 'string' ? payload : JSON.stringify(payload),
    });
  });
}

function setUpSpies() {
  const notification = appApi!.notification;
  const success = vi.spyOn(notification, 'success').mockImplementation(() => {});
  const warning = vi.spyOn(notification, 'warning').mockImplementation(() => {});
  return { success, warning };
}

function stubNotification(permission: NotificationPermission) {
  const instances: { title: string; options?: NotificationOptions }[] = [];
  class FakeNotification {
    static permission = permission;
    static requestPermission = vi.fn().mockResolvedValue(permission);
    constructor(
      public title: string,
      public options?: NotificationOptions,
    ) {
      instances.push({ title, options });
    }
  }
  vi.stubGlobal('Notification', FakeNotification);
  Object.defineProperty(window, 'Notification', {
    configurable: true,
    writable: true,
    value: FakeNotification,
  });
  windowNotificationStubbed = true;
  return { instances, FakeNotification };
}

describe('useTaskNotifications', () => {
  beforeEach(() => {
    apiMocks.ensureFresh.mockReset();
    apiMocks.ensureFresh.mockResolvedValue(true);
    apiMocks.sockets.length = 0;
    appApi = null;
    vi.useFakeTimers();
    document.title = 'IACP';
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    if (windowNotificationStubbed) {
      Reflect.deleteProperty(window, 'Notification');
      windowNotificationStubbed = false;
    }
    docsHidden = null;
  });

  it('未启用时不建立连接，也不续期登录态', async () => {
    await renderNotifications(false);
    expect(apiMocks.ensureFresh).not.toHaveBeenCalled();
    expect(apiMocks.sockets).toHaveLength(0);
  });

  it('收到任务终态事件时发送站内通知，并按事件/状态去重', async () => {
    await renderNotifications();
    const { success, warning } = setUpSpies();
    expect(apiMocks.sockets).toHaveLength(1);
    const socket = socketAt(0);
    act(() => socket.onopen?.());

    emit(0, {
      type: 'task',
      _channel: 'task:status',
      task_id: 'task-abcdef12',
      status: 'completed',
      event_id: 'e1',
      state_version: 1,
    });
    expect(success).toHaveBeenCalledTimes(1);
    expect(success.mock.calls[0][0]).toMatchObject({
      message: '任务已完成',
      placement: 'bottomRight',
      duration: 6,
    });
    expect(String(success.mock.calls[0][0].description)).toContain('task-abc');

    // 同一事件 ID 重放直接丢弃
    emit(0, {
      _channel: 'task_status',
      task_id: 'task-abcdef12',
      status: 'completed',
      event_id: 'e1',
      state_version: 1,
    });
    expect(success).toHaveBeenCalledTimes(1);

    // 同一任务同一状态即使事件 ID 不同也只通知一次
    emit(0, {
      _channel: 'task:status',
      task_id: 'task-abcdef12',
      status: 'completed',
      event_id: 'e2',
      state_version: 2,
    });
    expect(success).toHaveBeenCalledTimes(1);

    emit(0, {
      _channel: 'task:status',
      task_id: 'task-failed1',
      status: 'failed',
      event_id: 'e3',
    });
    expect(warning).toHaveBeenCalledTimes(1);
    expect(warning.mock.calls[0][0]).toMatchObject({ message: '任务执行失败' });

    emit(0, {
      _channel: 'task:status',
      task_id: 'task-cancel1',
      status: 'canceled',
      event_id: 'e4',
    });
    expect(warning).toHaveBeenCalledTimes(2);
    expect(warning.mock.calls[1][0]).toMatchObject({ message: '任务已取消' });

    emit(0, {
      _channel: 'task:status',
      task_id: 'task-cancel2',
      status: 'cancelled',
      event_id: 'e5',
    });
    expect(warning).toHaveBeenCalledTimes(3);

    // 非终态不通知，但会推进版本
    emit(0, {
      _channel: 'task:status',
      task_id: 'task-running',
      status: 'running',
      event_id: 'e6',
      state_version: 3,
    });
    expect(success).toHaveBeenCalledTimes(1);

    // 无 event_id 的终态事件仍可通知
    emit(0, {
      _channel: 'task:status',
      task_id: 'task-noevent',
      status: 'completed',
    });
    expect(success).toHaveBeenCalledTimes(2);

    // 无关频道 / 字段缺失 / 非 JSON 帧均忽略
    emit(0, { _channel: 'agent:status', task_id: 'x', status: 'completed' });
    emit(0, { task_id: 'x', status: 'completed' });
    emit(0, { _channel: 'task:status', status: 'completed' });
    emit(0, 'not-json');
    expect(success).toHaveBeenCalledTimes(2);
  });

  it('空快照与非 JSON 帧不会破坏连接', async () => {
    await renderNotifications();
    emit(0, { type: 'snapshot' });
    emit(0, { type: 'snapshot', tasks: [null, { task_id: 'ok', state_version: 2 }] });
    emit(0, { type: 'snapshot', tasks: [{ task_id: 'no-version' }] });
    emit(0, 'plain-heartbeat');
    expect(apiMocks.sockets).toHaveLength(1);
  });

  it('ping 帧回 pong，发送失败时静默', async () => {
    await renderNotifications();
    const socket = socketAt(0);
    emit(0, { type: 'ping' });
    expect(socket.send).toHaveBeenCalledWith('pong');

    socket.send.mockImplementationOnce(() => {
      throw new Error('socket closed');
    });
    expect(() => emit(0, { type: 'ping' })).not.toThrow();
    expect(socket.send).toHaveBeenCalledTimes(2);
  });

  it('快照推进版本，乱序旧事件被丢弃', async () => {
    await renderNotifications();
    const { success } = setUpSpies();
    socketAt(0).onopen?.();

    emit(0, {
      type: 'snapshot',
      tasks: [
        { task_id: 'task-snap', state_version: 5 },
        {},
        { task_id: 'task-snap', state_version: 3 },
      ],
    });

    emit(0, {
      _channel: 'task:status',
      task_id: 'task-snap',
      status: 'completed',
      event_id: 's1',
      state_version: 4,
    });
    expect(success).not.toHaveBeenCalled();

    emit(0, {
      _channel: 'task:status',
      task_id: 'task-snap',
      status: 'completed',
      event_id: 's2',
      state_version: 6,
    });
    expect(success).toHaveBeenCalledTimes(1);
  });

  it('页面隐藏时累计未读标题，恢复可见后还原', async () => {
    const { instances } = stubNotification('granted');
    document.title = 'BASE';
    await renderNotifications();
    const { success } = setUpSpies();
    socketAt(0).onopen?.();

    docsHidden = true;
    emit(0, {
      _channel: 'task:status',
      task_id: 'task-hidden',
      status: 'completed',
      event_id: 'h1',
    });
    expect(document.title).toBe('(1) 任务已完成 · ARGO');
    expect(instances).toHaveLength(1);
    expect(instances[0]).toMatchObject({ title: '任务已完成' });
    expect(instances[0].options).toMatchObject({
      body: '编排任务已执行完毕，可前往执行监控查看产物。',
    });

    emit(0, {
      _channel: 'task:status',
      task_id: 'task-hidden2',
      status: 'failed',
      event_id: 'h2',
    });
    expect(document.title).toBe('(2) 任务执行失败 · ARGO');

    docsHidden = false;
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(document.title).toBe('BASE');

    // 可见时通知不再改标题
    emit(0, {
      _channel: 'task:status',
      task_id: 'task-visible',
      status: 'completed',
      event_id: 'h3',
    });
    expect(document.title).toBe('BASE');
    expect(success).toHaveBeenCalled();
  });

  it('桌面通知构造失败时忽略异常', async () => {
    class ThrowingNotification {
      static permission: NotificationPermission = 'granted';
      static requestPermission = vi.fn();
      constructor() {
        throw new Error('unsupported');
      }
    }
    vi.stubGlobal('Notification', ThrowingNotification);
    Object.defineProperty(window, 'Notification', {
      configurable: true,
      writable: true,
      value: ThrowingNotification,
    });
    windowNotificationStubbed = true;
    await renderNotifications();
    const { success } = setUpSpies();

    expect(() =>
      emit(0, {
        _channel: 'task:status',
        task_id: 'task-throw',
        status: 'completed',
        event_id: 't1',
      }),
    ).not.toThrow();
    expect(success).toHaveBeenCalledTimes(1);
  });

  it('通知权限为默认值时请求授权，拒绝也不影响站内通知', async () => {
    const { FakeNotification } = stubNotification('default');
    FakeNotification.requestPermission.mockRejectedValueOnce('denied');
    await renderNotifications();
    setUpSpies();

    expect(FakeNotification.requestPermission).toHaveBeenCalledTimes(1);
    await flush();
    emit(0, {
      _channel: 'task:status',
      task_id: 'task-default',
      status: 'completed',
      event_id: 'd1',
    });
  });

  it('通知权限为拒绝时不请求授权，也不发送桌面通知', async () => {
    const { FakeNotification, instances } = stubNotification('denied');
    await renderNotifications();
    socketAt(0).onopen?.();
    emit(0, {
      _channel: 'task:status',
      task_id: 'task-denied',
      status: 'completed',
      event_id: 'n1',
    });
    expect(FakeNotification.requestPermission).not.toHaveBeenCalled();
    expect(instances).toHaveLength(0);
  });

  it('续期失败时退避重连，成功后恢复连接', async () => {
    apiMocks.ensureFresh.mockReset();
    apiMocks.ensureFresh.mockResolvedValueOnce(false).mockResolvedValue(true);
    await renderNotifications();
    expect(apiMocks.sockets).toHaveLength(0);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(apiMocks.ensureFresh).toHaveBeenCalledTimes(2);
    expect(apiMocks.sockets).toHaveLength(1);
  });

  it('续期请求未返回即卸载时不再建立连接', async () => {
    let resolveFresh: (value: boolean) => void = () => {};
    apiMocks.ensureFresh.mockReset();
    apiMocks.ensureFresh.mockReturnValue(
      new Promise<boolean>((resolve) => {
        resolveFresh = resolve;
      }),
    );

    const { unmount } = renderHook(() => useTaskNotifications(true), { wrapper });
    await act(async () => {
      await Promise.resolve();
    });
    unmount();
    await act(async () => {
      resolveFresh(true);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(apiMocks.sockets).toHaveLength(0);
  });

  it('连接断开后按指数退避重连并封顶 30 秒', async () => {
    await renderNotifications();
    socketAt(0).onopen?.();
    socketAt(0).onerror?.();

    const delays = [1000, 2000, 4000, 8000, 16000, 30000];
    for (let i = 0; i < delays.length; i += 1) {
      const current = socketAt(i);
      act(() => current.onclose?.());
      await act(async () => {
        await vi.advanceTimersByTimeAsync(delays[i]);
      });
      expect(apiMocks.sockets).toHaveLength(i + 2);
    }
  });

  it('卸载时关闭连接、清理定时器并还原标题', async () => {
    apiMocks.ensureFresh.mockResolvedValue(false);
    const { unmount } = await renderNotifications();
    expect(apiMocks.sockets).toHaveLength(0);
    unmount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(apiMocks.sockets).toHaveLength(0);
    expect(document.title).toBe('IACP');
  });

  it('卸载时关闭已建立的连接，close 抛错也静默', async () => {
    const { unmount } = await renderNotifications();
    const socket = socketAt(0);
    socket.close.mockImplementation(() => {
      throw new Error('already closed');
    });
    expect(() => unmount()).not.toThrow();
    expect(socket.close).toHaveBeenCalled();
    // 卸载后连接再触发 onclose 不再重连
    act(() => socket.onclose?.());
    expect(apiMocks.sockets).toHaveLength(1);
  });

  it('事件与通知数量超限时裁剪历史，避免内存膨胀', async () => {
    await renderNotifications();
    const { success } = setUpSpies();
    socketAt(0).onopen?.();

    // 501 个非终态事件触发 event_id 历史裁剪（>500）
    act(() => {
      for (let i = 0; i < 501; i += 1) {
        socketAt(0).onmessage?.({
          data: JSON.stringify({
            _channel: 'task:status',
            task_id: 'task-trim',
            status: 'running',
            event_id: `r${i}`,
            state_version: i,
          }),
        });
      }
    });

    // 201 个不同任务终态触发已通知历史裁剪（>200）
    act(() => {
      for (let i = 0; i < 201; i += 1) {
        socketAt(0).onmessage?.({
          data: JSON.stringify({
            _channel: 'task:status',
            task_id: `task-trim-${i}`,
            status: 'completed',
            event_id: `f${i}`,
            state_version: 0,
          }),
        });
      }
    });
    expect(success).toHaveBeenCalledTimes(201);
  });
});

// jsdom 的 document.hidden 是只读的，用可配置 getter 覆盖以覆盖隐藏分支
Object.defineProperty(document, 'hidden', {
  configurable: true,
  get() {
    return docsHidden === null ? false : docsHidden;
  },
});
