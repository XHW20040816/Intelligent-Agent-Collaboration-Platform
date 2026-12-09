import axios, { type AxiosRequestConfig } from 'axios';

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

const api = axios.create({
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
    const msg = err.response?.data?.detail || err.message || '请求失败';
    console.error('[API Error]', msg);
    return Promise.reject(err);
  },
);

// ─── Auth ────────────────────────────────────────────────────────────

const DEVICE_ID_KEY = 'iacp_device_id';

function getDeviceId(): string {
  const stored = localStorage.getItem(DEVICE_ID_KEY);
  if (stored) return stored;
  const c = globalThis.crypto;
  const generated =
    c && typeof c.randomUUID === 'function'
      ? c.randomUUID()
      : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
  localStorage.setItem(DEVICE_ID_KEY, generated);
  return generated;
}

export const authApi = {
  login: (
    username: string,
    password: string,
    captcha?: { captcha_id: string; captcha_answer: string },
    mfaCode?: string,
  ) =>
    api
      .post(
        '/auth/login',
        {
          username,
          password,
          ...(captcha
            ? { captcha_id: captcha.captcha_id, captcha_answer: captcha.captcha_answer }
            : {}),
          ...(mfaCode ? { mfa_code: mfaCode } : {}),
        },
        { headers: { 'X-Device-Id': getDeviceId() } },
      )
      .then((r) => {
        tokenStore.set(r.data.access_token, r.data.refresh_token, r.data.user);
        return r.data;
      }),
  captcha: () =>
    api
      .get('/auth/captcha')
      .then((r) => r.data as { captcha_id: string; image: string; expires_in: number }),
  mfaStatus: () => api.get('/auth/mfa/status').then((r) => r.data as { enabled: boolean }),
  mfaSetup: () =>
    api
      .post('/auth/mfa/setup')
      .then(
        (r) => r.data as { secret: string; otpauth_uri: string; digits: number; period: number },
      ),
  mfaEnable: (code: string) => api.post('/auth/mfa/enable', { code }).then((r) => r.data),
  mfaDisable: (code: string) => api.post('/auth/mfa/disable', { code }).then((r) => r.data),
  changePassword: (currentPassword: string, newPassword: string) =>
    api
      .post('/auth/change-password', {
        current_password: currentPassword,
        new_password: newPassword,
      })
      .then((r) => r.data),
  register: (
    username: string,
    password: string,
    nickname?: string,
    bootstrapToken?: string,
    email?: string,
  ) =>
    api
      .post(
        '/auth/register',
        { username, password, nickname: nickname || username, email: email || '' },
        bootstrapToken ? { headers: { 'X-Bootstrap-Token': bootstrapToken } } : undefined,
      )
      .then((r) => {
        tokenStore.set(r.data.access_token, r.data.refresh_token, r.data.user);
        return r.data;
      }),
  logout: async () => {
    try {
      // refresh_token 由 HttpOnly Cookie 携带，后端同时清除两个 Cookie
      await api.post('/auth/logout', {});
    } finally {
      tokenStore.clear();
    }
  },
};

// ─── Agents ────────────────────────────────────────────────────────

export const agentApi = {
  list: (page = 1, pageSize = 50) =>
    api.get('/agents', { params: { page, page_size: pageSize } }).then((r) => r.data),
  get: (id: string) => api.get(`/agents/${id}`).then((r) => r.data),
  create: (data: {
    name: string;
    type: string;
    model: string;
    api_format: string;
    base_url?: string;
    api_key: string;
    description?: string;
    capabilities?: unknown[];
    endpoint?: string;
  }) => api.post('/agents/mine', data).then((r) => r.data),
  update: (
    id: string,
    data: {
      name?: string;
      type?: string;
      model?: string;
      api_format?: string;
      base_url?: string;
      api_key?: string;
      description?: string;
      capabilities?: unknown[];
      endpoint?: string;
    },
  ) => api.put(`/agents/${id}`, data).then((r) => r.data),
  delete: (id: string) => api.delete(`/agents/${id}`).then((r) => r.data),
};

// ─── Intents ────────────────────────────────────────────────────────

// 意图解析在服务端同步调 LLM（最长 120s × 2 次重试），比本文件的 180s 超时还久。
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

// ─── Tasks ──────────────────────────────────────────────────────────

export const taskApi = {
  create: (intentId: string, runtimeProfile: 'flash' | 'pro' = 'flash') =>
    api
      .post('/tasks', { intent_id: intentId, runtime_profile: runtimeProfile })
      .then((r) => r.data),
  start: (id: string) => api.post(`/executions/${id}/start`).then((r) => r.data),
  list: (page = 1, pageSize = 50) =>
    api.get('/tasks', { params: { page, page_size: pageSize } }).then((r) => r.data),
  get: (id: string) => api.get(`/tasks/${id}`).then((r) => r.data),
};

// ─── Executions ─────────────────────────────────────────────────────

export const executionApi = {
  start: (taskId: string) => api.post(`/executions/${taskId}/start`).then((r) => r.data),
  cancel: (taskId: string) => api.post(`/executions/${taskId}/cancel`).then((r) => r.data),
  // 从失败节点续跑：已完成的节点不重跑，只补没跑完的
  resume: (taskId: string) => api.post(`/executions/${taskId}/resume`).then((r) => r.data),
};

// ─── Agent 批量审批 ─────────────────────────────────────────────────

export const configApi = {
  activateAll: () => api.post('/config/activate-all').then((r) => r.data),
};

// ─── Knowledge ──────────────────────────────────────────────────────

export const knowledgeApi = {
  stats: () => api.get('/knowledge/stats').then((r) => r.data),
  documents: (offset = 0, limit = 50) =>
    api.get('/knowledge/documents', { params: { offset, limit } }).then((r) => r.data),
  search: (q: string, topK = 5, agentType?: string) =>
    api
      .get('/knowledge/search', { params: { q, top_k: topK, agent_type: agentType } })
      .then((r) => r.data),
  clear: () => api.post('/knowledge/clear').then((r) => r.data),
  organize: (topN = 10) =>
    api
      .post('/knowledge/organize', { top_n: topN }, { timeout: LONG_RUNNING_TIMEOUT })
      .then((r) => r.data),
  articles: (offset = 0, limit = 50) =>
    api.get('/knowledge/articles', { params: { offset, limit } }).then((r) => r.data),
  articleGet: (id: string) => api.get(`/knowledge/articles/${id}`).then((r) => r.data),
  articleDelete: (id: string) => api.delete(`/knowledge/articles/${id}`).then((r) => r.data),
  ontology: () => api.get('/knowledge/ontology').then((r) => r.data),
  ontologyCreate: (data: {
    name: string;
    definition?: string;
    synonyms?: string[];
    domain?: string;
    parent_id?: string | null;
  }) => api.post('/knowledge/ontology', data).then((r) => r.data),
  query: (q: string, topK = 5) =>
    api.get('/knowledge/query', { params: { q, top_k: topK } }).then((r) => r.data),
};

// ─── Health ─────────────────────────────────────────────────────────

export const healthApi = {
  // 公开探活：只返回整体状态与图投影三态，供顶栏在线状态轮询
  check: () => api.get('/health').then((r) => r.data),
  // 登录后明细：数据库/Redis/存储/并发闸门/图投影，供系统健康页使用
  details: () => api.get('/system/health').then((r) => r.data),
};

// ─── Messages ───────────────────────────────────────────────────────

export const messageApi = {
  list: (sessionId?: string, page = 1, pageSize = 50) =>
    api
      .get('/messages', { params: { session_id: sessionId, page, page_size: pageSize } })
      .then((r) => r.data),
  // 动态成团：群列表与单个群的完整群聊记录
  groups: () => api.get('/messages/groups').then((r) => r.data),
  group: (groupId: string) => api.get(`/messages/groups/${groupId}`).then((r) => r.data),
};

// ─── Skills ─────────────────────────────────────────────────────────

export const skillApi = {
  list: () => api.get('/skills').then((r) => r.data),
  // 可用技能的触发词清单（只有名字+简介，不含正文），用于需求输入框快捷插入 @技能名
  triggers: () => api.get('/skills/triggers').then((r) => r.data),
  get: (id: string) => api.get(`/skills/${id}`).then((r) => r.data),
  create: (data: {
    name: string;
    display_name: string;
    description?: string;
    enabled?: boolean;
    content?: string;
    config?: Record<string, unknown>;
  }) => api.post('/skills', data).then((r) => r.data),
  update: (
    id: string,
    data: {
      display_name?: string;
      description?: string;
      enabled?: boolean;
      content?: string;
      config?: Record<string, unknown>;
    },
  ) => api.put(`/skills/${id}`, data).then((r) => r.data),
  delete: (id: string) => api.delete(`/skills/${id}`).then((r) => r.data),
  toggle: (id: string) => api.post(`/skills/${id}/toggle`).then((r) => r.data),
  upload: (file: File) => {
    const formData = new FormData();
    formData.append('file', file);
    return api
      .post('/skills/upload', formData, {
        headers: { 'Content-Type': 'multipart/form-data' },
      })
      .then((r) => r.data);
  },
};

// ─── Projects ────────────────────────────────────────────────────────

/** 保留路径分隔符，逐个编码片段，兼容 #、?、%、空格等字符。 */
function encodeFilePath(filePath: string): string {
  return filePath.split('/').map(encodeURIComponent).join('/');
}

export const projectApi = {
  upload: (fileOrFiles: File | File[], name?: string, description?: string) => {
    const relativePath = (file: File) =>
      (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name;
    const formData = new FormData();
    if (Array.isArray(fileOrFiles)) {
      fileOrFiles.forEach((f) => {
        formData.append('files', f, relativePath(f));
      });
    } else {
      formData.append('file', fileOrFiles, relativePath(fileOrFiles));
    }
    if (name) formData.append('name', name);
    if (description) formData.append('description', description);
    return api.post('/projects/upload', formData).then((r) => r.data);
  },
  list: (page = 1, pageSize = 50) =>
    api.get('/projects', { params: { page, page_size: pageSize } }).then((r) => r.data),
  get: (id: string) => api.get(`/projects/${id}`).then((r) => r.data),
  rename: (id: string, name: string) =>
    api.put(`/projects/${id}/name`, { name }).then((r) => r.data),
  tree: (id: string) => api.get(`/projects/${id}/tree`).then((r) => r.data),
  readFile: (projectId: string, filePath: string) =>
    api.get(`/projects/${projectId}/files/${encodeFilePath(filePath)}`).then((r) => r.data),
  downloadFile: (projectId: string, filePath: string) =>
    api
      .get(`/projects/${projectId}/download/${encodeFilePath(filePath)}`, { responseType: 'blob' })
      .then((r) => r.data as Blob),
  writeFile: (projectId: string, filePath: string, content: string) =>
    api
      .put(`/projects/${projectId}/files/${encodeFilePath(filePath)}`, { content })
      .then((r) => r.data),
  // 手动重新验证：改完文件后刷新编译结论，不必重跑整个任务
  verify: (id: string) => api.post(`/projects/${id}/verify`).then((r) => r.data),
  delete: (id: string) => api.delete(`/projects/${id}`).then((r) => r.data),
};

// ─── Users（管理员）─────────────────────────────────────────────────

export interface PlatformUser {
  id: string;
  username: string;
  nickname: string;
  email?: string | null;
  role: string;
  status: string;
  permissions?: string[];
  created_at?: string | null;
  updated_at?: string | null;
}

export interface UserPage {
  items: PlatformUser[];
  total: number;
  page: number;
  page_size: number;
}

export const userApi = {
  me: () => api.get('/users/me').then((r) => r.data as PlatformUser),
  list: (page = 1, pageSize = 20) =>
    api.get('/users', { params: { page, page_size: pageSize } }).then((r) => r.data as UserPage),
  get: (id: string) => api.get(`/users/${id}`).then((r) => r.data as PlatformUser),
  updateStatus: (id: string, status: 'active' | 'disabled') =>
    api.put(`/users/${id}/status`, { status }).then((r) => r.data),
  updateRole: (id: string, role: string) =>
    api.put(`/users/${id}/role`, { role }).then((r) => r.data),
  resetPassword: (id: string) =>
    api
      .post(`/users/${id}/reset-password`)
      .then((r) => r.data as { temporary_password: string; detail: string }),
  setNotificationEmail: (email: string) =>
    api
      .put('/users/me/notification-email', { email })
      .then((r) => r.data as { id: string; email: string }),
  roles: () =>
    api.get('/roles').then(
      (r) =>
        r.data as {
          items: { name: string; label: string; permissions: string[]; builtin: boolean }[];
          assignable: string[];
        },
    ),
  createRole: (name: string, label: string, permissions: string[]) =>
    api.post('/roles', { name, label, permissions }).then((r) => r.data),
  deleteRole: (name: string) => api.delete(`/roles/${name}`).then((r) => r.data),
};

export interface PermissionPoint {
  key: string;
  label: string;
  resource: string;
}

export interface PathRuleItem {
  id: string;
  prefix: string;
  method_scope: 'GET' | 'WRITE' | 'ALL';
  permission: string;
  enabled: boolean;
}

export const permissionAdminApi = {
  listPoints: () =>
    api.get('/admin/permissions').then((r) => r.data as { items: PermissionPoint[] }),
  upsertPoint: (key: string, label: string, resource = '') =>
    api.post('/admin/permissions', { key, label, resource }).then((r) => r.data as PermissionPoint),
  deletePoint: (key: string) => api.delete(`/admin/permissions/${key}`).then((r) => r.data),
  listPathRules: () =>
    api.get('/admin/path-rules').then((r) => r.data as { items: PathRuleItem[] }),
  upsertPathRule: (data: Partial<PathRuleItem>) =>
    api.post('/admin/path-rules', data).then((r) => r.data as PathRuleItem),
  deletePathRule: (id: string) => api.delete(`/admin/path-rules/${id}`).then((r) => r.data),
};

// ─── 大文件分片上传（断点续传） ──────────────────────────────────────

const UPLOAD_SESSIONS_KEY = 'iacp_chunk_upload_sessions';
/** 单片 8MB：与后端单片上限一致，尽量减少请求次数 */
export const UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024;
/** 超过该大小的单文件走分片通道（普通 FormData 通道受单请求上限约束） */
export const CHUNKED_UPLOAD_THRESHOLD = 20 * 1024 * 1024;

interface StoredUploadSession {
  id: string;
  fingerprint: string;
  filename: string;
  totalSize: number;
  chunkSize: number;
  savedAt: number;
}

function loadStoredSessions(): Record<string, StoredUploadSession> {
  try {
    return JSON.parse(localStorage.getItem(UPLOAD_SESSIONS_KEY) || '{}');
  } catch {
    return {};
  }
}

function persistSession(s: StoredUploadSession) {
  const all = loadStoredSessions();
  // 只保留 7 天内的会话记录，防止 localStorage 无限膨胀
  const cutoff = Date.now() - 7 * 24 * 3600 * 1000;
  for (const key of Object.keys(all)) {
    if (all[key].savedAt < cutoff) delete all[key];
  }
  all[s.fingerprint] = s;
  localStorage.setItem(UPLOAD_SESSIONS_KEY, JSON.stringify(all));
}

function dropSession(fingerprint: string) {
  const all = loadStoredSessions();
  delete all[fingerprint];
  localStorage.setItem(UPLOAD_SESSIONS_KEY, JSON.stringify(all));
}

async function sha256Hex(buf: ArrayBuffer): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', buf);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

export const uploadApi = {
  status: (sessionId: string) => api.get(`/uploads/${sessionId}`).then((r) => r.data),
  abort: (sessionId: string) => api.post(`/uploads/${sessionId}/abort`).then((r) => r.data),

  /**
   * 单文件分片上传，支持断点续传：
   * 同一文件（名字+大小+修改时间一致）中断后重新上传时，先查服务端会话，
   * 跳过已收分片只补缺片；完成后清除本地记录。
   */
  chunkedUpload: async (
    file: File,
    opts: {
      onProgress?: (received: number, total: number) => void;
      signal?: AbortSignal;
    } = {},
  ): Promise<{
    session?: { id: string; filename: string; status: string; project_id?: string };
    project_id: string;
    resumed: boolean;
    received_before: number;
  }> => {
    const fingerprint = `${file.name}:${file.size}:${file.lastModified}`;
    const totalChunks = Math.ceil(file.size / UPLOAD_CHUNK_SIZE);

    let sessionId = '';
    let received = new Set<number>();
    let resumed = false;
    const stored = loadStoredSessions()[fingerprint];
    if (stored && stored.totalSize === file.size) {
      try {
        const st = await uploadApi.status(stored.id);
        if (st.status === 'uploading' && st.total_size === file.size) {
          sessionId = st.id;
          received = new Set<number>(st.received_chunks || []);
          resumed = received.size > 0;
        }
      } catch {
        // 会话已失效（过期/服务端清理），重新走 init
      }
    }

    if (!sessionId) {
      // 整文件 sha256：init 时声明，服务端 complete 阶段强校验拼装结果，
      // 防止"每片都对但拼错了顺序/丢了片"的整文件级损坏
      const whole = await file.arrayBuffer();
      const fileSha256 = await sha256Hex(whole);
      const init = await api
        .post('/uploads/init', {
          filename: file.name,
          total_size: file.size,
          total_chunks: totalChunks,
          chunk_size: UPLOAD_CHUNK_SIZE,
          sha256: fileSha256,
        })
        .then((r) => r.data);
      sessionId = init.id;
      received = new Set<number>(init.received_chunks || []);
    }
    const receivedBefore = received.size;
    persistSession({
      id: sessionId,
      fingerprint,
      filename: file.name,
      totalSize: file.size,
      chunkSize: UPLOAD_CHUNK_SIZE,
      savedAt: Date.now(),
    });

    for (let index = 0; index < totalChunks; index++) {
      if (received.has(index)) {
        opts.onProgress?.(received.size, totalChunks);
        continue;
      }
      if (opts.signal?.aborted) throw new DOMException('上传已中止', 'AbortError');
      const start = index * UPLOAD_CHUNK_SIZE;
      const buf = await file
        .slice(start, Math.min(start + UPLOAD_CHUNK_SIZE, file.size))
        .arrayBuffer();
      // 单片 sha256：服务端带 X-Chunk-Sha256 时强校验，弱网下能发现坏片
      const digest = await sha256Hex(buf);
      await api.put(`/uploads/${sessionId}/chunks/${index}`, buf, {
        headers: { 'Content-Type': 'application/octet-stream', 'X-Chunk-Sha256': digest },
        signal: opts.signal,
      });
      received.add(index);
      opts.onProgress?.(received.size, totalChunks);
    }

    const done = await api
      .post(`/uploads/${sessionId}/complete`, {}, { signal: opts.signal })
      .then((r) => r.data);
    dropSession(fingerprint);
    return { ...done, resumed, received_before: receivedBefore };
  },
};

// ─── WebSocket ──────────────────────────────────────────────────────

export function createStatusWebSocket(): WebSocket {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const wsUrl = `${protocol}//${window.location.host}/api/v1/ws`;
  // 认证凭据由同源握手自动携带的 HttpOnly Cookie 提供（后端 _ws_token 读取）
  return new WebSocket(wsUrl);
}
