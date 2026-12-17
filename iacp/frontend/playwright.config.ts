import { defineConfig } from '@playwright/test';

/**
 * 端到端测试配置。
 * 默认复用本机已有的 Chrome 与 5173 前端；后端需先在 8010 启动（见 README「测试」一节）。
 * CI 中通过 E2E_CHANNEL=chromium 使用 Playwright 自带浏览器。
 */
export default defineConfig({
  testDir: './e2e',
  timeout: 40_000,
  expect: { timeout: 8_000 },
  fullyParallel: false,
  workers: 1,
  // 本地 0 重试保证问题尽早暴露；CI 环境 1 次重试吸收偶发 flake
  // （浏览器渲染时序、并发测试耦合等非确定性失败）。
  retries: process.env.CI ? 1 : 0,
  reporter: [['list'], ['html', { open: 'never' }]],
  use: {
    baseURL: process.env.E2E_BASE_URL || 'http://127.0.0.1:5173',
    channel: process.env.E2E_CHANNEL || 'chrome',
    headless: true,
    viewport: { width: 1440, height: 900 },
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  webServer: process.env.E2E_NO_WEBSERVER
    ? undefined
    : {
        command: 'npm run dev -- --host 127.0.0.1 --port 5173',
        url: 'http://127.0.0.1:5173',
        reuseExistingServer: true,
        timeout: 120_000,
      },
});
