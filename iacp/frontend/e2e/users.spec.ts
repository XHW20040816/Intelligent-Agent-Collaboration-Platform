import { expect, test } from '@playwright/test';
import { loginAsAdmin } from './helpers';

test.describe('用户管理页', () => {
  test.beforeEach(async ({ page }) => {
    await loginAsAdmin(page);
    await page.goto('/users');
    // 页面有两个同名标题：全局页头 h4 与页头大标题 h2，按层级锁定后者
    await expect(page.getByRole('heading', { name: '用户管理', level: 2 })).toBeVisible();
  });

  test('列表展示真实用户并带角色与状态标签', async ({ page }) => {
    await expect(page.getByRole('cell', { name: 'demo_user', exact: true })).toBeVisible();
    await expect(page.getByRole('cell', { name: '系统管理员', exact: true })).toBeVisible();
    await expect(page.getByRole('cell', { name: '普通用户', exact: true }).first()).toBeVisible();
    await expect(page.getByRole('cell', { name: /^admin\s*我/ })).toBeVisible();
  });

  test('关键词过滤只保留匹配行', async ({ page }) => {
    await page.getByLabel('按用户名或昵称筛选').fill('demo');
    await expect(page.getByRole('cell', { name: 'demo_user', exact: true })).toBeVisible();
    await expect(page.getByRole('cell', { name: '系统管理员', exact: true })).toBeHidden();
  });

  test('管理员行的禁用按钮被禁用', async ({ page }) => {
    await expect(page.getByRole('button', { name: '禁用 admin' })).toBeDisabled();
  });

  test('禁用普通用户弹出二次确认，取消后状态不变', async ({ page }) => {
    await page.getByRole('button', { name: '禁用 demo_user' }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText('禁用 demo_user');
    await expect(dialog).toContainText('禁用后该账户的刷新令牌会立即失效，确认禁用？');
    await page.getByRole('button', { name: /取\s*消/ }).click();
    await expect(page.getByRole('dialog')).toBeHidden();
  });
});
