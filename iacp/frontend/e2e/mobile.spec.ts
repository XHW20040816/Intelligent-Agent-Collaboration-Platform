import { test, expect } from '@playwright/test';
import { loginAsAdmin } from './helpers';

// 最小合法 zip（app/main.py + README.md）：空库（CI fresh DB）下项目表格
// 不存在，先经 API 种几个项目，保证表格渲染与横向滚动断言有据可依。
const TINY_ZIP = Buffer.from(
  'UEsDBBQAAAAAAEiug10GHuE8CQAAAAkAAAALAAAAYXBwL21haW4ucHlwcmludCgxKQpQSwMEFAAAAAAASK6DXUODd8cOAAAADgAAAAkAAABSRUFETUUubWQjIG1vYmlsZSBzZWVkClBLAQIUABQAAAAAAEiug10GHuE8CQAAAAkAAAALAAAAAAAAAAAAAACAAQAAAABhcHAvbWFpbi5weVBLAQIUABQAAAAAAEiug11Dg3fHDgAAAA4AAAAJAAAAAAAAAAAAAACAATIAAABSRUFETUUubWRQSwUGAAAAAAIAAgBwAAAAZwAAAAAA',
  'base64',
);

async function seedProjects(page: import('@playwright/test').Page, count = 3) {
  // 登录态在 HttpOnly Cookie 里，page.request 与浏览器上下文共享 Cookie
  const stamp = Date.now();
  for (let i = 0; i < count; i++) {
    const resp = await page.request.post('/api/v1/projects/upload', {
      multipart: {
        file: {
          name: `mobile-seed-${stamp}-${i}.zip`,
          mimeType: 'application/zip',
          buffer: TINY_ZIP,
        },
      },
    });
    expect(resp.status(), await resp.text()).toBe(201);
  }
}

test.describe('移动端适配（390×844 手机视口）', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true });

  test.beforeEach(async ({ page }) => {
    // 页面入场动画与侧栏宽度过渡会让元素在"动到一半"时被采样：
    // 那一刻的 rect 还没落到最终位置，会把过渡帧误判成横向溢出。
    // 走 prefers-reduced-motion 分支（index.css 已置 animation:none），
    // 测到的就是用户实际停留的稳定布局。
    await page.emulateMedia({ reducedMotion: 'reduce' });
  });

  async function pageNotOverflowing(page: import('@playwright/test').Page) {
    const offenders = await page.evaluate(() => {
      const vw = window.innerWidth;
      const bad: string[] = [];
      document.querySelectorAll('body *').forEach((el) => {
        // 滚动容器内部的横向溢出是预期行为（表格横向滚动）；
        // .login-stage-clip 是 overflow:hidden 的全屏裁剪层，里面的光晕/射线
        // 造型本来就会超出视口，被裁掉后不影响页面滚动宽度。
        const scroller = (el as HTMLElement).closest(
          '.ant-table-content, .ant-table-body, .code-card, .execution-log, .dag-container, .monaco-editor, .login-stage-clip',
        );
        if (scroller) return;
        const r = el.getBoundingClientRect();
        if (r.right > vw + 1 && r.width > 8) {
          bad.push(
            `${el.tagName.toLowerCase()}.${String(el.className).slice(0, 60)} right=${Math.round(r.right)}`,
          );
        }
      });
      return bad.slice(0, 8);
    });
    const ok = await page.evaluate(() => {
      const el = document.scrollingElement as HTMLElement;
      return el ? el.scrollWidth <= window.innerWidth + 1 : true;
    });
    return { ok, offenders };
  }

  test('登录页窄屏无横向溢出且可正常登录', async ({ page }) => {
    await page.goto('/login');
    await expect(page.getByLabel('用户名')).toBeVisible();
    let { ok, offenders } = await pageNotOverflowing(page);
    expect(offenders, offenders.join(' | ')).toEqual([]);
    expect(ok).toBe(true);

    await page.getByLabel('用户名').fill('admin');
    await page.getByLabel('密码').fill('Admin@12345');
    await page.getByRole('button', { name: '登 录' }).click();
    await expect(page).toHaveURL(/\/dashboard/);
    ({ ok, offenders } = await pageNotOverflowing(page));
    expect(offenders, offenders.join(' | ')).toEqual([]);
    expect(ok).toBe(true);
  });

  test('项目页侧栏收起、表格横向滚动且页面不溢出', async ({ page }) => {
    await loginAsAdmin(page);
    await seedProjects(page);
    await page.goto('/projects');
    await expect(page.getByRole('table').first()).toBeVisible();

    // 窄屏下侧栏自动收起（breakpoint=lg，collapsedWidth=0）
    const sider = page.locator('.app-sider');
    await expect(sider).toHaveClass(/ant-layout-sider-collapsed/);
    // antd Sider 收起带 0.2s 宽度过渡动画：class 先于动画加上，
    // 必须轮询等待宽度真正落到 0，否则会读到过渡中的瞬时值。
    await expect
      .poll(() => sider.evaluate((el) => el.getBoundingClientRect().width), { timeout: 5_000 })
      .toBeLessThanOrEqual(4);

    // 表格在容器内横向滚动，而不是撑破页面
    const tableScroll = await page
      .locator('.ant-table-content')
      .first()
      .evaluate((el) => ({ scroll: el.scrollWidth, client: el.clientWidth }));
    expect(tableScroll.scroll).toBeGreaterThan(tableScroll.client);
    const { ok, offenders } = await pageNotOverflowing(page);
    expect(offenders, offenders.join(' | ')).toEqual([]);
    expect(ok).toBe(true);
  });
});
