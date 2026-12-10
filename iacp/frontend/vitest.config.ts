import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';

// 前端单元测试配置：jsdom + Testing Library，与运行时 vite.config.ts 解耦
export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test/setup.ts'],
    include: ['src/**/*.test.{ts,tsx}'],
    css: false,
    coverage: {
      provider: 'v8',
      reportsDirectory: './coverage',
      include: ['src/**/*.{ts,tsx}'],
      exclude: ['src/**/*.test.{ts,tsx}', 'src/test/**', 'src/vite-env.d.ts'],
      // 覆盖率门禁：低于阈值时 npm run test:coverage 失败。
      // 2026-12 实测基线：stmts/lines 99.62%、branches 96.94%、functions 98.98%；
      // 阈值贴着实测下沿留 2 个点余量，且只升不降，避免门禁形同虚设。
      thresholds: {
        statements: 97,
        branches: 95,
        functions: 97,
        lines: 97,
      },
    },
  },
});
