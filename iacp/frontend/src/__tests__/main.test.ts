import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import React from 'react';

const mocks = vi.hoisted(() => ({
  render: vi.fn(),
  createRoot: vi.fn(),
}));

vi.mock('react-dom/client', () => ({
  default: { createRoot: mocks.createRoot },
  createRoot: mocks.createRoot,
}));
// 入口只关心挂载动作，App 用轻量占位隔离路由与页面依赖
vi.mock('../App', () => ({ default: () => React.createElement('div', null, 'mocked-app') }));
// antd 的完整组件库与本用例无关，透传组件即可，避免收集阶段开销
vi.mock('antd', () => ({
  ConfigProvider: ({ children }: { children: React.ReactNode }) =>
    React.createElement(React.Fragment, null, children),
  App: ({ children }: { children: React.ReactNode }) =>
    React.createElement(React.Fragment, null, children),
  theme: { defaultAlgorithm: {} },
}));

describe('main.tsx 入口', () => {
  it('挂载到 #root，并把 Root 组件树交给 createRoot().render', async () => {
    document.body.innerHTML = '<div id="root"></div>';
    mocks.createRoot.mockReturnValue({ render: mocks.render });

    await import('../main');

    expect(mocks.createRoot).toHaveBeenCalledWith(document.getElementById('root'));
    expect(mocks.render).toHaveBeenCalledTimes(1);

    // Root 内部是 ConfigProvider/AntApp/BrowserRouter/App 的组合，只在
    // createRoot 回调里构造、没有被真实渲染，这里手动渲染一次覆盖其实现。
    const tree = mocks.render.mock.calls[0][0] as React.ReactElement;
    const first = render(tree);
    expect(await screen.findByText('mocked-app')).toBeInTheDocument();
    // 再以英文启动一次，覆盖 ConfigProvider 选择 enUS 的分支
    first.unmount();
    localStorage.setItem('iacp_lang', 'en');
    render(tree);
    expect(await screen.findByText('mocked-app')).toBeInTheDocument();
  }, 20000);
});
