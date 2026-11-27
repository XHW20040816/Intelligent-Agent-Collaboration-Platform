import axios from 'axios';

const ACCESS_TOKEN_KEY = 'iacp_access_token';
const REFRESH_TOKEN_KEY = 'iacp_refresh_token';
const USER_KEY = 'iacp_user';

export const tokenStore = {
  getAccess: () => localStorage.getItem(ACCESS_TOKEN_KEY),
  getRefresh: () => localStorage.getItem(REFRESH_TOKEN_KEY),
  getUser: () => {
    try {
      return JSON.parse(localStorage.getItem(USER_KEY) || 'null');
    } catch {
      return null;
    }
  },
  set: (access: string, refresh: string | null, user?: unknown) => {
    localStorage.setItem(ACCESS_TOKEN_KEY, access);
    if (refresh) localStorage.setItem(REFRESH_TOKEN_KEY, refresh);
    if (user) localStorage.setItem(USER_KEY, JSON.stringify(user));
  },
  clear: () => {
    localStorage.removeItem(ACCESS_TOKEN_KEY);
    localStorage.removeItem(REFRESH_TOKEN_KEY);
    localStorage.removeItem(USER_KEY);
  },
};

const api = axios.create({
  baseURL: '/api/v1',
  // 意图解析会同步调用 LLM，30s 容易超时
  timeout: 180000,
});

api.interceptors.request.use((config) => {
  const token = tokenStore.getAccess();
  if (token) {
    (config.headers as any).Authorization = `Bearer ${token}`;
  }
  return config;
});

let refreshPromise: Promise<string | null> | null = null;

async function refreshAccessToken(): Promise<string | null> {
  const refreshToken = tokenStore.getRefresh();
  if (!refreshToken) return null;
  if (!refreshPromise) {
    refreshPromise = axios
      .post('/api/v1/auth/refresh', { refresh_token: refreshToken })
      .then((res) => {
        tokenStore.set(res.data.access_token, res.data.refresh_token || null);
        return res.data.access_token as string;
      })
      .catch(() => null)
      .finally(() => {
        refreshPromise = null;
      });
  }
  return refreshPromise;
}

api.interceptors.response.use(
  (res) => res,
  async (err) => {
    const original: any = err.config;
    const url = typeof original?.url === 'string' ? original.url : '';
    // 登录/刷新/注销接口自身的 401 不触发刷新，避免循环
    const isAuthRequest = url.includes('/auth/');

    if (err.response?.status === 401 && original && !isAuthRequest) {
      if (!original._retry && tokenStore.getRefresh()) {
        original._retry = true;
        const newToken = await refreshAccessToken();
        if (newToken) {
          original.headers = original.headers || {};
          original.headers.Authorization = `Bearer ${newToken}`;
          return api(original);
        }
      }
      // 无 refresh token、刷新失败或重试后仍 401：清理登录态并回到登录页
      tokenStore.clear();
      if (!window.location.pathname.startsWith('/login')) {
        window.location.href = '/login';
      }
    }
    const msg = err.response?.data?.detail || err.message || '请求失败';
    console.error('[API Error]', msg);
    return Promise.reject(err);
  }
);

// ─── Auth ────────────────────────────────────────────────────────────

export const authApi = {
  login: (username: string, password: string) =>
    api.post('/auth/login', { username, password }).then((r) => {
      tokenStore.set(r.data.access_token, r.data.refresh_token, r.data.user);
      return r.data;
    }),
  register: (
    username: string,
    password: string,
    nickname?: string,
    bootstrapToken?: string,
  ) =>
    api
      .post(
        '/auth/register',
        { username, password, nickname: nickname || username },
        bootstrapToken ? { headers: { 'X-Bootstrap-Token': bootstrapToken } } : undefined,
      )
      .then((r) => {
        tokenStore.set(r.data.access_token, r.data.refresh_token, r.data.user);
        return r.data;
      }),
  logout: async () => {
    const refreshToken = tokenStore.getRefresh();
    try {
      if (refreshToken) await api.post('/auth/logout', { refresh_token: refreshToken });
    } finally {
      tokenStore.clear();
    }
  },
};

// ─── Agents ────────────────────────────────────────────────────────

export const agentApi = {
  list: (page = 1, pageSize = 50) => api.get('/agents', { params: { page, page_size: pageSize } }).then((r) => r.data),
  get: (id: string) => api.get(`/agents/${id}`).then((r) => r.data),
  create: (data: { name: string; type: string; model: string; api_format: string; api_key: string; description?: string; capabilities?: unknown[]; endpoint?: string }) =>
    api.post('/agents', data).then((r) => r.data),
  update: (id: string, data: { name?: string; type?: string; model?: string; api_format?: string; api_key?: string; description?: string; capabilities?: unknown[]; endpoint?: string }) =>
    api.put(`/agents/${id}`, data).then((r) => r.data),
  heartbeat: (id: string) => api.post(`/agents/${id}/heartbeat`).then((r) => r.data),
  delete: (id: string) => api.delete(`/agents/${id}`).then((r) => r.data),
};

// ─── Intents ────────────────────────────────────────────────────────

export const intentApi = {
  submit: (userInput: string, projectId?: string, newProjectName?: string) =>
    api.post('/intents', { user_input: userInput, project_id: projectId || null, new_project_name: newProjectName || null }).then((r) => r.data),
  list: (page = 1, pageSize = 50) => api.get('/intents', { params: { page, page_size: pageSize } }).then((r) => r.data),
  get: (id: string) => api.get(`/intents/${id}`).then((r) => r.data),
  delete: (id: string) => api.delete(`/intents/${id}`).then((r) => r.data),
};

// ─── Tasks ──────────────────────────────────────────────────────────

export const taskApi = {
  create: (intentId: string) => api.post('/tasks', { intent_id: intentId }).then((r) => r.data),
  list: (page = 1, pageSize = 50) => api.get('/tasks', { params: { page, page_size: pageSize } }).then((r) => r.data),
  get: (id: string) => api.get(`/tasks/${id}`).then((r) => r.data),
};

// ─── Executions ─────────────────────────────────────────────────────

export const executionApi = {
  start: (taskId: string) => api.post(`/executions/${taskId}/start`).then((r) => r.data),
  cancel: (taskId: string) => api.post(`/executions/${taskId}/cancel`).then((r) => r.data),
};

// ─── Config ─────────────────────────────────────────────────────────

export const configApi = {
  get: () => api.get('/config').then((r) => r.data),
  update: (mode: string) => api.put('/config', { mode }).then((r) => r.data),
  activateAll: () => api.post('/config/activate-all').then((r) => r.data),
};

// ─── Knowledge ──────────────────────────────────────────────────────

export const knowledgeApi = {
  stats: () => api.get('/knowledge/stats').then((r) => r.data),
  documents: (offset = 0, limit = 50) => api.get('/knowledge/documents', { params: { offset, limit } }).then((r) => r.data),
  search: (q: string, topK = 5, agentType?: string) =>
    api.get('/knowledge/search', { params: { q, top_k: topK, agent_type: agentType } }).then((r) => r.data),
  clear: () => api.post('/knowledge/clear').then((r) => r.data),
  organize: (topN = 10) => api.post('/knowledge/organize', { top_n: topN }).then((r) => r.data),
  articles: (offset = 0, limit = 50) => api.get('/knowledge/articles', { params: { offset, limit } }).then((r) => r.data),
  articleGet: (id: string) => api.get(`/knowledge/articles/${id}`).then((r) => r.data),
  articleDelete: (id: string) => api.delete(`/knowledge/articles/${id}`).then((r) => r.data),
  ontology: () => api.get('/knowledge/ontology').then((r) => r.data),
  ontologyCreate: (data: { name: string; definition?: string; synonyms?: string[]; domain?: string; parent_id?: string | null }) =>
    api.post('/knowledge/ontology', data).then((r) => r.data),
  query: (q: string, topK = 5) => api.get('/knowledge/query', { params: { q, top_k: topK } }).then((r) => r.data),
};

// ─── Health ─────────────────────────────────────────────────────────

export const healthApi = {
  check: () => api.get('/health').then((r) => r.data),
};

// ─── Messages ───────────────────────────────────────────────────────

export const messageApi = {
  list: (sessionId?: string, page = 1, pageSize = 50) =>
    api.get('/messages', { params: { session_id: sessionId, page, page_size: pageSize } }).then((r) => r.data),
};

// ─── Skills ─────────────────────────────────────────────────────────

export const skillApi = {
  list: () => api.get('/skills').then((r) => r.data),
  get: (id: string) => api.get(`/skills/${id}`).then((r) => r.data),
  create: (data: { name: string; display_name: string; description?: string; enabled?: boolean; content?: string; config?: Record<string, unknown> }) =>
    api.post('/skills', data).then((r) => r.data),
  update: (id: string, data: { display_name?: string; description?: string; enabled?: boolean; content?: string; config?: Record<string, unknown> }) =>
    api.put(`/skills/${id}`, data).then((r) => r.data),
  delete: (id: string) => api.delete(`/skills/${id}`).then((r) => r.data),
  toggle: (id: string) => api.post(`/skills/${id}/toggle`).then((r) => r.data),
  upload: (file: File) => {
    const formData = new FormData();
    formData.append('file', file);
    return api.post('/skills/upload', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    }).then((r) => r.data);
  },
};

// ─── Projects ────────────────────────────────────────────────────────

export const projectApi = {
  upload: (fileOrFiles: File | File[], name?: string, description?: string) => {
    const formData = new FormData();
    if (Array.isArray(fileOrFiles)) {
      fileOrFiles.forEach((f) => {
        const path = (f as any).webkitRelativePath || f.name;
        formData.append('files', f, path);
      });
    } else {
      const path = (fileOrFiles as any).webkitRelativePath || fileOrFiles.name;
      formData.append('file', fileOrFiles, path);
    }
    if (name) formData.append('name', name);
    if (description) formData.append('description', description);
    return api.post('/projects/upload', formData).then((r) => r.data);
  },
  list: (page = 1, pageSize = 50) => api.get('/projects', { params: { page, page_size: pageSize } }).then((r) => r.data),
  get: (id: string) => api.get(`/projects/${id}`).then((r) => r.data),
  rename: (id: string, name: string) => api.put(`/projects/${id}/name`, { name }).then((r) => r.data),
  tree: (id: string) => api.get(`/projects/${id}/tree`).then((r) => r.data),
  readFile: (projectId: string, filePath: string) =>
    api.get(`/projects/${projectId}/files/${filePath}`).then((r) => r.data),
  downloadFile: (projectId: string, filePath: string) =>
    api.get(`/projects/${projectId}/download/${filePath}`, { responseType: 'blob' })
      .then((r) => r.data as Blob),
  writeFile: (projectId: string, filePath: string, content: string) =>
    api.put(`/projects/${projectId}/files/${filePath}`, { content }).then((r) => r.data),
  delete: (id: string) => api.delete(`/projects/${id}`).then((r) => r.data),
};

// ─── WebSocket ──────────────────────────────────────────────────────

export function createStatusWebSocket(): WebSocket {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const token = tokenStore.getAccess();
  const wsUrl = `${protocol}//${window.location.host}/api/v1/ws`;
  // 通过子协议传递 token，避免出现在 URL 与访问日志中
  if (token) {
    return new WebSocket(wsUrl, ['iacp-auth', token]);
  }
  return new WebSocket(wsUrl);
}
