import { test, expect } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import { loginAsAdmin } from './helpers';

/** 审计范围：主要业务页面（表格式数据页在无数据时也能暴露结构问题）。 */
const PAGES = [
  ['/dashboard', '仪表盘'],
  ['/intents', '意图提交'],
  ['/tasks', '任务编排'],
  ['/executions', '执行监控'],
  ['/knowledge', '知识库'],
  ['/skills', '技能配置'],
  ['/users', '用户管理'],
  ['/system-health', '健康检查'],
] as const;

test.describe('无障碍自动审计（axe-core）', () => {
  test.beforeEach(async ({ page }) => {
    await loginAsAdmin(page);
  });

  for (const [route, name] of PAGES) {
    test(`${name} 无 WCAG 2.1 A/AA 违规`, async ({ page }) => {
      await page.goto(route);
      await page.waitForTimeout(500);
      const result = await new AxeBuilder({ page })
        .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'])
        .analyze();
      const summary = result.violations.map(
        (v) => `${v.id}(${v.impact}): ${v.nodes.length} 处 - ${v.nodes[0]?.html?.slice(0, 120)}`,
      );
      expect(summary, summary.join('\n')).toEqual([]);
    });
  }

  test('登录页无 WCAG 2.1 A/AA 违规', async ({ page }) => {
    await page.goto('/login');
    const result = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'])
      .analyze();
    expect(result.violations.map((v) => v.id)).toEqual([]);
  });
});
