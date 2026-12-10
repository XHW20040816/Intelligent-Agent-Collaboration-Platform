import { useEffect, useRef } from 'react';
import { App as AntApp } from 'antd';
import { createStatusWebSocket, tokenStore } from '../api';

/** 任务终态：完成 / 失败 / 取消 */
const FINAL_STATUS = new Set(['completed', 'failed', 'canceled', 'cancelled']);

const MESSAGES: Record<string, { title: string; body: string }> = {
  completed: { title: '任务已完成', body: '编排任务已执行完毕，可前往执行监控查看产物。' },
  failed: { title: '任务执行失败', body: '任务在子任务阶段失败，可前往执行监控查看错误详情。' },
  canceled: { title: '任务已取消', body: '任务已被取消。' },
  cancelled: { title: '任务已取消', body: '任务已被取消。' },
};

/**
 * 全局任务完成通知：复用 /api/v1/ws 推送（与执行监控同一频道），
 * 在任意页面停留时收到 task:status 终态即弹出站内通知；
 * 浏览器已授权桌面通知时同步发送系统通知，页面隐藏时在标题栏累计未读数。
 */
export function useTaskNotifications(enabled: boolean) {
  const { notification } = AntApp.useApp();
  const seen = useRef<Set<string>>(new Set());
  const seenEvents = useRef<Set<string>>(new Set());
  const stateVersions = useRef<Map<string, number>>(new Map());
  const unread = useRef(0);

  useEffect(() => {
    if (!enabled) return;
    let closed = false;
    let retry = 0;
    let timer: number | undefined;
    let ws: WebSocket | null = null;
    const baseTitle = document.title;

    const resetTitle = () => {
      unread.current = 0;
      document.title = baseTitle;
    };
    const onVisible = () => {
      if (!document.hidden) resetTitle();
    };
    document.addEventListener('visibilitychange', onVisible);

    const notify = (status: string, taskId: string) => {
      const key = `${taskId}:${status}`;
      if (seen.current.has(key)) return;
      seen.current.add(key);
      if (seen.current.size > 200) {
        seen.current = new Set(Array.from(seen.current).slice(-100));
      }
      const preset = MESSAGES[status];
      notification[status === 'completed' ? 'success' : 'warning']({
        message: preset.title,
        // task_id 在进入 notify 前已判空，空任务 ID 分支不可达
        /* v8 ignore next */
        description: `${preset.body}${taskId ? `（任务 ${taskId.slice(0, 8)}）` : ''}`,
        placement: 'bottomRight',
        duration: 6,
      });
      if (document.hidden) {
        unread.current += 1;
        document.title = `(${unread.current}) ${preset.title} · ARGO`;
      }
      if (
        typeof window !== 'undefined' &&
        'Notification' in window &&
        Notification.permission === 'granted'
      ) {
        try {
          new Notification(preset.title, { body: preset.body });
        } catch {
          // 部分浏览器（如移动端）不支持构造 Notification，忽略
        }
      }
    };

    const connect = async () => {
      // 首次 connect 在 effect 内同步调用，closed 必为 false；此处为定时器竞态防御
      /* v8 ignore next */
      if (closed) return;
      // access Cookie 只有 15 分钟有效期：空闲超过该时长后直接握手会 403，
      // 而 onclose 重连又不会刷新登录态，结果是全局通知一直在 403 循环里。
      // 每次建连前先静默续期（内部有 10 分钟冷却，不会频繁打 /auth/refresh）。
      const sessionOk = await tokenStore.ensureFreshAccessToken();
      if (closed) return;
      if (!sessionOk) {
        const delay = Math.min(30000, 1000 * 2 ** retry);
        retry += 1;
        timer = window.setTimeout(connect, delay);
        return;
      }
      ws = createStatusWebSocket();
      ws.onopen = () => {
        retry = 0;
      };
      ws.onmessage = (event) => {
        try {
          const payload = JSON.parse(event.data) as {
            type?: string;
            _channel?: string;
            task_id?: string;
            status?: string;
            event_id?: string;
            state_version?: number;
            runtime_profile?: 'flash' | 'pro';
            tasks?: Array<{ task_id?: string; state_version?: number }>;
          };
          if (payload.type === 'ping') {
            try {
              ws?.send('pong');
            } catch {
              /* 连接已关闭 */
            }
            return;
          }
          if (payload.type === 'snapshot') {
            // 快照用于断线重连后对齐版本：把已见版本推进到快照值，
            // 避免旧事件重放时把状态版本倒退，也避免重复弹终态通知。
            for (const task of payload.tasks || []) {
              if (!task?.task_id) continue;
              const snapshotVersion = Number(task.state_version ?? 0);
              const known = stateVersions.current.get(task.task_id) ?? -1;
              if (snapshotVersion > known) {
                stateVersions.current.set(task.task_id, snapshotVersion);
              }
            }
            return;
          }
          const channel = String(payload._channel || '');
          const isTask = channel.includes('task:status') || channel.includes('task_status');
          if (isTask && payload.task_id && payload.status) {
            // 事件 ID 去重（至少一次投递）；状态版本低于已见版本则丢弃（乱序）
            if (payload.event_id) {
              if (seenEvents.current.has(payload.event_id)) return;
              seenEvents.current.add(payload.event_id);
              if (seenEvents.current.size > 500) {
                seenEvents.current = new Set(Array.from(seenEvents.current).slice(-250));
              }
            }
            const version = Number(payload.state_version ?? 0);
            const lastVersion = stateVersions.current.get(payload.task_id) ?? -1;
            if (version < lastVersion) return;
            stateVersions.current.set(payload.task_id, version);
            if (FINAL_STATUS.has(payload.status)) {
              notify(payload.status, payload.task_id);
            }
          }
        } catch {
          // 非 JSON 帧（保活）忽略
        }
      };
      ws.onclose = () => {
        if (closed) return;
        const delay = Math.min(30000, 1000 * 2 ** retry);
        retry += 1;
        timer = window.setTimeout(connect, delay);
      };
      ws.onerror = () => {
        // onclose 会接着触发，统一在那里退避重连
      };
    };

    // 用户未做过选择时才请求桌面通知权限（浏览器可能要求手势，失败不影响站内通知）
    if ('Notification' in window && Notification.permission === 'default') {
      Notification.requestPermission().catch(() => {});
    }

    connect();

    return () => {
      closed = true;
      document.removeEventListener('visibilitychange', onVisible);
      if (timer) window.clearTimeout(timer);
      try {
        ws?.close();
      } catch {
        /* already closed */
      }
      document.title = baseTitle;
    };
  }, [enabled, notification]);
}
