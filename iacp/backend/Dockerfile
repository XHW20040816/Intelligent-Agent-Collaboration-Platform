# IACP 后端生产镜像
#
# 构建（在 iacp/ 目录下）:
#   docker build -t iacp-backend -f backend/Dockerfile backend
#
# 运行由 docker-compose.yml 的 backend 服务编排，启动顺序:
#   entrypoint 先 `alembic upgrade head`（单次），再以 WEB_CONCURRENCY
#   个 worker 启动 uvicorn。多 worker 必须搭配 Redis（compose 已保证）。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    WEB_CONCURRENCY=4

WORKDIR /app

# 依赖单独拷贝，利用层缓存：代码改动不触发重装
# requirements.lock 作为约束（-c）使用：只锁直接依赖的精确版本，镜像依赖不会漂移
COPY requirements.txt requirements.lock requirements-pro.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c requirements.lock

# Pro 执行面可选依赖：默认不装（CI/最小镜像），Compose 与生产镜像显式开启
ARG INSTALL_PRO_EXTRAS=0
RUN if [ "$INSTALL_PRO_EXTRAS" = "1" ]; then \
        pip install --no-cache-dir -r requirements-pro.txt; \
    fi

COPY app ./app
COPY alembic.ini ./
COPY migrations ./migrations
COPY scripts ./scripts

# 运行时目录（compose 会挂卷持久化；这里先建好保证权限归属）
RUN mkdir -p uploads/projects chroma_db logs

# entrypoint：迁移 → uvicorn 多 worker
# uvicorn --workers 是多进程模型，WEB_CONCURRENCY 只作为默认值，
# compose/env 可覆盖；worker 数要与 DB 池规划对齐（每 worker 8+12 连接）。
COPY entrypoint.sh /entrypoint.sh
# Windows 下编辑可能引入 CRLF，构建时统一清理
RUN sed -i 's/\r$//' /entrypoint.sh && chmod +x /entrypoint.sh
EXPOSE 8000
ENTRYPOINT ["/entrypoint.sh"]
