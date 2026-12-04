import { expect, Page } from '@playwright/test';

export const ADMIN = { username: 'admin', password: 'Admin@12345' };

/** 通过真实登录表单进入系统（走 /auth/login，凭据由 HttpOnly Cookie 携带），返回后停在仪表盘。 */
export async function loginAsAdmin(page: Page) {
  await page.goto('/login');
  await page.getByLabel('用户名').fill(ADMIN.username);
  await page.getByLabel('密码').fill(ADMIN.password);
  await page.getByRole('button', { name: '登 录' }).click();
  await expect(page).toHaveURL(/\/dashboard/);
}
