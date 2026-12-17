import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import type { ReactNode } from 'react';
import ErrorBoundary from '../ErrorBoundary';
import { isChunkLoadError } from '../chunkError';

function Boom({ message }: { message?: string }): ReactNode {
  throw new Error(message ?? '');
}

function renderInBoundary(ui: ReactNode) {
  return render(
    <AntApp>
      <ErrorBoundary>{ui}</ErrorBoundary>
    </AntApp>,
  );
}

describe('ErrorBoundary', () => {
  const originalLocation = window.location;

  beforeEach(() => {
    // React 会把捕获到的异常再打一遍控制台，测试里静音避免噪音
    vi.spyOn(console, 'error').mockImplementation(() => {});
    Object.defineProperty(window, 'location', {
      configurable: true,
      writable: true,
      value: { ...originalLocation, reload: vi.fn(), href: originalLocation.href },
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    Object.defineProperty(window, 'location', {
      configurable: true,
      writable: true,
      value: originalLocation,
    });
  });

  it('子组件正常时原样渲染', () => {
    renderInBoundary(<div>正常内容</div>);
    expect(screen.getByText('正常内容')).toBeInTheDocument();
  });

  it('渲染异常时显示兜底页而不是白屏，并带出错误信息', () => {
    renderInBoundary(<Boom message="无法读取未定义的属性" />);

    expect(screen.getByText('页面出错了')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '刷新页面' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '返回首页' })).toBeInTheDocument();
    expect(screen.getByText(/无法读取未定义的属性/)).toBeInTheDocument();
  });

  it('错误没有 message 时回退成 String(error)，不至于显示空白', () => {
    renderInBoundary(<Boom />);
    expect(screen.getByText('页面出错了')).toBeInTheDocument();
    // Error('') 的 String 结果就是 "Error"，不能是空白
    expect(screen.getByText('Error')).toBeInTheDocument();
  });

  it('点刷新会整页重载，点返回首页会跳到 /dashboard', async () => {
    const user = userEvent.setup();
    renderInBoundary(<Boom message="炸了" />);

    await user.click(screen.getByRole('button', { name: '刷新页面' }));
    expect(window.location.reload).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole('button', { name: '返回首页' }));
    expect(window.location.href).toBe('/dashboard');
  });

  it('分包加载失败时提示资源已更新，只给重新加载', async () => {
    const user = userEvent.setup();
    renderInBoundary(
      <Boom message="Failed to fetch dynamically imported module: /assets/Tasks-abc123.js" />,
    );

    expect(screen.getByText('页面资源已更新')).toBeInTheDocument();
    // 资源失效跟页面逻辑无关，不该引导用户"返回首页"再点一遍
    expect(screen.queryByRole('button', { name: '返回首页' })).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '重新加载页面' }));
    expect(window.location.reload).toHaveBeenCalledTimes(1);
  });

  it('isChunkLoadError 覆盖主流浏览器的分包失败文案', () => {
    expect(isChunkLoadError({ name: 'ChunkLoadError', message: '' })).toBe(true);
    expect(isChunkLoadError({ name: 'ChunkLoadError' })).toBe(true);
    expect(isChunkLoadError(new Error('Failed to fetch dynamically imported module'))).toBe(true);
    expect(isChunkLoadError(new Error('error loading dynamically imported module'))).toBe(true);
    expect(isChunkLoadError(new Error('Importing a module script failed.'))).toBe(true);
    expect(isChunkLoadError(new Error('Loading chunk 12 failed'))).toBe(true);
    // 普通逻辑错误不能被误判成分包问题，否则用户会陷入刷新循环
    expect(isChunkLoadError(new Error('无法读取未定义的属性'))).toBe(false);
    expect(isChunkLoadError(null)).toBe(false);
    expect(isChunkLoadError({})).toBe(false);
  });
});
