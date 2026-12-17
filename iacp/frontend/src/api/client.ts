import axios, { type AxiosRequestConfig } from 'axios';

import { apiErrorMessage } from '../utils/apiError';

/**
 * HTTP 客户端与登录态基座。
 *
 * 只放"所有请求都共用"的东西：axios 实例、超时、Cookie 续期、401/网络抖动重试、
 * 以及跨标签页的刷新锁。各业务域（auth / projects / knowledge …）在自己的模块里
 * 导入 `api` 实例即可，不要在这里堆接口。
 */

interface RetryConfig extends AxiosRequestConfig {
  _retry?: boolean;
  _networkRetry?: number;
}

// ─── 登录态（HttpOnly Cookie 方案）──────────────────────────────────
// token 由后端经 HttpOnly Cookie 下发并自动携带，前端不再读写
// （XSS 无法窃取持久化凭据）；本地仅保留非敏感的用户信息供路由守卫
// 与 UI 权限展示。401 时用 Cookie 静默刷新后重试。
const USER_KEY = 'iacp_user';
const REFRESH_COOLDOWN_MS = 10 * 60 * 1000;
let lastRefreshAt = 0;

/**
 * 列表接口只返回数组、没有 total：按页拉取直到不足一页，避免固定上限丢失旧数据。
 * maxPages 作为兜底，防止异常后端始终返回满页导致无限请求。
 */
export async function fetchAllPages<T>(
  fetchPage: (page: number, pageSize: number) => Promise<T[]>,
  pageSize = 200,
  maxPages = 20,
): Promise<T[]> {
  const all: T[] = [];
  for (let page = 1; page <= maxPages; page += 1) {
    const items = await fetchPage(page, pageSize);
    all.push(...items);
    if (items.length < pageSize) break;
  }
  return all;
}

export const tokenStore = {
  getUser: () => {
    try {
      return JSON.parse(localStorage.getItem(USER_KEY) || 'null');
    } catch {
      return null;
    }
  },
  set: (access: string, refresh: string | null, user?: unknown) => {
    // token 参数仅为保持调用方兼容：Cookie 由后端 Set-Cookie 写入
    void access;
    void refresh;
    lastRefreshAt = Date.now();
    if (user) localStorage.setItem(USER_KEY, JSON.stringify(user));
  },
  setUser: (user: unknown) => localStorage.setItem(USER_KEY, JSON.stringify(user)),
  clear: () => {
    // Cookie 由后端 /auth/logout 清除，这里只清本地用户快照
    localStorage.removeItem(USER_KEY);
  },
  ensureFreshAccessToken,
};

export const api = axios.create({
  baseURL: '/api/v1',
  // 意图解析会同步调用 LLM，30s 容易超时
  timeout: 180000,
  // Cookie 认证：所有请求自动携带 HttpOnly Cookie
  withCredentials: true,
});

// 多轮规划/审查、慢模型或 CrewAI 多阶段可能超过 180s：这类接口单独放宽，
// 避免客户端先断开而服务端仍在消耗 token（用户看不到任何结果）。
export const LONG_RUNNING_TIMEOUT = 600000;

let refreshPromise: Promise<boolean> | null = null;

/** 用 Cookie 里的 refresh token 静默续期；成功返回 true。 */
async function refreshAccessToken(): Promise<boolean> {
  if (!refreshPromise) {
    refreshPromise = axios
      // refresh_token 由 HttpOnly Cookie 携带，请求体留空
      .post('/api/v1/auth/refresh', { refresh_token: '' }, { withCredentials: true })
      .then((res) => {
        // 响应体不再回传 token 明文，成功与否看状态码（Cookie 由后端写回）
        lastRefreshAt = Date.now();
        return res.status === 200;
      })
      .catch(() => false)
      .finally(() => {
        refreshPromise = null;
      });
  }
  return refreshPromise;
}

/** WebSocket 连接检查：登录态缺失或刷新失败返回 false；
 * 登录/上次刷新 10 分钟内不重复请求（access cookie 有效期 15 分钟）。 */
async function ensureFreshAccessToken(): Promise<boolean> {
  if (!tokenStore.getUser()) return false;
  if (Date.now() - lastRefreshAt < REFRESH_COOLDOWN_MS) return true;
  return refreshAccessTokenCrossTab();
}

// 跨标签页刷新协调：refresh token 是一次性轮换的（旧值再次使用会被判定为重放，
// 后端会撤销该用户的全部会话），而 Cookie 由所有标签页共享。上面的
// refreshPromise 只能串行化同一个页面内的请求；两个标签页同时 401 时仍会
// 各拿一次旧 token，把彼此踢下线。这里用 localStorage 的短租约锁串行化：
// 抢到锁的标签页负责刷新，其余标签页等它写完 Cookie 后直接重试原请求。
const REFRESH_LOCK_KEY = 'iacp_refresh_lock';
const REFRESH_LOCK_TTL_MS = 8000;
const REFRESH_LOCK_WAIT_MS = 3000;
const TAB_ID = `${Date.now()}-${Math.random().toString(36).slice(2)}`;

function readRefreshLock(): { owner: string; at: number } | null {
  try {
    const raw = localStorage.getItem(REFRESH_LOCK_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as { owner?: unknown; at?: unknown };
    if (typeof parsed?.owner !== 'string' || typeof parsed?.at !== 'number') return null;
    return { owner: parsed.owner, at: parsed.at };
  } catch {
    return null;
  }
}

function tryAcquireRefreshLock(): boolean {
  const held = readRefreshLock();
  if (held && held.owner !== TAB_ID && Date.now() - held.at < REFRESH_LOCK_TTL_MS) {
    return false;
  }
  try {
    localStorage.setItem(REFRESH_LOCK_KEY, JSON.stringify({ owner: TAB_ID, at: Date.now() }));
  } catch {
    // 隐私模式下 localStorage 不可用：退化为单页行为
  }
  return true;
}

function releaseRefreshLock(): void {
  const held = readRefreshLock();
  if (!held || held.owner === TAB_ID) {
    try {
      localStorage.removeItem(REFRESH_LOCK_KEY);
    } catch {
      /* 忽略：锁已随 TTL 过期 */
    }
  }
}

/** 跨标签页安全地刷新一次：别的标签页正在刷新时等它完成，不重复消耗旧 token。 */
async function refreshAccessTokenCrossTab(): Promise<boolean> {
  if (refreshPromise) return refreshPromise;
  if (!tryAcquireRefreshLock()) {
    const deadline = Date.now() + REFRESH_LOCK_WAIT_MS;
    while (Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 150));
      if (!readRefreshLock()) return true;
    }
    // 等不到也交给调用方重试：若对方已刷新成功，这次请求就会直接通过；
    // 若仍然 401，拦截器会按失败路径清理登录态。
    return true;
  }
  try {
    return await refreshAccessToken();
  } finally {
    releaseRefreshLock();
  }
}

api.interceptors.response.use(
  (res) => res,
  async (err) => {
    const original = err.config as RetryConfig | undefined;
    const url = typeof original?.url === 'string' ? original.url : '';
    // 登录/刷新/注销接口自身的 401 不触发刷新，避免循环
    const isAuthRequest = url.includes('/auth/');

    // 弱网/网关抖动重试：仅对幂等 GET，网络层失败或 502/503/504，最多 2 次，指数退避
    const method = String(original?.method || 'get').toLowerCase();
    const retriableStatus = [502, 503, 504].includes(err.response?.status as number);
    const networkFailure = !err.response;
    const retryCount = Number(original?._networkRetry || 0);
    if (
      original &&
      method === 'get' &&
      !isAuthRequest &&
      (networkFailure || retriableStatus) &&
      retryCount < 2
    ) {
      original._networkRetry = retryCount + 1;
      await new Promise((resolve) => setTimeout(resolve, 400 * 2 ** retryCount));
      return api(original);
    }

    if (err.response?.status === 401 && original && !isAuthRequest) {
      if (!original._retry && tokenStore.getUser()) {
        original._retry = true;
        const ok = await refreshAccessTokenCrossTab();
        if (ok) return api(original);
      }
      // 无本地登录态、刷新失败或重试后仍 401：清理登录态并回到登录页
      tokenStore.clear();
      if (!window.location.pathname.startsWith('/login')) {
        window.location.href = '/login';
      }
    }
    // detail 可能是字符串，也可能是 { code, message } 业务码；统一解读后再打日志，
    // 避免出现 "[object Object]"。保留 response 原样，页面仍可按 code 分支。
    const msg = apiErrorMessage(err) || '请求失败';
    console.error('[API Error]', msg);
    return Promise.reject(err);
  },
);
