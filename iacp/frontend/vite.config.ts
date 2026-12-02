import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

// 后端地址来源优先级：环境变量 VITE_BACKEND_ORIGIN（.env.local 或 shell） > 默认 8010
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '');
  const backend =
    env.VITE_BACKEND_ORIGIN || process.env.VITE_BACKEND_ORIGIN || 'http://localhost:8010';

  return {
    plugins: [react()],
    worker: { format: 'es' },
    server: {
      port: 5173,
      // 公网演示（cpolar/其他反代）时 Host 头不是 localhost，Vite 默认返回 403
      host: true,
      allowedHosts: ['.cpolar.cn', '.cpolar.io', '.cpolar.com', 'localhost'],
      proxy: {
        '/api/v1': { target: backend, changeOrigin: true, ws: true },
        '/docs': { target: backend, changeOrigin: true },
        '/openapi.json': { target: backend, changeOrigin: true },
      },
    },
  };
});
