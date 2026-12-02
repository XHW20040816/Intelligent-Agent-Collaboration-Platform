import { expect, test } from '@playwright/test';
import { loginAsAdmin } from './helpers';

test.describe('键盘可访问性回归', () => {
  test.beforeEach(async ({ page }) => {
    await loginAsAdmin(page);
  });

  test('首个 Tab 命中跳转链接，回车把焦点送到主内容区', async ({ page }) => {
    await page.locator('.app-sider').waitFor();
    await page.keyboard.press('Tab');
    const skip = page.locator('a.skip-link');
    await expect(skip).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(page.locator('#main-content')).toBeFocused();
  });

  test('侧栏菜单可用方向键移动、回车跳转', async ({ page }) => {
    const first = page.getByRole('menuitem', { name: /意图示例|Examples/ }).first();
    await first.focus();
    await page.keyboard.press('ArrowDown');
    const focusedText = await page.evaluate(
      () => document.activeElement?.textContent?.trim() || '',
    );
    expect(focusedText.length).toBeGreaterThan(0);
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(/\/dashboard|\/agents|\/examples/);
  });

  test('禁用用户弹窗：Esc 关闭并把焦点还给触发按钮', async ({ page }) => {
    await page.goto('/users');
    const row = page.getByRole('row', { name: /demo_user/ });
    const disable = row.getByRole('button', { name: '禁用' });
    await disable.focus();
    await expect(disable).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('dialog')).toBeVisible();
    await expect(
      page.getByRole('button', { name: '取 消' }).or(page.getByRole('button', { name: '取消' })),
    ).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('dialog')).toBeHidden();
    await expect(disable).toBeFocused();
  });

  test('登录表单仅用键盘即可完成填写与提交', async ({ page, context }) => {
    await context.clearCookies();
    await page.goto('/login');
    await page.evaluate(() => localStorage.removeItem('iacp_access_token'));
    await page.goto('/login');
    await page.getByLabel('用户名').focus();
    await page.keyboard.type('admin');
    await page.keyboard.press('Tab');
    await page.keyboard.type('Admin@12345');
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(/\/dashboard/);
  });
});
