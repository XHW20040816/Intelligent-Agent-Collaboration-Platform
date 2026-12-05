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
    build: {
      rollupOptions: {
        output: {
          // 大依赖拆包：主包只含业务代码，第三方库按家族分块利于缓存
          manualChunks(id) {
            if (!id.includes('node_modules')) return undefined;
            // react 全家桶（react-router v7 内部还有 react-router 子包，scheduler 是 react-dom 依赖）
            if (
              /[\\/]node_modules[\\/](react|react-dom|react-router|react-router-dom|scheduler)[\\/]/.test(
                id,
              )
            ) {
              return 'react-vendor';
            }
            // antd 及其依赖家族整体入同一块，避免 vendor<->antd 循环分块
            if (
              /[\\/]node_modules[\\/](antd|@ant-design|@rc-component|rc-[^\\/]+|@emotion|@ctrl|classnames)[\\/]/.test(
                id,
              )
            ) {
              return 'antd';
            }
            if (/[\\/]node_modules[\\/]@xyflow[\\/]/.test(id)) return 'graph';
            if (/[\\/]node_modules[\\/](@monaco-editor|monaco-editor)[\\/]/.test(id))
              return 'monaco';
            return 'vendor';
          },
        },
      },
    },
    server: {
      port: 5173,
      // 公网演示（cpolar/其他反代）时 Host 头不是 localhost，Vite 默认返回 403
      host: true,
      allowedHosts: ['.cpolar.cn', '.cpolar.io', '.cpolar.com', 'localhost'],
      proxy: {
        // changeOrigin 必须为 false：后端 OriginGuard 在开发模式下按请求的
        // Host 头放行同源来源。若改成 true，Host 会被重写成 backend 地址，
        // 经 cpolar 等反代访问时浏览器 Origin 与白名单对不上，所有写请求
        // 与 WebSocket 握手都会被 403/1008 拒绝。
        '/api/v1': { target: backend, changeOrigin: false, ws: true },
        '/docs': { target: backend, changeOrigin: true },
        '/openapi.json': { target: backend, changeOrigin: true },
      },
    },
  };
});
