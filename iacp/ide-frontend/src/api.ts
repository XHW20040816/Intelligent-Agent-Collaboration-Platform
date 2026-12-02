import axios, { AxiosResponse } from 'axios';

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

const api = axios.create({ baseURL: '/api/v1', timeout: 30000 });

api.interceptors.request.use((config) => {
  const token = tokenStore.getAccess();
  if (token) {
    config.headers = config.headers || {};
    config.headers.Authorization = `Bearer ${token}`;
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
  (response) => response,
  async (error) => {
    const original: any = error?.config;
    const url = typeof original?.url === 'string' ? original.url : '';
    const isAuthRequest = url.includes('/auth/');

    if (error?.response?.status === 401 && original && !isAuthRequest) {
      if (!original._retry && tokenStore.getRefresh()) {
        original._retry = true;
        const newToken = await refreshAccessToken();
        if (newToken) {
          original.headers = original.headers || {};
          original.headers.Authorization = `Bearer ${newToken}`;
          return api(original);
        }
      }
      tokenStore.clear();
      if (!window.location.pathname.startsWith('/login')) {
        window.location.href = '/login';
      }
    }
    return Promise.reject(error);
  },
);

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
};

/** 保留路径分隔符，逐个编码片段，兼容 #、?、%、空格等字符。 */
function encodeFilePath(filePath: string): string {
  return filePath.split('/').map(encodeURIComponent).join('/');
}

export const projectApi = {
  list: (page = 1, pageSize = 200) =>
    api.get('/projects', { params: { page, page_size: pageSize } }).then((r: AxiosResponse) => r.data),
  get: (id: string) =>
    api.get(`/projects/${id}`).then((r: AxiosResponse) => r.data),
  tree: (id: string) =>
    api.get(`/projects/${id}/tree`).then((r: AxiosResponse) => r.data),
  readFile: (projectId: string, filePath: string) =>
    api.get(`/projects/${projectId}/files/${encodeFilePath(filePath)}`).then((r: AxiosResponse) => r.data),
  downloadFile: (projectId: string, filePath: string) =>
    api.get(`/projects/${projectId}/download/${encodeFilePath(filePath)}`, { responseType: 'blob' })
      .then((r: AxiosResponse) => r.data as Blob),
};
