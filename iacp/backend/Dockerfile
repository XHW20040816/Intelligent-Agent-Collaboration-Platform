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

# 依赖单独拷贝，利用层缓存：代码改动不触发重装。
# requirements.lock 含全部传递依赖及 sha256；--require-hashes 会拒绝任何
# 与锁文件不匹配的包（供应链投毒/镜像源被替换时直接构建失败）。
COPY requirements.lock requirements-pro.txt requirements-base-constraints.txt ./
# 可选包源：国内直连 pypi.org 时，长下载经常在中途被 TLS 断流，报
#   SSLError(SSL: UNEXPECTED_EOF_WHILE_READING) 或 "from versions: none"
# （后者是索引页没取到，不是版本不存在）。
# 换镜像源不一定可行：镜像同步滞后时会出现"官方有、镜像没有"的版本
# （实测 aiohttp==3.14.5 在清华源上取不到），因此默认仍走官方源，
# 只加重试与超时把断流吃掉；确有稳定内网源时再用 --build-arg 覆盖：
#   --build-arg PIP_INDEX_URL=https://your-mirror/simple
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir --require-hashes \
        --index-url "${PIP_INDEX_URL}" --retries 10 --timeout 60 \
        -r requirements.lock \
    # 测试框架不进生产镜像：缩小攻击面与体积。锁文件是全量锁，
    # 装完再卸载比手工裁剪哈希锁安全（不会破坏 --require-hashes 校验）。
    && pip uninstall -y pytest pytest-asyncio pytest-cov iniconfig pluggy >/dev/null 2>&1 || true

# Pro 执行面可选依赖：默认不装（CI/最小镜像），Compose 与生产镜像显式开启。
# 上游 langchain-core==0.3.80 要求 packaging<26，与基础锁的最新传递依赖冲突，
# 无法合并成单一哈希锁；因此在已校验的基础镜像之上按“精确版本 + 基础约束”安装。
ARG INSTALL_PRO_EXTRAS=0
RUN if [ "$INSTALL_PRO_EXTRAS" = "1" ]; then \
        pip install --no-cache-dir --index-url "${PIP_INDEX_URL}" \
            --retries 10 --timeout 60 \
            -r requirements-pro.txt -c requirements-base-constraints.txt; \
    fi

COPY app ./app
COPY alembic.ini ./
COPY migrations ./migrations
COPY scripts ./scripts

# 运行时目录（compose 会挂卷持久化；这里先建好保证权限归属）
# 末尾切换为非 root（uid/gid 10001，与 deploy/k8s 的 securityContext 对齐）：
# 进程被攻破时无法以 root 身份改写挂载卷或进一步逃逸。
RUN mkdir -p uploads/projects chroma_db logs backups .cache/huggingface \
    && groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app \
    && chown -R 10001:10001 /app

# entrypoint：迁移 → uvicorn 多 worker
# uvicorn --workers 是多进程模型，WEB_CONCURRENCY 只作为默认值，
# compose/env 可覆盖；worker 数要与 DB 池规划对齐（每 worker 8+12 连接）。
COPY entrypoint.sh /entrypoint.sh
# Windows 下编辑可能引入 CRLF，构建时统一清理
RUN sed -i 's/\r$//' /entrypoint.sh && chmod +x /entrypoint.sh
USER 10001
EXPOSE 8000
ENTRYPOINT ["/entrypoint.sh"]
