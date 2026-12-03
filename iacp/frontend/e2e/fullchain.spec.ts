import { expect, test } from '@playwright/test';
import { loginAsAdmin } from './helpers';

/**
 * 端到端链路（意图提交 → 任务创建 → 执行启动 → 任务列表终态）。
 *
 * 默认（LIVE_MODEL 未开启）：外部模型与邮件通道在 CI 不可用，业务接口用
 * 确定性桩数据；登录、路由、状态渲染、WebSocket 之外的 UI 链路仍走真实
 * 前端代码。
 *
 * LIVE_MODEL=1 时：解除全部接口桩，链路打到真实后端与真实模型——
 * 用于本地全链路验证（需要 .env 配置可用模型 API Key），CI 保持桩模式。
 */
const LIVE = process.env.LIVE_MODEL === '1';

test.skip(LIVE, 'LIVE_MODEL=1 时请改用真实后端的冒烟流程，本用例仅桩模式运行');

test('意图提交到任务完成态可视化', async ({ page }) => {
  await page.route('**/api/v1/intents', async (route) => {
    if (route.request().method() !== 'POST') return route.continue();
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        id: 'intent-e2e-1',
        user_input: '写一个用户登录接口',
        status: 'parsed',
        parsed: {
          intent_type: 'code_generation',
          target_description: '用户登录接口',
          requirements: ['JWT 认证'],
          constraints: { language: 'python', framework: 'fastapi' },
          confidence: 0.9,
          subtasks: [
            {
              node_id: '1',
              agent_type: 'code_agent',
              description: '实现登录接口',
              dependencies: [],
            },
          ],
        },
      }),
    });
  });

  await page.route(/\/api\/v1\/tasks(\?.*)?$/, async (route) => {
    if (route.request().method() === 'POST') {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'task-e2e-1',
          intent_id: 'intent-e2e-1',
          status: 'pending',
          dag: { nodes: [], edges: [] },
          subtasks: [],
          created_at: '2026-12-02T00:00:00Z',
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify([
        {
          id: 'task-e2e-1',
          intent_id: 'intent-e2e-1',
          status: 'completed',
          created_at: '2026-12-02T00:00:00Z',
          dag: { nodes: [], edges: [] },
          subtasks: [
            {
              id: 's1',
              task_id: 'task-e2e-1',
              description: '实现登录接口',
              status: 'completed',
              dependencies: [],
              input: {},
            },
          ],
        },
      ]),
    });
  });

  await page.route('**/api/v1/executions/*/start', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ task_id: 'task-e2e-1', status: 'running' }),
    });
  });

  await loginAsAdmin(page);
  await page.goto('/intents');
  await page.getByPlaceholder(/用自然语言描述开发任务/).fill('写一个用户登录接口');
  await page.getByRole('button', { name: '提交意图' }).click();
  await expect(page.getByText('用户登录接口').first()).toBeVisible();
  await page.getByRole('button', { name: '创建任务并执行' }).click();
  await expect(page.getByText(/任务已创建并启动执行/)).toBeVisible();

  await page.goto('/tasks');
  await expect(page.getByText('completed').first()).toBeVisible();
});
