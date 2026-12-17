import '@testing-library/jest-dom/vitest';
import { afterEach, vi } from 'vitest';
import { cleanup } from '@testing-library/react';
import { JSDOM } from 'jsdom';

// Node 26 的实验性 localStorage 描述符不可枚举，且未配置文件路径时 getter 返回 undefined
const storageDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
if (storageDescriptor && !storageDescriptor.enumerable) {
  const dom = new JSDOM('', { url: 'http://localhost' });
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: dom.window.localStorage,
  });
}

// antd 的响应式组件依赖 matchMedia，jsdom 未实现，这里给一个最小桩
if (!window.matchMedia) {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }),
  });
}

// React Flow（DAG 可视化）依赖 ResizeObserver，jsdom 未实现，这里给一个最小桩
if (!globalThis.ResizeObserver) {
  class ResizeObserverStub {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  Object.defineProperty(globalThis, 'ResizeObserver', {
    writable: true,
    value: ResizeObserverStub,
  });
}

afterEach(() => {
  cleanup();
  localStorage.clear();
});
