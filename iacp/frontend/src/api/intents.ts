import { api, LONG_RUNNING_TIMEOUT } from './client';

/** 意图提交与查询（含幂等键，避免超时重试重复建意图）。 */

// 意图解析在服务端同步调 LLM（最长 120s × 2 次重试），比默认 180s 超时还久。
// 超时后用户刷新再点，过去会重复建意图并重复扣费。这里把"同一次提交"的 key
// 暂存在 sessionStorage：请求失败/超时时保留，重试复用；成功后清除。
const PENDING_INTENT_KEY = 'iacp_pending_intent';

function newIdempotencyKey(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === 'function') return c.randomUUID();
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

export const intentApi = {
  submit: (userInput: string, projectId?: string, newProjectName?: string) => {
    let pending: { key: string; input: string; at: number } | null = null;
    try {
      pending = JSON.parse(sessionStorage.getItem(PENDING_INTENT_KEY) || 'null');
    } catch {
      pending = null;
    }
    const reusable =
      !!pending && pending.input === userInput && Date.now() - pending.at < 10 * 60 * 1000;
    const key = reusable ? pending!.key : newIdempotencyKey();
    if (!reusable) {
      sessionStorage.setItem(
        PENDING_INTENT_KEY,
        JSON.stringify({ key, input: userInput, at: Date.now() }),
      );
    }
    return api
      .post(
        '/intents',
        {
          user_input: userInput,
          project_id: projectId || null,
          new_project_name: newProjectName || null,
        },
        { headers: { 'Idempotency-Key': key }, timeout: LONG_RUNNING_TIMEOUT },
      )
      .then((r) => {
        sessionStorage.removeItem(PENDING_INTENT_KEY);
        return r.data;
      });
  },
  list: (page = 1, pageSize = 50) =>
    api.get('/intents', { params: { page, page_size: pageSize } }).then((r) => r.data),
  get: (id: string) => api.get(`/intents/${id}`).then((r) => r.data),
  delete: (id: string) => api.delete(`/intents/${id}`).then((r) => r.data),
};
