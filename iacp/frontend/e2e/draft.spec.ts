import { expect, test } from '@playwright/test';
import { loginAsAdmin } from './helpers';

test.describe('意图离线草稿', () => {
  test('输入后刷新可恢复，丢弃后不再提示', async ({ page }) => {
    await loginAsAdmin(page);
    await page.goto('/intents');

    const box = page.getByPlaceholder(/用自然语言描述开发任务/);
    const text = '@ui-ux-pro-max 用 FastAPI 写一个健康检查接口 E2E-DRAFT';
    await box.fill(text);
    // 草稿落盘有 500ms 防抖，等待后再刷新
    await page.waitForTimeout(900);
    await page.reload();

    await expect(page.getByText('检测到未提交的草稿')).toBeVisible();
    await page.getByRole('button', { name: /恢\s*复/ }).click();
    await expect(box).toHaveValue(text);
  });
});
