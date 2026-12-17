import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { render } from '@testing-library/react';
import { App as AntApp } from 'antd';
import type { ReactElement } from 'react';
import Ops from '../pages/Ops';
import PermissionsPage from '../pages/PermissionsPage';
import ProTools from '../pages/ProTools';
import { I18nProvider } from '../i18n';
import { setDomLanguage } from '../i18nRuntime';

/**
 * 英文模式零中文残留：把页面在英文模式下真实渲染一遍，
 * 再逐个数 CJK 文本节点，防止新增文案漏加词条（locales/uiText.ts）。
 * 接口文档正文、业务数据等标记了 data-i18n-ignore 的节点不计入。
 */
const CJK = /[\u4e00-\u9fff]/;

vi.mock('../api', () => {
  const ok = (value: unknown) => vi.fn().mockResolvedValue(value);
  return {
    tokenStore: {
      getUser: () => ({ role: 'admin', username: 'admin', permissions: ['*'] }),
      get: () => 'token',
      set: () => undefined,
      clear: () => undefined,
      setUser: () => undefined,
    },
    // 运维中心
    storageAdminApi: {
      health: ok({
        backend: 'local',
        writable: true,
        bucket: 'archive',
        root: '/data',
        lifecycle_days: 7,
      }),
      trash: ok({ items: [], total: 0 }),
      lifecycle: ok({ rules: [] }),
      trashObject: ok({ moved: true }),
      restore: ok({ restored: true }),
      purge: ok({ purged: [] }),
    },
    conflictApi: { list: ok({ items: [], total: 0 }), resolve: ok({ resolved: true }) },
    // Pro 能力
    proApi: {
      planDraft: ok({ plan: [], reviews: [] }),
      documentGenerate: ok({ body: '', outline: [] }),
    },
    // 权限管理
    permissionAdminApi: {
      listPoints: ok([{ key: 'project:read', label: '查看项目', resource: 'project' }]),
      listPathRules: ok([
        { id: 1, method: 'GET', path_pattern: '/api/v1/projects', permission_key: 'project:read' },
      ]),
      upsertPoint: ok({}),
      upsertPathRule: ok({}),
      deletePoint: ok({}),
      deletePathRule: ok({}),
    },
  };
});

beforeAll(() => {
  // jsdom 无 matchMedia，antd 响应式栅格依赖它
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => undefined,
      removeListener: () => undefined,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
      dispatchEvent: () => false,
    }),
  });
});

afterEach(() => {
  setDomLanguage('zh');
  document.body.innerHTML = '';
  localStorage.clear();
});

function residualTexts(): string[] {
  const found: string[] = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node = walker.nextNode();
  while (node) {
    const text = (node.nodeValue || '').trim();
    const el = node.parentElement;
    if (text && CJK.test(text) && !el?.closest('[data-i18n-ignore]')) found.push(text);
    node = walker.nextNode();
  }
  return [...new Set(found)];
}

async function expectAllEnglish(element: ReactElement) {
  localStorage.setItem('iacp_lang', 'en');
  const { unmount } = render(
    <I18nProvider>
      <AntApp>{element}</AntApp>
    </I18nProvider>,
  );
  await new Promise((resolve) => setTimeout(resolve, 150));
  // 页面挂载后可能还有异步数据回流，再扫一次新节点
  setDomLanguage('en');
  expect(residualTexts()).toEqual([]);
  unmount();
}

describe('英文模式下页面无中文残留', () => {
  it('运维中心（Ops）', async () => {
    await expectAllEnglish(<Ops />);
  });

  it('Pro 能力（Pro Studio）', async () => {
    await expectAllEnglish(<ProTools />);
  });

  it('权限管理', async () => {
    await expectAllEnglish(<PermissionsPage />);
  });
});
