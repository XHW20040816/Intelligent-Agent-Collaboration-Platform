# IACP 前端生产镜像：node 构建 dist → nginx 托管
#
# 构建（在 iacp/ 目录下）:
#   docker build -t iacp-web -f frontend/Dockerfile frontend
#
# nginx 配置来自 deploy/nginx/default.conf，由 docker-compose.yml 挂载。
FROM node:20-bookworm-slim AS build

WORKDIR /build
COPY package.json package-lock.json ./
# 利用层缓存：源码改动不重装依赖
RUN npm ci
COPY . .
RUN npm run build

FROM nginxinc/nginx-unprivileged:1.27-alpine

# 用 unprivileged 变体而不是 nginx:1.27-alpine：K8s 里容器以非 root（uid 101）运行且
# capabilities 全丢，标准镜像的 master 进程需要 CAP_CHOWN/CAP_SETUID 把临时目录改属主、
# 再降权给 nginx 用户，权限缺失时会以
#   chown("/var/cache/nginx/client_temp", 101) failed (1: Operation not permitted)
# 直接退出。unprivileged 版已去掉 user 指令、临时目录落在 /tmp、默认监听 8080，
# 因此不需要任何 capability，也不需要为跑起来而放开 NET_BIND_SERVICE。
COPY --from=build /build/dist /usr/share/nginx/html
EXPOSE 8080
