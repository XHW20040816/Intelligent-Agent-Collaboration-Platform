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
      // 覆盖率门禁：低于阈值时 npm run test:coverage 失败
      // 首轮实测基线 lines 19.2% / functions 28.15%，阈值只升不降
      thresholds: {
        statements: 18,
        branches: 18,
        functions: 27,
        lines: 18,
      },
    },
  },
});
