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

FROM nginx:1.27-alpine

COPY --from=build /build/dist /usr/share/nginx/html
EXPOSE 80
