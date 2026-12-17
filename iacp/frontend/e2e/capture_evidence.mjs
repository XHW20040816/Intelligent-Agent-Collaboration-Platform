// 交付证据截图：离线草稿恢复 + 任务完成通知弹窗。
// 用法：先起后端(8010)与前端(5173)，然后
//   node e2e/capture_evidence.mjs <通知触发前等待外部发布事件则传 --notify>
import { chromium, expect } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { resolve } from 'node:path';

const BASE = process.env.E2E_BASE_URL || 'http://127.0.0.1:5173';
// 截图是运行产物，不随仓库分发（docs/ 已并入 README 附录，不再承载二进制资产）。
const OUT = resolve(process.env.EVIDENCE_DIR || '../../evidence');
mkdirSync(OUT, { recursive: true });
const browser = await chromium.launch({ channel: process.env.E2E_CHANNEL || 'chrome' });
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, locale: 'zh-CN' });
const page = await ctx.newPage();

// 1) 离线草稿：输入 → 刷新 → 检测提示 → 恢复
// 登录（等价 e2e/helpers.loginAsAdmin）
await page.goto(BASE + '/login');
await page.getByLabel('用户名').fill('admin');
await page.getByLabel('密码').fill('Admin@12345');
await page.getByRole('button', { name: '登 录' }).click();
await page.waitForURL(/\/dashboard/, { timeout: 15000 });
await page.goto(BASE + '/intents');
const box = page.getByPlaceholder(/用自然语言描述开发任务/);
const text = '@ui-ux-pro-max 用 FastAPI 写一个健康检查接口 EVIDENCE-DRAFT';
await box.fill(text);
await page.waitForTimeout(1000); // 草稿 500ms 防抖
await page.goto(BASE + '/intents');
await expect(page.getByText('检测到未提交的草稿')).toBeVisible();
await page.screenshot({ path: `${OUT}/draft-restore-prompt.png`, fullPage: false });
await page.getByRole('button', { name: /恢\s*复/ }).click();
await expect(box).toHaveValue(text);
await page.screenshot({ path: `${OUT}/draft-restored.png`, fullPage: false });
console.log('[evidence] draft screenshots done');

// 2) 任务完成通知：等待外部脚本发布 task.status=completed 事件
if (process.argv.includes('--notify')) {
  await page.goto(BASE + '/dashboard');
  // 外部发布事件
  const { spawnSync } = await import('node:child_process');
  const py = spawnSync('../backend/venv/Scripts/python.exe', ['-c', `
import asyncio, os, sys
sys.path.insert(0, os.getcwd())
from dotenv import load_dotenv; load_dotenv('.env')
from app.core.redis_client import publish_task_status
async def main():
    n = await publish_task_status('evidence-notify-task', 'completed')
    print('published', n)
asyncio.run(main())
`], { cwd: '../backend', encoding: 'utf-8' });
  console.log('[evidence] publish stdout:', py.stdout.trim(), 'stderr:', py.stderr.trim().slice(0, 200));
  const popup = page.getByText('任务已完成');
  await popup.waitFor({ state: 'visible', timeout: 15000 });
  await page.waitForTimeout(800); // 等入场动画结束再拍
  await page.screenshot({ path: `${OUT}/notification-completed.png`, fullPage: false, animations: 'disabled' });
  console.log('[evidence] notification screenshot done');
}

await browser.close();
