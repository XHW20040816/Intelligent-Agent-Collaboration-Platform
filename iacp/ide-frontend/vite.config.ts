import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

// 后端地址来源优先级：环境变量 VITE_BACKEND_ORIGIN（.env.local 或 shell）> 默认 8010，
// 与主前端 frontend/vite.config.ts 保持一致，避免"IDE 代理指向 8000 而后端在 8010"的踩坑。
export default defineConfig(({ mode }) => {
  // loadEnv 会合并 .env 文件与 shell 中的 VITE_ 前缀变量；envDir 传相对路径即可
  const env = loadEnv(mode, '.', '');
  const backendOrigin = env.VITE_BACKEND_ORIGIN || 'http://localhost:8010';
  return {
    plugins: [react()],
    worker: { format: 'es' },
    server: {
      port: 5174,
      proxy: {
        '/api': {
          target: backendOrigin,
          changeOrigin: true,
        },
      },
    },
  };
});
