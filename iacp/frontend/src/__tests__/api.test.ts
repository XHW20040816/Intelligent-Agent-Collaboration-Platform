import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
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
  auditApi,
  authApi,
  configApi,
  conflictApi,
  createStatusWebSocket,
  executionApi,
  fetchAllPages,
  healthApi,
  intentApi,
  knowledgeApi,
  messageApi,
  opsApi,
  permissionAdminApi,
  proApi,
  projectApi,
  skillApi,
  storageAdminApi,
  taskApi,
  teamApi,
  tokenStore,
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

describe('fetchAllPages', () => {
  it('逐页拉取直到不足一页，返回完整数据', async () => {
    const fetchPage = vi
      .fn()
      .mockResolvedValueOnce(Array.from({ length: 200 }, (_, i) => i))
      .mockResolvedValueOnce([200, 201]);

    const all = await fetchAllPages<number>(fetchPage);

    expect(all).toHaveLength(202);
    expect(fetchPage).toHaveBeenNthCalledWith(1, 1, 200);
    expect(fetchPage).toHaveBeenNthCalledWith(2, 2, 200);
  });

  it('空页立即停止，不产生额外请求', async () => {
    const fetchPage = vi.fn().mockResolvedValueOnce([]);

    await expect(fetchAllPages(fetchPage)).resolves.toEqual([]);
    expect(fetchPage).toHaveBeenCalledTimes(1);
  });
});

describe('新增接口契约（恢复码 / 运维 / Pro）', () => {
  it('恢复码生成、余量查询与恢复登录', async () => {
    http.post.mockResolvedValueOnce({ data: { codes: ['c1'], count: 1 } });
    await expect(authApi.generateRecoveryCodes()).resolves.toEqual({ codes: ['c1'], count: 1 });
    expect(http.post).toHaveBeenCalledWith('/auth/recovery-codes');

    http.get.mockResolvedValueOnce({ data: { remaining: 3 } });
    await expect(authApi.recoveryCodesStatus()).resolves.toEqual({ remaining: 3 });
    expect(http.get).toHaveBeenCalledWith('/auth/recovery-codes/status');

    http.post.mockResolvedValueOnce({
      data: { access_token: 'a', refresh_token: 'r', user: { id: 'u9' } },
    });
    await authApi.recoveryLogin('u', 'p', 'code');
    const args = lastArgs(http.post) as [
      string,
      Record<string, unknown>,
      { headers: Record<string, string> },
    ];
    expect(args[0]).toBe('/auth/totp/recovery');
    expect(args[1]).toEqual({ username: 'u', password: 'p', recovery_code: 'code' });
    expect(args[2].headers['X-Device-Id']).toBeTruthy();
    expect(tokenStore.getUser()?.id).toBe('u9');
  });

  it('管理员注册全局智能体并单条审批', async () => {
    const payload = {
      name: 'global',
      type: 'assistant',
      model: 'gpt',
      api_format: 'openai',
      api_key: 'k',
    };
    await agentApi.createGlobal(payload);
    expect(http.post).toHaveBeenCalledWith('/agents', payload);

    await agentApi.approve('a1');
    expect(http.post).toHaveBeenCalledWith('/agents/a1/approve');
  });

  it('托管进程查询、启动与停止', async () => {
    await agentApi.runtime('a1');
    expect(http.get).toHaveBeenCalledWith('/agents/a1/runtime');

    await agentApi.startRuntime('a1');
    expect(http.post).toHaveBeenCalledWith('/agents/a1/runtime/start', null, {
      timeout: LONG_RUNNING_TIMEOUT,
    });

    await agentApi.stopRuntime('a1');
    expect(http.post).toHaveBeenCalledWith('/agents/a1/runtime/stop');
  });

  it('审计列表、链校验与按保留期清理', async () => {
    await auditApi.list({ page: 2, page_size: 10, action: 'agent.start', actor_id: 'u1' });
    expect(http.get).toHaveBeenCalledWith('/audit-logs', {
      params: { page: 2, page_size: 10, action: 'agent.start', actor_id: 'u1' },
    });

    await auditApi.verifyChain(2000);
    expect(http.get).toHaveBeenCalledWith('/audit-logs/chain/verify', {
      params: { limit: 2000 },
      timeout: LONG_RUNNING_TIMEOUT,
    });

    await auditApi.purge(180);
    expect(http.post).toHaveBeenCalledWith('/audit-logs/purge', null, {
      params: { days: 180 },
    });
  });

  it('知识图谱追溯、关联、文件影响与重建', async () => {
    await knowledgeApi.graphTrace('a b', 2);
    expect(http.get).toHaveBeenCalledWith('/knowledge/graph/concepts/a%20b', {
      params: { depth: 2 },
    });

    await knowledgeApi.graphProject('p1');
    expect(http.get).toHaveBeenCalledWith('/knowledge/graph/projects/p1');

    await knowledgeApi.graphTask('t1');
    expect(http.get).toHaveBeenCalledWith('/knowledge/graph/tasks/t1');

    await knowledgeApi.graphRebuild();
    expect(http.post).toHaveBeenCalledWith('/knowledge/graph/rebuild', undefined, {
      timeout: LONG_RUNNING_TIMEOUT,
    });

    await knowledgeApi.graphRelated('a', 'b');
    expect(http.get).toHaveBeenCalledWith('/knowledge/graph/related', {
      params: { concept_a: 'a', concept_b: 'b', depth: 4 },
    });

    await knowledgeApi.graphFileImpact('src/a.ts');
    expect(http.get).toHaveBeenCalledWith('/knowledge/graph/files/impact', {
      params: { path: 'src/a.ts' },
    });
  });

  it('文章可见性更新与质量报告', async () => {
    const patch = vi.fn().mockResolvedValue({ data: { id: 'k1', visibility: 'team' } });
    (http as unknown as { patch: typeof patch }).patch = patch;

    await knowledgeApi.articleVisibility('k1', { visibility: 'team', team_id: 't1' });
    expect(patch).toHaveBeenCalledWith('/knowledge/articles/k1', {
      visibility: 'team',
      team_id: 't1',
    });

    await knowledgeApi.quality(800);
    expect(http.get).toHaveBeenCalledWith('/knowledge/quality', { params: { limit: 800 } });
  });

  it('项目 ACL 读取、授权、撤销与所有权转交', async () => {
    await projectApi.acl('p1');
    expect(http.get).toHaveBeenCalledWith('/projects/p1/acl');

    const grant = { grantee_type: 'user' as const, grantee_id: 'u2', perm: 'write' };
    await projectApi.grantAcl('p1', grant);
    expect(http.post).toHaveBeenCalledWith('/projects/p1/acl', grant);

    await projectApi.revokeAcl('p1', 'acl1');
    expect(http.delete).toHaveBeenCalledWith('/projects/p1/acl/acl1');

    await projectApi.transfer('p1', 'u2');
    expect(http.post).toHaveBeenCalledWith('/projects/p1/transfer', { new_owner_id: 'u2' });
  });

  it('用户团队分配与自定义角色编辑', async () => {
    await userApi.updateTeam('u1', null);
    expect(http.put).toHaveBeenCalledWith('/users/u1/team', { team_id: null });

    await userApi.updateRoleDef('auditor', '审计员', ['audit:read']);
    expect(http.put).toHaveBeenCalledWith('/roles/auditor', {
      name: 'auditor',
      label: '审计员',
      permissions: ['audit:read'],
    });
  });

  it('团队列表、创建与删除', async () => {
    await teamApi.list();
    expect(http.get).toHaveBeenCalledWith('/teams');

    await teamApi.create('研发部', '负责研发');
    expect(http.post).toHaveBeenCalledWith('/teams', { name: '研发部', description: '负责研发' });

    await teamApi.remove('t1');
    expect(http.delete).toHaveBeenCalledWith('/teams/t1');
  });

  it('存储运维六端点', async () => {
    await storageAdminApi.trash();
    expect(http.get).toHaveBeenCalledWith('/admin/storage/trash');

    await storageAdminApi.trashObject('a/b.txt');
    expect(http.post).toHaveBeenCalledWith('/admin/storage/trash', { key: 'a/b.txt' });

    await storageAdminApi.restore('a/b.txt');
    expect(http.post).toHaveBeenCalledWith('/admin/storage/restore', { key: 'a/b.txt' });

    await storageAdminApi.purge();
    expect(http.post).toHaveBeenCalledWith('/admin/storage/purge');

    await storageAdminApi.lifecycle(30);
    expect(http.post).toHaveBeenCalledWith('/admin/storage/lifecycle', { days: 30 });

    await storageAdminApi.health();
    expect(http.get).toHaveBeenCalledWith('/admin/storage/health');
  });

  it('竞速冲突列表与裁决', async () => {
    await conflictApi.list('pending', 2, 10);
    expect(http.get).toHaveBeenCalledWith('/admin/race-conflicts', {
      params: { status: 'pending', page: 2, page_size: 10 },
    });

    await conflictApi.resolve('c1', 'winner');
    expect(http.post).toHaveBeenCalledWith('/admin/race-conflicts/c1/resolve', {
      resolution: 'winner',
    });
  });

  it('Pro 多轮规划与文档生成', async () => {
    await proApi.draftPlan('主题', '背景', 5);
    expect(http.post).toHaveBeenCalledWith(
      '/pro/plans/draft',
      { topic: '主题', context: '背景', max_rounds: 5 },
      { timeout: LONG_RUNNING_TIMEOUT },
    );

    await proApi.generateDocument('需求', '背景', 'a.docx');
    expect(http.post).toHaveBeenCalledWith(
      '/pro/documents/generate',
      { description: '需求', context: '背景', filename: 'a.docx' },
      { timeout: LONG_RUNNING_TIMEOUT },
    );

    // 未指定文件名时不发送 filename 字段
    await proApi.generateDocument('需求');
    const args = lastArgs(http.post) as [string, Record<string, unknown>];
    expect(args[1]).toEqual({ description: '需求', context: '' });
  });

  it('运行指标', async () => {
    await opsApi.metrics();
    expect(http.get).toHaveBeenCalledWith('/ops/metrics');
  });
});
