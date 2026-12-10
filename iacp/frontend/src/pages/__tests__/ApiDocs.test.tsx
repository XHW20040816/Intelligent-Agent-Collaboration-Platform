import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import ApiDocs from '../ApiDocs';

const fetchMock = vi.fn();

const OPENAPI_DOC = {
  paths: {
    '/api/v1/agents': {
      get: {
        summary: 'OA 智能体列表',
        parameters: [
          { in: 'query', name: 'page' },
          { in: 'query', name: 'page_size' },
          { in: 'query' },
          { in: 'path', name: 'agent_id' },
          { name: 'anonymous' },
        ],
      },
      post: {
        summary: 'OA 注册智能体',
        requestBody: { content: { 'multipart/form-data': {} } },
      },
      'x-custom': { summary: '不是 HTTP 方法，应被过滤' },
    },
    '/api/v1/projects/upload': {
      post: {
        summary: 'OA 上传项目',
        requestBody: { content: { 'multipart/form-data': {} } },
      },
    },
    '/api/v1/foo': {
      put: {
        summary: 'OA foo put',
        requestBody: { content: { 'application/json': {} } },
      },
      patch: { description: '多行描述\n第二行不应展示' },
      delete: { tags: ['自定义标签'] },
      head: {},
      options: { requestBody: { content: { 'text/plain': {} } } },
    },
    '/api/v1/knowledge/search': { get: { summary: 'OA 语义检索' } },
    '/api/v1/knowledge/organize': {
      post: {
        summary: 'OA 整理知识',
        requestBody: { content: { 'application/json': {} } },
      },
    },
    '/api/v1/auth/login': { post: {} },
    '/api/v1/export': {
      post: {
        summary: 'OA 导出',
        requestBody: { content: { 'text/plain': {}, 'text/csv': {} } },
      },
    },
    '/api/v1/new/upload': {
      post: {
        summary: 'OA 新上传接口',
        requestBody: { content: { 'multipart/form-data': {} } },
      },
    },
  },
};

function okResponse(doc: unknown) {
  return { ok: true, json: async () => doc };
}

function renderApiDocs() {
  return render(
    <AntApp>
      <ApiDocs />
    </AntApp>,
  );
}

describe('API 文档页', () => {
  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it('OpenAPI 加载成功后按文档生成接口列表与参数列', async () => {
    fetchMock.mockResolvedValue(okResponse(OPENAPI_DOC));
    renderApiDocs();

    expect(
      await screen.findByText('共 14 个接口 · 列表由后端 OpenAPI 实时生成'),
    ).toBeInTheDocument();
    // 静态清单命中时优先使用中文说明
    expect(screen.getByText('获取智能体列表')).toBeInTheDocument();
    // OpenAPI 独有路径使用 summary / description / tags / 兜底文案
    expect(screen.getByText('OA foo put')).toBeInTheDocument();
    expect(screen.getByText('多行描述')).toBeInTheDocument();
    expect(screen.getByText('自定义标签')).toBeInTheDocument();
    expect(screen.getByText(/text\/plain \| text\/csv/)).toBeInTheDocument();
    // json body / multipart / 静态 body / 无参数四条渲染分支
    expect(screen.getAllByText('JSON Body').length).toBeGreaterThan(0);
    expect(screen.getAllByText(/^multipart\/form-data/).length).toBeGreaterThan(0);
    expect(screen.getByText('{top_n}')).toBeInTheDocument();
    expect(screen.getByText('{username, password}')).toBeInTheDocument();
    expect(screen.getAllByText('-').length).toBeGreaterThan(0);
    // 自定义方法 OPTIONS 走默认颜色分支
    expect(screen.getByText('OPTIONS')).toBeInTheDocument();
    expect(screen.getByText('HEAD')).toBeInTheDocument();
    expect(screen.queryByText('不是 HTTP 方法，应被过滤')).not.toBeInTheDocument();
  });

  it('可切换到 Swagger UI 并切换全屏高度，再切回接口列表', async () => {
    fetchMock.mockResolvedValue(okResponse(OPENAPI_DOC));
    const user = userEvent.setup();
    renderApiDocs();
    await screen.findByText(/列表由后端 OpenAPI 实时生成/);

    await user.click(screen.getByText('Swagger UI'));
    const iframe = await screen.findByTitle('Swagger UI');
    expect(iframe.getAttribute('src')).toContain('/docs');
    expect(iframe.getAttribute('style')).toContain('600px');

    await user.click(screen.getByRole('button', { name: /expand/ }));
    expect(iframe.getAttribute('style')).toContain('220px');
    await user.click(screen.getByRole('button', { name: /compress/ }));
    expect(iframe.getAttribute('style')).toContain('600px');

    await user.click(screen.getByText('接口列表'));
    expect(screen.queryByTitle('Swagger UI')).not.toBeInTheDocument();
    expect(screen.getByText('数据模型一览')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /新窗口打开 Swagger/ }).getAttribute('href')).toContain(
      '/docs',
    );
    expect(screen.getByRole('link', { name: /OpenAPI JSON/ }).getAttribute('href')).toContain(
      '/openapi.json',
    );
  });

  it('OpenAPI 文档缺少 paths 时仅展示 WebSocket 接口', async () => {
    fetchMock.mockResolvedValue(okResponse({}));
    renderApiDocs();

    expect(
      await screen.findByText('共 1 个接口 · 列表由后端 OpenAPI 实时生成'),
    ).toBeInTheDocument();
    expect(screen.getByText('WebSocket 实时推送')).toBeInTheDocument();
  });

  it('未配置后端地址时使用相对路径请求与展示链接', async () => {
    vi.stubEnv('VITE_BACKEND_ORIGIN', '');
    vi.resetModules();
    const { default: ReloadedApiDocs } = await import('../ApiDocs');
    fetchMock.mockResolvedValue(okResponse(OPENAPI_DOC));

    render(
      <AntApp>
        <ReloadedApiDocs />
      </AntApp>,
    );

    expect(await screen.findByText(/列表由后端 OpenAPI 实时生成/)).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith('/openapi.json');
    expect(screen.getByRole('link', { name: /OpenAPI JSON/ })).toHaveAttribute(
      'href',
      '/openapi.json',
    );
  });

  it('OpenAPI 返回非成功状态时回退静态清单并提示', async () => {
    fetchMock.mockResolvedValue({ ok: false, json: async () => ({}) });
    renderApiDocs();

    expect(
      await screen.findByText('共 58 个接口 · OpenAPI 加载失败，当前显示静态路由清单'),
    ).toBeInTheDocument();
    expect(screen.getByText('获取用户列表')).toBeInTheDocument();
  });

  it('OpenAPI 请求失败时回退静态清单并提示', async () => {
    fetchMock.mockRejectedValue(new Error('network down'));
    renderApiDocs();

    expect(
      await screen.findByText('共 58 个接口 · OpenAPI 加载失败，当前显示静态路由清单'),
    ).toBeInTheDocument();
  });

  it('请求未返回即卸载时不再写入状态', async () => {
    let resolveFetch: (value: unknown) => void = () => {};
    fetchMock.mockReturnValue(
      new Promise((resolve) => {
        resolveFetch = resolve;
      }),
    );
    const { unmount } = renderApiDocs();
    unmount();

    resolveFetch(okResponse(OPENAPI_DOC));
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.queryByText(/列表由后端 OpenAPI 实时生成/)).not.toBeInTheDocument();
  });

  it('请求未返回即卸载且请求失败时不再提示错误', async () => {
    let rejectFetch: (reason?: unknown) => void = () => {};
    fetchMock.mockReturnValue(
      new Promise((_resolve, reject) => {
        rejectFetch = reject;
      }),
    );
    const { unmount } = renderApiDocs();
    unmount();

    rejectFetch(new Error('late failure'));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.queryByText(/OpenAPI 加载失败/)).not.toBeInTheDocument();
  });
});
