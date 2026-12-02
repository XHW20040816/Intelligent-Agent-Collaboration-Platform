import { expect, test } from '@playwright/test';
import { loginAsAdmin } from './helpers';

test.describe('登录 / 注册页', () => {
  test('空表单提交给出必填与长度提示', async ({ page }) => {
    await page.goto('/login');
    await expect(page.getByText('欢迎归来')).toBeVisible();
    await page.getByRole('button', { name: '登 录' }).click();
    await expect(page.getByText('请输入用户名')).toBeVisible();
    await expect(page.getByText('请输入密码')).toBeVisible();
  });

  test('语言切换后标题与标签变为英文', async ({ page }) => {
    await page.goto('/login');
    await page.getByRole('button', { name: '切换到英文' }).click();
    await expect(page.getByText('Welcome back')).toBeVisible();
    await expect(page.getByLabel('Username')).toBeVisible();
    await expect(page.getByLabel('Password')).toBeVisible();
  });

  test('管理员真实登录后进入仪表盘，侧栏出现用户管理', async ({ page }) => {
    await loginAsAdmin(page);
    await expect(page.getByText('用户管理').first()).toBeVisible();
  });
});
