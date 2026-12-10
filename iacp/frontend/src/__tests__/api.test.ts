import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { webcrypto } from 'node:crypto';

// mock axios：api.ts 模块加载时通过 axios.create 拿到私有实例，
// 同时用 axios.post 直连 /auth/refresh（不走实例）。这里同时打桩两者，
// 并把实例做成可调用函数，以便覆盖拦截器里的 api(config) 重试路径。
const { http, axiosPost } = vi.hoisted(() => {
  const instance = Object.assign(vi.fn(), {
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    delete: vi.fn(),
    interceptors: {
      request: { use: vi.fn() },
      response: { use: vi.fn() },
    },
    defaults: { headers: { common: {} } },
  });
  return { http: instance, axiosPost: vi.fn() };
});

vi.mock('axios', () => ({
  default: {
    create: vi.fn(() => http),
    post: axiosPost,
    get: vi.fn(),
    isCancel: vi.fn(() => false),
  },
}));

import {
  CHUNKED_UPLOAD_THRESHOLD,
  LONG_RUNNING_TIMEOUT,
  UPLOAD_CHUNK_SIZE,
  agentApi,
  authApi,
  configApi,
  createStatusWebSocket,
  executionApi,
  healthApi,
  intentApi,
  knowledgeApi,
  messageApi,
  permissionAdminApi,
  projectApi,
  skillApi,
  taskApi,
  tokenStore,
  uploadApi,
  userApi,
} from '../api';

interface AxiosErrorStub {
  config?: { url?: unknown; method?: string; _retry?: boolean; _networkRetry?: number };
  response?: { status: number; data?: { detail?: string } };
  message?: string;
}

const interceptorCalls = http.interceptors.response.use.mock.calls as unknown[][];
const onFulfilled = interceptorCalls[0][0] as (res: unknown) => unknown;
const onRejected = interceptorCalls[0][1] as (err: AxiosErrorStub) => Promise<unknown>;

// 假时钟逐测试递增 1 小时：既保证模块内 lastRefreshAt 过期，也避免测试间互相影响
let clock = Date.UTC(2030, 0, 1);

const MB = 1024 * 1024;

function lastArgs(fn: { mock: { calls: unknown[][] } }): unknown[] {
  const calls = fn.mock.calls;
  return calls[calls.length - 1];
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  http.mockReset();
  http.get.mockReset();
  http.post.mockReset();
  http.put.mockReset();
  http.delete.mockReset();
  axiosPost.mockReset();
  const ok = { data: {} };
  http.mockResolvedValue(ok);
  http.get.mockResolvedValue(ok);
  http.post.mockResolvedValue(ok);
  http.put.mockResolvedValue(ok);
  http.delete.mockResolvedValue(ok);
});

describe('导出的运行期常量', () => {
  it('长任务超时与分片参数固定', () => {
    expect(LONG_RUNNING_TIMEOUT).toBe(600000);
    expect(UPLOAD_CHUNK_SIZE).toBe(8 * MB);
    expect(CHUNKED_UPLOAD_THRESHOLD).toBe(20 * MB);
  });
});

describe('tokenStore', () => {
  it('getUser 解析本地用户快照', () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u1', username: 'admin' }));
    expect(tokenStore.getUser()).toEqual({ id: 'u1', username: 'admin' });
  });

  it('快照损坏时返回 null 而不是抛异常', () => {
    localStorage.setItem('iacp_user', '{oops');
    expect(tokenStore.getUser()).toBeNull();
  });

  it('set 无用户时不写快照，但会记录刷新时间', () => {
    tokenStore.set('a', 'r');
    expect(localStorage.getItem('iacp_user')).toBeNull();
  });

  it('setUser 单独写快照，clear 只清快照', () => {
    tokenStore.setUser({ id: 'u2' });
    expect(tokenStore.getUser()).toEqual({ id: 'u2' });
    tokenStore.clear();
    expect(tokenStore.getUser()).toBeNull();
  });
});

describe('authApi', () => {
  it('login 提交账号密码与设备号，并落用户快照', async () => {
    http.post.mockResolvedValueOnce({
      data: {
        access_token: 'a',
        refresh_token: 'r',
        user: { id: 'u1', username: 'admin' },
      },
    });
    const res = await authApi.login('admin', 'pw');
    expect(res.user.username).toBe('admin');
    expect(http.post).toHaveBeenCalledWith(
      '/auth/login',
      { username: 'admin', password: 'pw' },
      { headers: { 'X-Device-Id': expect.any(String) } },
    );
    expect(tokenStore.getUser()).toEqual({ id: 'u1', username: 'admin' });
    // 设备号已持久化，后续请求复用同一个值
    expect(localStorage.getItem('iacp_device_id')).toBeTruthy();
  });

  it('login 携带验证码与 MFA，并复用已存设备号', async () => {
    localStorage.setItem('iacp_device_id', 'dev-fixed');
    http.post.mockResolvedValueOnce({
      data: { access_token: 'a', refresh_token: null, user: { id: 'u' } },
    });
    await authApi.login('u', 'p', { captcha_id: 'c1', captcha_answer: '42' }, '123456');
    expect(http.post).toHaveBeenCalledWith(
      '/auth/login',
      { username: 'u', password: 'p', captcha_id: 'c1', captcha_answer: '42', mfa_code: '123456' },
      { headers: { 'X-Device-Id': 'dev-fixed' } },
    );
  });

  it('没有 crypto.randomUUID 时设备号退化为时间戳随机串', async () => {
    vi.stubGlobal('crypto', {});
    await authApi.login('u', 'p');
    vi.unstubAllGlobals();
    const config = lastArgs(http.post)[2] as { headers: Record<string, string> };
    expect(config.headers['X-Device-Id']).toMatch(/^[0-9a-z]+-[0-9a-z]+$/);
  });

  it('captcha / mfaStatus / mfaSetup / mfaEnable / mfaDisable / changePassword', async () => {
    http.get.mockResolvedValueOnce({ data: { captcha_id: 'c', image: 'i', expires_in: 60 } });
    expect(await authApi.captcha()).toEqual({ captcha_id: 'c', image: 'i', expires_in: 60 });
    expect(http.get).toHaveBeenLastCalledWith('/auth/captcha');

    http.get.mockResolvedValueOnce({ data: { enabled: true } });
    expect(await authApi.mfaStatus()).toEqual({ enabled: true });
    expect(http.get).toHaveBeenLastCalledWith('/auth/mfa/status');

    http.post.mockResolvedValueOnce({ data: { secret: 's' } });
    expect(await authApi.mfaSetup()).toEqual({ secret: 's' });
    expect(http.post).toHaveBeenLastCalledWith('/auth/mfa/setup');

    http.post.mockResolvedValueOnce({ data: { enabled: true } });
    expect(await authApi.mfaEnable('123456')).toEqual({ enabled: true });
    expect(http.post).toHaveBeenLastCalledWith('/auth/mfa/enable', { code: '123456' });

    http.post.mockResolvedValueOnce({ data: { enabled: false } });
    expect(await authApi.mfaDisable('654321')).toEqual({ enabled: false });
    expect(http.post).toHaveBeenLastCalledWith('/auth/mfa/disable', { code: '654321' });

    http.post.mockResolvedValueOnce({ data: { ok: true } });
    expect(await authApi.changePassword('old', 'new')).toEqual({ ok: true });
    expect(http.post).toHaveBeenLastCalledWith('/auth/change-password', {
      current_password: 'old',
      new_password: 'new',
    });
  });

  it('register 默认昵称为用户名、邮箱为空，且不带 bootstrap 头', async () => {
    http.post.mockResolvedValueOnce({
      data: { access_token: 'a', refresh_token: 'r', user: { id: 'u' } },
    });
    await authApi.register('bob', 'pw');
    expect(http.post).toHaveBeenCalledWith(
      '/auth/register',
      { username: 'bob', password: 'pw', nickname: 'bob', email: '' },
      undefined,
    );
    expect(tokenStore.getUser()).toEqual({ id: 'u' });
  });

  it('register 支持显式昵称/邮箱与 bootstrap token', async () => {
    http.post.mockResolvedValueOnce({
      data: { access_token: 'a', refresh_token: 'r', user: { id: 'u' } },
    });
    await authApi.register('bob', 'pw', 'Bob', 'boot-1', 'b@example.com');
    expect(http.post).toHaveBeenCalledWith(
      '/auth/register',
      { username: 'bob', password: 'pw', nickname: 'Bob', email: 'b@example.com' },
      { headers: { 'X-Bootstrap-Token': 'boot-1' } },
    );
  });

  it('logout 成功时清理本地快照', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u1' }));
    await authApi.logout();
    expect(http.post).toHaveBeenCalledWith('/auth/logout', {});
    expect(tokenStore.getUser()).toBeNull();
  });

  it('logout 请求失败也清理本地快照，并把错误抛给调用方', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u1' }));
    http.post.mockRejectedValueOnce(new Error('network'));
    await expect(authApi.logout()).rejects.toThrow('network');
    expect(tokenStore.getUser()).toBeNull();
  });
});

describe('agentApi', () => {
  it('list 支持默认与自定义分页', async () => {
    http.get.mockResolvedValueOnce({ data: { items: [] } });
    expect(await agentApi.list()).toEqual({ items: [] });
    expect(http.get).toHaveBeenLastCalledWith('/agents', { params: { page: 1, page_size: 50 } });

    http.get.mockResolvedValueOnce({ data: { items: [1] } });
    await agentApi.list(2, 10);
    expect(http.get).toHaveBeenLastCalledWith('/agents', { params: { page: 2, page_size: 10 } });
  });

  it('get/create/update/delete 走对应 REST 路径', async () => {
    http.get.mockResolvedValueOnce({ data: { id: 'a1' } });
    expect(await agentApi.get('a1')).toEqual({ id: 'a1' });
    expect(http.get).toHaveBeenLastCalledWith('/agents/a1');

    const payload = { name: 'n', type: 't', model: 'm', api_format: 'openai', api_key: 'k' };
    http.post.mockResolvedValueOnce({ data: { id: 'a2' } });
    expect(await agentApi.create(payload)).toEqual({ id: 'a2' });
    expect(http.post).toHaveBeenLastCalledWith('/agents/mine', payload);

    http.put.mockResolvedValueOnce({ data: { id: 'a1', name: 'x' } });
    expect(await agentApi.update('a1', { name: 'x' })).toEqual({ id: 'a1', name: 'x' });
    expect(http.put).toHaveBeenLastCalledWith('/agents/a1', { name: 'x' });

    http.delete.mockResolvedValueOnce({ data: { ok: true } });
    expect(await agentApi.delete('a1')).toEqual({ ok: true });
    expect(http.delete).toHaveBeenLastCalledWith('/agents/a1');
  });

  it('失败原样抛给调用方', async () => {
    http.get.mockRejectedValueOnce(new Error('500'));
    await expect(agentApi.get('a1')).rejects.toThrow('500');
  });
});

describe('intentApi', () => {
  it('首次提交生成幂等键暂存 sessionStorage，成功后清除', async () => {
    http.post.mockResolvedValueOnce({ data: { id: 'i1' } });
    expect(await intentApi.submit('做个网站')).toEqual({ id: 'i1' });
    const [url, body, config] = lastArgs(http.post) as [
      string,
      Record<string, unknown>,
      { headers: Record<string, string>; timeout: number },
    ];
    expect(url).toBe('/intents');
    expect(body).toEqual({ user_input: '做个网站', project_id: null, new_project_name: null });
    expect(config.timeout).toBe(LONG_RUNNING_TIMEOUT);
    expect(config.headers['Idempotency-Key']).toBeTruthy();
    expect(sessionStorage.getItem('iacp_pending_intent')).toBeNull();
  });

  it('失败后保留 pending，重试复用同一幂等键', async () => {
    http.post.mockRejectedValueOnce(new Error('timeout'));
    await expect(intentApi.submit('需求A', 'p1', '项目A')).rejects.toThrow('timeout');
    const stored = JSON.parse(sessionStorage.getItem('iacp_pending_intent') || 'null') as {
      key: string;
      input: string;
    };
    expect(stored.input).toBe('需求A');

    http.post.mockResolvedValueOnce({ data: { id: 'i2' } });
    await intentApi.submit('需求A', 'p1', '项目A');
    const firstKey = (lastArgs(http.post)[2] as { headers: Record<string, string> }).headers[
      'Idempotency-Key'
    ];
    expect(firstKey).toBe(stored.key);
    expect(lastArgs(http.post)[1]).toEqual({
      user_input: '需求A',
      project_id: 'p1',
      new_project_name: '项目A',
    });
  });

  it('pending 超过 10 分钟则换新键', async () => {
    sessionStorage.setItem(
      'iacp_pending_intent',
      JSON.stringify({ key: 'old', input: '需求A', at: Date.now() - 11 * 60 * 1000 }),
    );
    await intentApi.submit('需求A');
    expect(
      (lastArgs(http.post)[2] as { headers: Record<string, string> }).headers['Idempotency-Key'],
    ).not.toBe('old');
  });

  it('pending 输入不同也换新键', async () => {
    sessionStorage.setItem(
      'iacp_pending_intent',
      JSON.stringify({ key: 'old', input: '别的需求', at: Date.now() }),
    );
    await intentApi.submit('需求A');
    expect(
      (lastArgs(http.post)[2] as { headers: Record<string, string> }).headers['Idempotency-Key'],
    ).not.toBe('old');
  });

  it('sessionStorage 中的 pending 损坏时忽略并重新生成', async () => {
    sessionStorage.setItem('iacp_pending_intent', '{bad');
    await intentApi.submit('需求B');
    expect(
      (lastArgs(http.post)[2] as { headers: Record<string, string> }).headers['Idempotency-Key'],
    ).toBeTruthy();
  });

  it('没有 crypto.randomUUID 时退化为时间戳键', async () => {
    vi.stubGlobal('crypto', {});
    await intentApi.submit('需求C');
    vi.unstubAllGlobals();
    const key = (lastArgs(http.post)[2] as { headers: Record<string, string> }).headers[
      'Idempotency-Key'
    ];
    expect(key).toMatch(/^[0-9a-z]+-[0-9a-z]+$/);
  });

  it('list/get/delete', async () => {
    http.get.mockResolvedValueOnce({ data: { items: [] } });
    expect(await intentApi.list()).toEqual({ items: [] });
    expect(http.get).toHaveBeenLastCalledWith('/intents', { params: { page: 1, page_size: 50 } });

    http.get.mockResolvedValueOnce({ data: { id: 'i1' } });
    expect(await intentApi.get('i1')).toEqual({ id: 'i1' });
    expect(http.get).toHaveBeenLastCalledWith('/intents/i1');

    http.delete.mockResolvedValueOnce({ data: { ok: true } });
    expect(await intentApi.delete('i1')).toEqual({ ok: true });
    expect(http.delete).toHaveBeenLastCalledWith('/intents/i1');
  });
});

describe('taskApi / executionApi / configApi', () => {
  it('taskApi.create 默认 flash，可指定 pro', async () => {
    await taskApi.create('i1');
    expect(http.post).toHaveBeenLastCalledWith('/tasks', {
      intent_id: 'i1',
      runtime_profile: 'flash',
    });
    await taskApi.create('i1', 'pro');
    expect(http.post).toHaveBeenLastCalledWith('/tasks', {
      intent_id: 'i1',
      runtime_profile: 'pro',
    });
  });

  it('taskApi start/list/get', async () => {
    http.post.mockResolvedValueOnce({ data: { ok: true } });
    expect(await taskApi.start('t1')).toEqual({ ok: true });
    expect(http.post).toHaveBeenLastCalledWith('/executions/t1/start');

    http.get.mockResolvedValueOnce({ data: { items: [] } });
    await taskApi.list();
    expect(http.get).toHaveBeenLastCalledWith('/tasks', { params: { page: 1, page_size: 50 } });

    http.get.mockResolvedValueOnce({ data: { id: 't1' } });
    expect(await taskApi.get('t1')).toEqual({ id: 't1' });
    expect(http.get).toHaveBeenLastCalledWith('/tasks/t1');
  });

  it('executionApi start/cancel/resume', async () => {
    await executionApi.start('t1');
    expect(http.post).toHaveBeenLastCalledWith('/executions/t1/start');
    await executionApi.cancel('t1');
    expect(http.post).toHaveBeenLastCalledWith('/executions/t1/cancel');
    await executionApi.resume('t1');
    expect(http.post).toHaveBeenLastCalledWith('/executions/t1/resume');
  });

  it('configApi.activateAll', async () => {
    http.post.mockResolvedValueOnce({ data: { activated: 3 } });
    expect(await configApi.activateAll()).toEqual({ activated: 3 });
    expect(http.post).toHaveBeenLastCalledWith('/config/activate-all');
  });
});

describe('knowledgeApi', () => {
  it('stats/documents/search/clear/organize', async () => {
    http.get.mockResolvedValueOnce({ data: { total: 1 } });
    expect(await knowledgeApi.stats()).toEqual({ total: 1 });
    expect(http.get).toHaveBeenLastCalledWith('/knowledge/stats');

    await knowledgeApi.documents();
    expect(http.get).toHaveBeenLastCalledWith('/knowledge/documents', {
      params: { offset: 0, limit: 50 },
    });
    await knowledgeApi.documents(10, 20);
    expect(http.get).toHaveBeenLastCalledWith('/knowledge/documents', {
      params: { offset: 10, limit: 20 },
    });

    await knowledgeApi.search('q');
    expect(http.get).toHaveBeenLastCalledWith('/knowledge/search', {
      params: { q: 'q', top_k: 5, agent_type: undefined },
    });
    await knowledgeApi.search('q', 3, 'dev');
    expect(http.get).toHaveBeenLastCalledWith('/knowledge/search', {
      params: { q: 'q', top_k: 3, agent_type: 'dev' },
    });

    await knowledgeApi.clear();
    expect(http.post).toHaveBeenLastCalledWith('/knowledge/clear');

    await knowledgeApi.organize();
    expect(http.post).toHaveBeenLastCalledWith(
      '/knowledge/organize',
      { top_n: 10 },
      { timeout: LONG_RUNNING_TIMEOUT },
    );
    await knowledgeApi.organize(20);
    expect(http.post).toHaveBeenLastCalledWith(
      '/knowledge/organize',
      { top_n: 20 },
      { timeout: LONG_RUNNING_TIMEOUT },
    );
  });

  it('articles/articleGet/articleDelete/ontology/ontologyCreate/query', async () => {
    await knowledgeApi.articles();
    expect(http.get).toHaveBeenLastCalledWith('/knowledge/articles', {
      params: { offset: 0, limit: 50 },
    });

    http.get.mockResolvedValueOnce({ data: { id: 'a1' } });
    expect(await knowledgeApi.articleGet('a1')).toEqual({ id: 'a1' });
    expect(http.get).toHaveBeenLastCalledWith('/knowledge/articles/a1');

    http.delete.mockResolvedValueOnce({ data: { ok: true } });
    expect(await knowledgeApi.articleDelete('a1')).toEqual({ ok: true });
    expect(http.delete).toHaveBeenLastCalledWith('/knowledge/articles/a1');

    http.get.mockResolvedValueOnce({ data: { items: [] } });
    expect(await knowledgeApi.ontology()).toEqual({ items: [] });
    expect(http.get).toHaveBeenLastCalledWith('/knowledge/ontology');

    http.post.mockResolvedValueOnce({ data: { id: 'c1' } });
    expect(await knowledgeApi.ontologyCreate({ name: '概念' })).toEqual({ id: 'c1' });
    expect(http.post).toHaveBeenLastCalledWith('/knowledge/ontology', { name: '概念' });

    await knowledgeApi.query('q');
    expect(http.get).toHaveBeenLastCalledWith('/knowledge/query', { params: { q: 'q', top_k: 5 } });
    await knowledgeApi.query('q', 8);
    expect(http.get).toHaveBeenLastCalledWith('/knowledge/query', { params: { q: 'q', top_k: 8 } });
  });
});

describe('healthApi / messageApi', () => {
  it('healthApi.check/details', async () => {
    http.get.mockResolvedValueOnce({ data: { status: 'ok' } });
    expect(await healthApi.check()).toEqual({ status: 'ok' });
    expect(http.get).toHaveBeenLastCalledWith('/health');

    http.get.mockResolvedValueOnce({ data: { database: 'ok' } });
    expect(await healthApi.details()).toEqual({ database: 'ok' });
    expect(http.get).toHaveBeenLastCalledWith('/system/health');
  });

  it('messageApi.list 支持默认与指定会话', async () => {
    await messageApi.list();
    expect(http.get).toHaveBeenLastCalledWith('/messages', {
      params: { session_id: undefined, page: 1, page_size: 50 },
    });
    await messageApi.list('s1', 2, 10);
    expect(http.get).toHaveBeenLastCalledWith('/messages', {
      params: { session_id: 's1', page: 2, page_size: 10 },
    });
  });

  it('messageApi.groups/group', async () => {
    http.get.mockResolvedValueOnce({ data: { items: [] } });
    expect(await messageApi.groups()).toEqual({ items: [] });
    expect(http.get).toHaveBeenLastCalledWith('/messages/groups');

    http.get.mockResolvedValueOnce({ data: { id: 'g1' } });
    expect(await messageApi.group('g1')).toEqual({ id: 'g1' });
    expect(http.get).toHaveBeenLastCalledWith('/messages/groups/g1');
  });
});

describe('skillApi', () => {
  it('列表/触发词/详情/创建/更新/删除/toggle', async () => {
    http.get.mockResolvedValueOnce({ data: { items: [] } });
    expect(await skillApi.list()).toEqual({ items: [] });
    expect(http.get).toHaveBeenLastCalledWith('/skills');

    http.get.mockResolvedValueOnce({ data: { items: [] } });
    expect(await skillApi.triggers()).toEqual({ items: [] });
    expect(http.get).toHaveBeenLastCalledWith('/skills/triggers');

    http.get.mockResolvedValueOnce({ data: { id: 's1' } });
    expect(await skillApi.get('s1')).toEqual({ id: 's1' });
    expect(http.get).toHaveBeenLastCalledWith('/skills/s1');

    const createPayload = { name: 'n', display_name: 'N' };
    http.post.mockResolvedValueOnce({ data: { id: 's1' } });
    expect(await skillApi.create(createPayload)).toEqual({ id: 's1' });
    expect(http.post).toHaveBeenLastCalledWith('/skills', createPayload);

    http.put.mockResolvedValueOnce({ data: { ok: true } });
    expect(await skillApi.update('s1', { enabled: false })).toEqual({ ok: true });
    expect(http.put).toHaveBeenLastCalledWith('/skills/s1', { enabled: false });

    http.delete.mockResolvedValueOnce({ data: { ok: true } });
    expect(await skillApi.delete('s1')).toEqual({ ok: true });
    expect(http.delete).toHaveBeenLastCalledWith('/skills/s1');

    http.post.mockResolvedValueOnce({ data: { enabled: true } });
    expect(await skillApi.toggle('s1')).toEqual({ enabled: true });
    expect(http.post).toHaveBeenLastCalledWith('/skills/s1/toggle');
  });

  it('upload 以 multipart 提交文件', async () => {
    http.post.mockResolvedValueOnce({ data: { id: 's1' } });
    const file = new File(['abc'], 'demo.md', { type: 'text/markdown' });
    expect(await skillApi.upload(file)).toEqual({ id: 's1' });
    const [url, body, config] = lastArgs(http.post) as [string, FormData, unknown];
    expect(url).toBe('/skills/upload');
    expect(body.get('file')).toBeInstanceOf(File);
    expect(config).toEqual({ headers: { 'Content-Type': 'multipart/form-data' } });
  });
});

describe('projectApi', () => {
  it('upload 单文件保留相对路径并附带名称/描述', async () => {
    http.post.mockResolvedValueOnce({ data: { id: 'p1' } });
    const file = new File(['a'], 'index.html');
    Object.defineProperty(file, 'webkitRelativePath', { value: 'src/index.html' });
    expect(await projectApi.upload(file, '站点', '说明')).toEqual({ id: 'p1' });
    const body = lastArgs(http.post)[1] as FormData;
    expect((body.get('file') as File).name).toBe('src/index.html');
    expect(body.get('name')).toBe('站点');
    expect(body.get('description')).toBe('说明');
  });

  it('upload 多文件逐个 append，未传名称/描述时省略字段', async () => {
    http.post.mockResolvedValueOnce({ data: { id: 'p2' } });
    const a = new File(['a'], 'a.txt');
    const b = new File(['b'], 'b.txt');
    Object.defineProperty(b, 'webkitRelativePath', { value: 'dir/b.txt' });
    await projectApi.upload([a, b]);
    const body = lastArgs(http.post)[1] as FormData;
    const files = body.getAll('files') as File[];
    expect(files.map((f) => f.name)).toEqual(['a.txt', 'dir/b.txt']);
    expect(body.get('name')).toBeNull();
    expect(body.get('description')).toBeNull();
  });

  it('文件路径按段编码，保留分隔符', async () => {
    http.get.mockResolvedValueOnce({ data: { content: 'x' } });
    expect(await projectApi.readFile('p1', 'src/my dir/a#b?.ts')).toEqual({ content: 'x' });
    expect(http.get).toHaveBeenLastCalledWith('/projects/p1/files/src/my%20dir/a%23b%3F.ts');

    http.get.mockResolvedValueOnce({ data: new Blob(['x']) });
    await projectApi.downloadFile('p1', 'a b.txt');
    expect(http.get).toHaveBeenLastCalledWith('/projects/p1/download/a%20b.txt', {
      responseType: 'blob',
    });

    http.put.mockResolvedValueOnce({ data: { ok: true } });
    expect(await projectApi.writeFile('p1', 'a/b c.txt', 'hi')).toEqual({ ok: true });
    expect(http.put).toHaveBeenLastCalledWith('/projects/p1/files/a/b%20c.txt', { content: 'hi' });
  });

  it('list/get/rename/tree/verify/delete', async () => {
    http.get.mockResolvedValueOnce({ data: { items: [] } });
    await projectApi.list();
    expect(http.get).toHaveBeenLastCalledWith('/projects', { params: { page: 1, page_size: 50 } });

    http.get.mockResolvedValueOnce({ data: { id: 'p1' } });
    expect(await projectApi.get('p1')).toEqual({ id: 'p1' });
    expect(http.get).toHaveBeenLastCalledWith('/projects/p1');

    http.put.mockResolvedValueOnce({ data: { ok: true } });
    expect(await projectApi.rename('p1', '新名字')).toEqual({ ok: true });
    expect(http.put).toHaveBeenLastCalledWith('/projects/p1/name', { name: '新名字' });

    http.get.mockResolvedValueOnce({ data: { files: [] } });
    expect(await projectApi.tree('p1')).toEqual({ files: [] });
    expect(http.get).toHaveBeenLastCalledWith('/projects/p1/tree');

    http.post.mockResolvedValueOnce({ data: { ok: true } });
    expect(await projectApi.verify('p1')).toEqual({ ok: true });
    expect(http.post).toHaveBeenLastCalledWith('/projects/p1/verify');

    http.delete.mockResolvedValueOnce({ data: { ok: true } });
    expect(await projectApi.delete('p1')).toEqual({ ok: true });
    expect(http.delete).toHaveBeenLastCalledWith('/projects/p1');
  });
});

describe('userApi', () => {
  it('me/list 默认分页', async () => {
    http.get.mockResolvedValueOnce({ data: { id: 'u1' } });
    expect(await userApi.me()).toEqual({ id: 'u1' });
    expect(http.get).toHaveBeenLastCalledWith('/users/me');

    http.get.mockResolvedValueOnce({ data: { items: [], total: 0 } });
    await userApi.list();
    expect(http.get).toHaveBeenLastCalledWith('/users', { params: { page: 1, page_size: 20 } });
  });

  it('状态/角色/密码重置/通知邮箱', async () => {
    http.get.mockResolvedValueOnce({ data: { id: 'u1' } });
    expect(await userApi.get('u1')).toEqual({ id: 'u1' });
    expect(http.get).toHaveBeenLastCalledWith('/users/u1');

    await userApi.updateStatus('u1', 'disabled');
    expect(http.put).toHaveBeenLastCalledWith('/users/u1/status', { status: 'disabled' });

    await userApi.updateRole('u1', 'admin');
    expect(http.put).toHaveBeenLastCalledWith('/users/u1/role', { role: 'admin' });

    http.post.mockResolvedValueOnce({ data: { temporary_password: 'tp' } });
    expect(await userApi.resetPassword('u1')).toEqual({ temporary_password: 'tp' });
    expect(http.post).toHaveBeenLastCalledWith('/users/u1/reset-password');

    http.put.mockResolvedValueOnce({ data: { id: 'u1', email: 'a@b.c' } });
    expect(await userApi.setNotificationEmail('a@b.c')).toEqual({ id: 'u1', email: 'a@b.c' });
    expect(http.put).toHaveBeenLastCalledWith('/users/me/notification-email', { email: 'a@b.c' });
  });

  it('roles/createRole/deleteRole', async () => {
    http.get.mockResolvedValueOnce({ data: { items: [], assignable: [] } });
    expect(await userApi.roles()).toEqual({ items: [], assignable: [] });
    expect(http.get).toHaveBeenLastCalledWith('/roles');

    await userApi.createRole('ops', '运维', ['read']);
    expect(http.post).toHaveBeenLastCalledWith('/roles', {
      name: 'ops',
      label: '运维',
      permissions: ['read'],
    });

    http.delete.mockResolvedValueOnce({ data: { ok: true } });
    expect(await userApi.deleteRole('ops')).toEqual({ ok: true });
    expect(http.delete).toHaveBeenLastCalledWith('/roles/ops');
  });
});

describe('permissionAdminApi', () => {
  it('权限点增删查（resource 默认空串）', async () => {
    http.get.mockResolvedValueOnce({ data: { items: [] } });
    expect(await permissionAdminApi.listPoints()).toEqual({ items: [] });
    expect(http.get).toHaveBeenLastCalledWith('/admin/permissions');

    http.post.mockResolvedValueOnce({ data: { key: 'k' } });
    expect(await permissionAdminApi.upsertPoint('k', '标签')).toEqual({ key: 'k' });
    expect(http.post).toHaveBeenLastCalledWith('/admin/permissions', {
      key: 'k',
      label: '标签',
      resource: '',
    });

    http.delete.mockResolvedValueOnce({ data: { ok: true } });
    expect(await permissionAdminApi.deletePoint('k')).toEqual({ ok: true });
    expect(http.delete).toHaveBeenLastCalledWith('/admin/permissions/k');
  });

  it('路径规则增删查', async () => {
    http.get.mockResolvedValueOnce({ data: { items: [] } });
    expect(await permissionAdminApi.listPathRules()).toEqual({ items: [] });
    expect(http.get).toHaveBeenLastCalledWith('/admin/path-rules');

    const rule = { prefix: '/api/x', method_scope: 'GET' as const, permission: 'read' };
    http.post.mockResolvedValueOnce({ data: { id: 'r1', ...rule } });
    expect(await permissionAdminApi.upsertPathRule(rule)).toMatchObject({ id: 'r1' });
    expect(http.post).toHaveBeenLastCalledWith('/admin/path-rules', rule);

    http.delete.mockResolvedValueOnce({ data: { ok: true } });
    expect(await permissionAdminApi.deletePathRule('r1')).toEqual({ ok: true });
    expect(http.delete).toHaveBeenLastCalledWith('/admin/path-rules/r1');
  });
});

describe('uploadApi.status / abort', () => {
  it('查询与中止上传会话', async () => {
    http.get.mockResolvedValueOnce({ data: { status: 'uploading' } });
    expect(await uploadApi.status('s1')).toEqual({ status: 'uploading' });
    expect(http.get).toHaveBeenLastCalledWith('/uploads/s1');

    http.post.mockResolvedValueOnce({ data: { ok: true } });
    expect(await uploadApi.abort('s1')).toEqual({ ok: true });
    expect(http.post).toHaveBeenLastCalledWith('/uploads/s1/abort');
  });
});

describe('uploadApi.chunkedUpload（分片上传/断点续传）', () => {
  function makeFile(sizeMb: number, name = 'big-app.zip'): File {
    const bytes = new Uint8Array(sizeMb * MB);
    bytes[0] = 0x50;
    return new File([bytes], name, { type: 'application/zip', lastModified: 1700000000000 });
  }

  function storeSession(file: File, id: string, totalSize = file.size) {
    localStorage.setItem(
      'iacp_chunk_upload_sessions',
      JSON.stringify({
        [`${file.name}:${file.size}:${file.lastModified}`]: {
          id,
          fingerprint: `${file.name}:${file.size}:${file.lastModified}`,
          filename: file.name,
          totalSize,
          chunkSize: 8 * MB,
          savedAt: Date.now(),
        },
      }),
    );
  }

  function mockBackend(sessionId: string, initExtra: Record<string, unknown> = {}) {
    http.post.mockImplementation((url: string) => {
      if (url === '/uploads/init') {
        return Promise.resolve({
          data: { id: sessionId, received_chunks: [], ...initExtra },
        });
      }
      if (url.endsWith('/complete')) {
        return Promise.resolve({
          data: {
            session: { id: sessionId, filename: 'big-app.zip', status: 'completed' },
            project_id: 'proj-9',
          },
        });
      }
      return Promise.resolve({ data: {} });
    });
    http.put.mockResolvedValue({ data: {} });
  }

  async function sha256Hex(buf: ArrayBuffer): Promise<string> {
    const digest = await webcrypto.subtle.digest('SHA-256', buf);
    return Array.from(new Uint8Array(digest))
      .map((b) => b.toString(16).padStart(2, '0'))
      .join('');
  }

  beforeEach(() => {
    vi.useRealTimers();
    // jsdom 的 crypto 没有 subtle，用 Node webcrypto 提供真实 SHA-256
    vi.stubGlobal('crypto', webcrypto);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('按 8MB 分片上传，init 声明整文件 sha256，完成后清理本地断点', async () => {
    const file = makeFile(17); // 17MB -> 3 片
    mockBackend('sess-1');
    const res = await uploadApi.chunkedUpload(file);

    expect(http.post).toHaveBeenCalledWith(
      '/uploads/init',
      expect.objectContaining({
        filename: 'big-app.zip',
        total_size: 17 * MB,
        total_chunks: 3,
        chunk_size: 8 * MB,
      }),
    );
    const initPayload = http.post.mock.calls.find((c) => c[0] === '/uploads/init')?.[1] as {
      sha256?: string;
    };
    expect(initPayload.sha256).toBe(await sha256Hex(await file.arrayBuffer()));
    expect(http.put).toHaveBeenCalledTimes(3);
    expect(http.post).toHaveBeenCalledWith('/uploads/sess-1/complete', {}, { signal: undefined });
    expect(res).toMatchObject({ project_id: 'proj-9', resumed: false, received_before: 0 });
    expect(localStorage.getItem('iacp_chunk_upload_sessions') || '{}').not.toContain('sess-1');
  });

  it('单片携带 sha256 头与 Content-Type，透传 signal', async () => {
    const file = makeFile(9);
    mockBackend('sess-2');
    const controller = new AbortController();
    await uploadApi.chunkedUpload(file, { signal: controller.signal });

    const [url, body, config] = http.put.mock.calls[0] as [
      string,
      ArrayBuffer,
      { headers: Record<string, string>; signal: AbortSignal },
    ];
    expect(url).toBe('/uploads/sess-2/chunks/0');
    expect(body).toBeInstanceOf(ArrayBuffer);
    expect(body.byteLength).toBe(8 * MB);
    expect(config.headers['Content-Type']).toBe('application/octet-stream');
    expect(config.headers['X-Chunk-Sha256']).toBe(await sha256Hex(body));
    expect(config.signal).toBe(controller.signal);
  });

  it('断点续传：服务端已收分片被跳过并上报进度', async () => {
    const file = makeFile(17);
    storeSession(file, 'sess-keep');
    http.get.mockResolvedValueOnce({
      data: {
        id: 'sess-keep',
        status: 'uploading',
        total_size: file.size,
        received_chunks: [0],
      },
    });
    mockBackend('sess-keep');

    const progress: Array<[number, number]> = [];
    const res = await uploadApi.chunkedUpload(file, {
      onProgress: (received, total) => progress.push([received, total]),
    });

    expect(res).toMatchObject({ resumed: true, received_before: 1 });
    expect(http.post).not.toHaveBeenCalledWith('/uploads/init', expect.anything());
    expect(http.put).toHaveBeenCalledTimes(2);
    expect(progress[0]).toEqual([1, 3]);
    expect(progress[progress.length - 1]).toEqual([3, 3]);
  });

  it('服务端会话状态非 uploading 时重新 init', async () => {
    const file = makeFile(9);
    storeSession(file, 'sess-old');
    http.get.mockResolvedValueOnce({
      data: { id: 'sess-old', status: 'completed', total_size: file.size },
    });
    mockBackend('sess-new');

    const res = await uploadApi.chunkedUpload(file);
    expect(http.post).toHaveBeenCalledWith(
      '/uploads/init',
      expect.objectContaining({ filename: file.name }),
    );
    expect(res).toMatchObject({ resumed: false, received_before: 0 });
    expect(http.put).toHaveBeenCalledTimes(2);
  });

  it('服务端会话大小不一致时重新 init', async () => {
    const file = makeFile(9);
    storeSession(file, 'sess-old');
    http.get.mockResolvedValueOnce({
      data: { id: 'sess-old', status: 'uploading', total_size: file.size + 1 },
    });
    mockBackend('sess-new');

    await uploadApi.chunkedUpload(file);
    expect(http.post).toHaveBeenCalledWith('/uploads/init', expect.anything());
  });

  it('查询会话失败（已过期）时重新 init', async () => {
    const file = makeFile(9);
    storeSession(file, 'sess-dead');
    http.get.mockRejectedValueOnce(new Error('404'));
    mockBackend('sess-new');

    const res = await uploadApi.chunkedUpload(file);
    expect(res.resumed).toBe(false);
    expect(http.post).toHaveBeenCalledWith('/uploads/init', expect.anything());
  });

  it('本地记录文件大小不符时不查询服务端', async () => {
    const file = makeFile(9);
    storeSession(file, 'sess-other', file.size + 5);
    mockBackend('sess-new');
    await uploadApi.chunkedUpload(file);
    expect(http.get).not.toHaveBeenCalled();
  });

  it('本地记录损坏时视为无记录', async () => {
    localStorage.setItem('iacp_chunk_upload_sessions', '{bad');
    mockBackend('sess-new');
    const res = await uploadApi.chunkedUpload(makeFile(1));
    expect(res.project_id).toBe('proj-9');
  });

  it('init 未返回 received_chunks 时按空数组处理', async () => {
    mockBackend('sess-nochunks');
    http.post.mockImplementationOnce(() => Promise.resolve({ data: { id: 'sess-nochunks' } }));
    const res = await uploadApi.chunkedUpload(makeFile(1));
    expect(res.received_before).toBe(0);
    expect(http.put).toHaveBeenCalledTimes(1);
  });

  it('续传会话未返回 received_chunks 时从零开始补片', async () => {
    const file = makeFile(9);
    storeSession(file, 'sess-keep');
    http.get.mockResolvedValueOnce({
      data: { id: 'sess-keep', status: 'uploading', total_size: file.size },
    });
    mockBackend('sess-keep');
    const res = await uploadApi.chunkedUpload(file);
    expect(res).toMatchObject({ resumed: false, received_before: 0 });
    expect(http.put).toHaveBeenCalledTimes(2);
  });

  it('清理 7 天前的本地会话记录，保留近期记录', async () => {
    localStorage.setItem(
      'iacp_chunk_upload_sessions',
      JSON.stringify({
        'old:1:1': {
          id: 'old',
          fingerprint: 'old:1:1',
          filename: 'old',
          totalSize: 1,
          chunkSize: 8 * MB,
          savedAt: Date.now() - 8 * 24 * 3600 * 1000,
        },
        'recent:1:1': {
          id: 'recent',
          fingerprint: 'recent:1:1',
          filename: 'recent',
          totalSize: 1,
          chunkSize: 8 * MB,
          savedAt: Date.now() - 24 * 3600 * 1000,
        },
      }),
    );
    mockBackend('sess-p');
    await uploadApi.chunkedUpload(makeFile(1));
    const stored = JSON.parse(localStorage.getItem('iacp_chunk_upload_sessions') || '{}') as Record<
      string,
      unknown
    >;
    expect(stored['old:1:1']).toBeUndefined();
    expect(stored['recent:1:1']).toBeDefined();
  });

  it('signal 已中止时不发分片，保留断点记录', async () => {
    const file = makeFile(9);
    mockBackend('sess-abort');
    const controller = new AbortController();
    controller.abort();

    await expect(
      uploadApi.chunkedUpload(file, { signal: controller.signal }),
    ).rejects.toMatchObject({
      name: 'AbortError',
    });
    expect(http.put).not.toHaveBeenCalled();
    expect(localStorage.getItem('iacp_chunk_upload_sessions')).toContain(file.name);
  });
});

describe('createStatusWebSocket', () => {
  class FakeWebSocket {
    url: string;
    constructor(url: string) {
      this.url = url;
    }
  }

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('http 页面使用 ws:// 并与后端同源', () => {
    vi.stubGlobal('WebSocket', FakeWebSocket);
    const ws = createStatusWebSocket() as unknown as FakeWebSocket;
    expect(ws.url).toBe('ws://localhost:3000/api/v1/ws');
  });

  it('https 页面切换为 wss://', () => {
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('window', { location: { protocol: 'https:', host: 'app.example.com' } });
    const ws = createStatusWebSocket() as unknown as FakeWebSocket;
    expect(ws.url).toBe('wss://app.example.com/api/v1/ws');
  });
});

describe('响应拦截器：弱网重试与错误归一化', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    clock += 3600 * 1000;
    vi.setSystemTime(clock);
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('成功响应原样透传', () => {
    const res = { data: { ok: true } };
    expect(onFulfilled(res)).toBe(res);
  });

  it('GET 网络层失败按 400ms 退避重试一次', async () => {
    http.mockResolvedValueOnce({ data: { ok: 1 } });
    const config = { url: '/agents', method: 'get' };
    const pending = onRejected({ config, message: 'Network Error' });
    await vi.advanceTimersByTimeAsync(400);
    await expect(pending).resolves.toEqual({ data: { ok: 1 } });
    expect(http).toHaveBeenCalledWith(config);
    expect(config).toMatchObject({ _networkRetry: 1 });
  });

  it('第二次失败按 800ms 再退避，达到 2 次后不再重试', async () => {
    http.mockResolvedValueOnce({ data: { ok: 2 } });
    const config = { url: '/agents', method: 'get', _networkRetry: 1 };
    const pending = onRejected({ config, message: 'Network Error' });
    await vi.advanceTimersByTimeAsync(800);
    await expect(pending).resolves.toEqual({ data: { ok: 2 } });
    expect(config._networkRetry).toBe(2);
  });

  it('502/503/504 网关错误同样重试', async () => {
    http.mockResolvedValueOnce({ data: { ok: 3 } });
    const config = { url: '/projects', method: 'get' };
    const pending = onRejected({ config, response: { status: 503, data: {} } });
    await vi.advanceTimersByTimeAsync(400);
    await expect(pending).resolves.toEqual({ data: { ok: 3 } });
  });

  it('两次重试后仍失败：记录 detail 并原样 reject', async () => {
    const err = {
      config: { url: '/x', method: 'get', _networkRetry: 2 },
      response: { status: 502, data: { detail: '网关错误' } },
      message: 'boom',
    };
    await expect(onRejected(err)).rejects.toBe(err);
    expect(vi.mocked(console.error)).toHaveBeenCalledWith('[API Error]', '网关错误');
  });

  it('非 502/503/504 的 GET 失败不重试', async () => {
    const err = {
      config: { url: '/x', method: 'get' },
      response: { status: 500, data: {} },
      message: 'boom',
    };
    await expect(onRejected(err)).rejects.toBe(err);
    expect(http).not.toHaveBeenCalled();
    expect(vi.mocked(console.error)).toHaveBeenCalledWith('[API Error]', 'boom');
  });

  it('非幂等 POST 失败不重试', async () => {
    const err = { config: { url: '/x', method: 'post' }, message: 'Network Error' };
    await expect(onRejected(err)).rejects.toBe(err);
    expect(http).not.toHaveBeenCalled();
  });

  it('请求未带 method 时按 GET 处理（缺省分支）', async () => {
    http.mockResolvedValueOnce({ data: { ok: 4 } });
    const config = { url: '/x' };
    const pending = onRejected({ config, message: 'Network Error' });
    await vi.advanceTimersByTimeAsync(400);
    await expect(pending).resolves.toEqual({ data: { ok: 4 } });
  });

  it('登录/注册等 auth 接口失败不重试', async () => {
    const err = { config: { url: '/auth/login', method: 'get' }, message: 'Network Error' };
    await expect(onRejected(err)).rejects.toBe(err);
    expect(http).not.toHaveBeenCalled();
  });

  it('没有 config 的错误走兜底文案', async () => {
    const err = { message: '' };
    await expect(onRejected(err)).rejects.toBe(err);
    expect(vi.mocked(console.error)).toHaveBeenCalledWith('[API Error]', '请求失败');
  });
});

describe('响应拦截器：401 静默续期', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    clock += 3600 * 1000;
    vi.setSystemTime(clock);
    http.mockResolvedValue({ data: { ok: 1 } });
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('有本地登录态时静默刷新 Cookie 并重试原请求', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u1' }));
    axiosPost.mockResolvedValueOnce({ status: 200 });
    const config = { url: '/agents', method: 'get', _retry: false };

    await expect(
      onRejected({ config, message: '401', response: { status: 401, data: {} } }),
    ).resolves.toEqual({ data: { ok: 1 } });
    expect(axiosPost).toHaveBeenCalledWith(
      '/api/v1/auth/refresh',
      { refresh_token: '' },
      { withCredentials: true },
    );
    expect(http).toHaveBeenCalledWith(config);
    expect(config._retry).toBe(true);
  });

  it('刷新返回非 200 视为失败：清理登录态并跳转登录页', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u1' }));
    axiosPost.mockResolvedValueOnce({ status: 500 });
    const fakeWindow = { location: { pathname: '/dashboard', href: '/dashboard' } };
    vi.stubGlobal('window', fakeWindow);

    const err = { config: { url: '/projects', method: 'get' }, message: '401' };
    await expect(onRejected({ ...err, response: { status: 401, data: {} } })).rejects.toBeTruthy();
    expect(tokenStore.getUser()).toBeNull();
    expect(fakeWindow.location.href).toBe('/login');
  });

  it('刷新请求抛错也按失败处理，已在登录页时不重复跳转', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u1' }));
    axiosPost.mockRejectedValueOnce(new Error('network'));
    const fakeWindow = { location: { pathname: '/login', href: '/login?from=x' } };
    vi.stubGlobal('window', fakeWindow);

    await expect(
      onRejected({
        config: { url: '/projects', method: 'get' },
        response: { status: 401, data: {} },
      }),
    ).rejects.toBeTruthy();
    expect(tokenStore.getUser()).toBeNull();
    expect(fakeWindow.location.href).toBe('/login?from=x');
  });

  it('无本地登录态时不刷新，直接清理并跳转', async () => {
    axiosPost.mockResolvedValue({ status: 200 });
    const fakeWindow = { location: { pathname: '/tasks', href: '/tasks' } };
    vi.stubGlobal('window', fakeWindow);

    await expect(
      onRejected({
        config: { url: '/tasks', method: 'get' },
        response: { status: 401, data: { detail: 'unauthorized' } },
      }),
    ).rejects.toBeTruthy();
    expect(axiosPost).not.toHaveBeenCalled();
    expect(fakeWindow.location.href).toBe('/login');
  });

  it('已重试过的 401 不再刷新，避免循环', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u1' }));
    const fakeWindow = { location: { pathname: '/login', href: '/login' } };
    vi.stubGlobal('window', fakeWindow);

    await expect(
      onRejected({
        config: { url: '/tasks', method: 'get', _retry: true },
        response: { status: 401, data: {} },
      }),
    ).rejects.toBeTruthy();
    expect(axiosPost).not.toHaveBeenCalled();
  });

  it('登录接口自身的 401 不刷新也不清登录态', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u1' }));
    await expect(
      onRejected({
        config: { url: '/auth/login', method: 'post' },
        response: { status: 401, data: { detail: 'bad' } },
        message: '401',
      }),
    ).rejects.toBeTruthy();
    expect(axiosPost).not.toHaveBeenCalled();
    expect(tokenStore.getUser()).toEqual({ id: 'u1' });
  });
});

describe('ensureFreshAccessToken 与跨标签页刷新锁', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    clock += 3600 * 1000;
    vi.setSystemTime(clock);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('无本地登录态直接返回 false', async () => {
    await expect(tokenStore.ensureFreshAccessToken()).resolves.toBe(false);
    expect(axiosPost).not.toHaveBeenCalled();
  });

  it('10 分钟内刚刷新过则直接放行', async () => {
    tokenStore.set('a', 'r', { id: 'u' });
    await expect(tokenStore.ensureFreshAccessToken()).resolves.toBe(true);
    expect(axiosPost).not.toHaveBeenCalled();
  });

  it('刷新成功返回 true，冷却期内不再请求', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u' }));
    axiosPost.mockResolvedValue({ status: 200 });
    await expect(tokenStore.ensureFreshAccessToken()).resolves.toBe(true);
    await expect(tokenStore.ensureFreshAccessToken()).resolves.toBe(true);
    expect(axiosPost).toHaveBeenCalledTimes(1);
  });

  it('刷新返回非 200 视为失败', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u' }));
    axiosPost.mockResolvedValue({ status: 500 });
    await expect(tokenStore.ensureFreshAccessToken()).resolves.toBe(false);
  });

  it('并发调用复用同一个刷新 Promise，只发一次请求', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u' }));
    let resolvePost: ((value: { status: number }) => void) | undefined;
    axiosPost.mockImplementation(
      () =>
        new Promise<{ status: number }>((resolve) => {
          resolvePost = resolve;
        }),
    );

    const first = tokenStore.ensureFreshAccessToken();
    await Promise.resolve();
    const second = tokenStore.ensureFreshAccessToken();
    expect(resolvePost).toBeTypeOf('function');
    resolvePost?.({ status: 200 });

    await expect(first).resolves.toBe(true);
    await expect(second).resolves.toBe(true);
    expect(axiosPost).toHaveBeenCalledTimes(1);
  });

  it('其他标签页持锁时等待其完成，锁释放后返回 true', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u' }));
    localStorage.setItem(
      'iacp_refresh_lock',
      JSON.stringify({ owner: 'other-tab', at: Date.now() }),
    );

    const pending = tokenStore.ensureFreshAccessToken();
    await vi.advanceTimersByTimeAsync(150);
    expect(axiosPost).not.toHaveBeenCalled();

    localStorage.removeItem('iacp_refresh_lock');
    await vi.advanceTimersByTimeAsync(150);
    await expect(pending).resolves.toBe(true);
    expect(axiosPost).not.toHaveBeenCalled();
  });

  it('等锁超时后返回 true，交给调用方重试', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u' }));
    localStorage.setItem(
      'iacp_refresh_lock',
      JSON.stringify({ owner: 'other-tab', at: Date.now() }),
    );

    const pending = tokenStore.ensureFreshAccessToken();
    await vi.advanceTimersByTimeAsync(3200);
    await expect(pending).resolves.toBe(true);
    expect(axiosPost).not.toHaveBeenCalled();
  });

  it('锁已过期时抢占并刷新，成功后释放锁', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u' }));
    localStorage.setItem(
      'iacp_refresh_lock',
      JSON.stringify({ owner: 'stale-tab', at: Date.now() - 30_000 }),
    );
    axiosPost.mockResolvedValueOnce({ status: 200 });

    await expect(tokenStore.ensureFreshAccessToken()).resolves.toBe(true);
    expect(axiosPost).toHaveBeenCalledTimes(1);
    expect(localStorage.getItem('iacp_refresh_lock')).toBeNull();
  });

  it('锁内容损坏时视为无锁并照常刷新', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u' }));
    localStorage.setItem('iacp_refresh_lock', '{bad');
    axiosPost.mockResolvedValueOnce({ status: 200 });

    await expect(tokenStore.ensureFreshAccessToken()).resolves.toBe(true);
    expect(axiosPost).toHaveBeenCalledTimes(1);
  });

  it('锁字段类型非法时视为无锁', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ id: 'u' }));
    localStorage.setItem('iacp_refresh_lock', JSON.stringify({ owner: 1, at: 'x' }));
    axiosPost.mockResolvedValueOnce({ status: 200 });

    await expect(tokenStore.ensureFreshAccessToken()).resolves.toBe(true);
    expect(axiosPost).toHaveBeenCalledTimes(1);
  });

  function stubStorage() {
    const map = new Map<string, string>();
    const state = { failSet: false, failRemove: false };
    const storage = {
      getItem: (key: string) => (map.has(key) ? (map.get(key) as string) : null),
      setItem: (key: string, value: string) => {
        if (state.failSet) throw new Error('quota');
        map.set(key, value);
      },
      removeItem: (key: string) => {
        if (state.failRemove) throw new Error('denied');
        map.delete(key);
      },
      clear: () => map.clear(),
      key: (index: number) => Array.from(map.keys())[index] ?? null,
      get length() {
        return map.size;
      },
    };
    vi.stubGlobal('localStorage', storage);
    return { storage, state };
  }

  it('写锁失败（隐私模式）时退化为单页刷新', async () => {
    const { storage, state } = stubStorage();
    storage.setItem('iacp_user', JSON.stringify({ id: 'u' }));
    state.failSet = true;
    axiosPost.mockResolvedValueOnce({ status: 200 });

    await expect(tokenStore.ensureFreshAccessToken()).resolves.toBe(true);
    expect(axiosPost).toHaveBeenCalledTimes(1);
  });

  it('删除锁失败不影响刷新结果', async () => {
    const { storage, state } = stubStorage();
    storage.setItem('iacp_user', JSON.stringify({ id: 'u' }));
    state.failRemove = true;
    axiosPost.mockResolvedValueOnce({ status: 200 });

    await expect(tokenStore.ensureFreshAccessToken()).resolves.toBe(true);
    expect(axiosPost).toHaveBeenCalledTimes(1);
  });

  it('锁属于其他标签页时不越权删除', async () => {
    const { storage, state } = stubStorage();
    storage.setItem('iacp_user', JSON.stringify({ id: 'u' }));
    storage.setItem(
      'iacp_refresh_lock',
      JSON.stringify({ owner: 'other-tab', at: Date.now() - 30_000 }),
    );
    state.failSet = true;
    axiosPost.mockResolvedValueOnce({ status: 200 });

    await expect(tokenStore.ensureFreshAccessToken()).resolves.toBe(true);
    expect(storage.getItem('iacp_refresh_lock')).not.toBeNull();
  });
});
