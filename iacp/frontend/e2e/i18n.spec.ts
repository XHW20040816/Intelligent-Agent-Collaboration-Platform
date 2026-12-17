import { test, expect } from '@playwright/test';
import { loginAsAdmin } from './helpers';

/** 英文模式下仍残留中文文本的页面（应为空；用户名、昵称等业务数据已用 data-i18n-ignore 排除）。 */
const ROUTES = [
  '/dashboard',
  '/agents',
  '/projects',
  '/ide',
  '/intents',
  '/intent-manage',
  '/tasks',
  '/executions',
  '/knowledge',
  '/messages',
  '/skills',
  '/pro',
  '/users',
  '/permissions',
  '/ops',
  '/system-health',
  '/api-docs',
  '/examples',
];

test.describe('全站国际化', () => {
  test('登录页切换英文后表单文案全部为英文', async ({ page }) => {
    await page.goto('/login');
    await page.getByRole('button', { name: /EN/ }).click();
    await expect(page.getByText('Welcome back')).toBeVisible();
    await expect(page.getByLabel('Username')).toBeVisible();
    const residual = await page.evaluate(() => {
      const skip = (el: Element | null) => !!el?.closest('[data-i18n-ignore]');
      const text: string[] = [];
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      let node = walker.nextNode();
      while (node) {
        const value = (node.nodeValue || '').trim();
        if (/[\u4e00-\u9fff]/.test(value) && !skip(node.parentElement)) text.push(value);
        node = walker.nextNode();
      }
      return text;
    });
    expect(residual).toEqual([]);
  });

  test('英文模式下 15 个页面无残留中文界面文案', async ({ page }) => {
    await loginAsAdmin(page);
    await page.evaluate(() => localStorage.setItem('iacp_lang', 'en'));
    await page.reload();

    const residualByPage: Record<string, string[]> = {};
    for (const route of ROUTES) {
      await page.goto(route);
      await page.waitForTimeout(700);
      residualByPage[route] = await page.evaluate(() => {
        const skip = (el: Element | null) => !!el?.closest('[data-i18n-ignore], .monaco-editor');
        const text: string[] = [];
        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
        let node = walker.nextNode();
        while (node) {
          const value = (node.nodeValue || '').trim();
          if (/[\u4e00-\u9fff]/.test(value) && !skip(node.parentElement))
            text.push(value.slice(0, 50));
          node = walker.nextNode();
        }
        return Array.from(new Set(text));
      });
    }

    const dirty = Object.entries(residualByPage).filter(([, items]) => items.length > 0);
    expect(dirty, JSON.stringify(dirty)).toEqual([]);
    // 侧栏导航同样应全部英化（防止翻译层漏掉 Layout 级元素）
    await page.goto('/dashboard');
    await expect(page.locator('.app-sider')).toContainText('Dashboard');
    await expect(page.locator('.app-sider')).not.toContainText('仪表盘');
  });
});
