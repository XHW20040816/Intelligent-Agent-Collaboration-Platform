import { test, expect } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import { loginAsAdmin } from './helpers';

/** 审计范围：主要业务页面（表格式数据页在无数据时也能暴露结构问题）。 */
const PAGES = [
  ['/dashboard', '仪表盘'],
  ['/intents', '意图提交'],
  ['/projects', '项目管理'],
  ['/ide', 'IDE 编辑器'],
  ['/tasks', '任务编排'],
  ['/executions', '执行监控'],
  ['/knowledge', '知识库'],
  ['/skills', '技能配置'],
  ['/messages', '消息'],
  ['/pro', 'Pro 工具'],
  ['/users', '用户管理'],
  ['/system-health', '健康检查'],
  ['/ops', '运维中心'],
  ['/api-docs', '接口文档'],
] as const;

test.describe('无障碍自动审计（axe-core）', () => {
  test.beforeEach(async ({ page }) => {
    // 页面入场动画（rise-3d 等）会让元素在半透明状态下被采样，
    // 颜色对比度按动画中间帧算会低到误报。走 prefers-reduced-motion
    // 分支让页面直接落到稳定态，顺带覆盖"减弱动效"这条无障碍路径。
    await page.emulateMedia({ reducedMotion: 'reduce' });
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
