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
COPY requirements.lock requirements-pro.txt requirements-pro.lock ./
COPY requirements-base-constraints.txt ./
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
    # 测试框架随锁文件一起留在镜像里：镜像本身就能跑 pytest，CI 与答辩现场
    # 的复核命令可以直接在容器内执行，不再出现"容器里没有 pytest → 测试被
    # 标记为未执行"。代价约 10 MB，换来"能不能跑测试"不再是环境差异。
    # 这一层只做存在性自证：装了却没装对（版本冲突、site-packages 不一致）
    # 会在构建期暴露，而不是等到跑测试时才发现。
    && python -m pytest --version >/dev/null

# Pro 执行面可选依赖：默认不装（最小镜像），Compose / 生产镜像 / CI 显式开启。
# Pro 依赖树与基础锁无法合并成单一哈希锁（crewai 1.x 要求 pydantic<2.13），
# 因此单独生成 requirements-pro.lock；按 Docker 目标平台 manylinux_2_28 /
# Python 3.12 解析，安装时同样强制 --require-hashes。
ARG INSTALL_PRO_EXTRAS=0
RUN if [ "$INSTALL_PRO_EXTRAS" = "1" ]; then \
        pip install --no-cache-dir --require-hashes --index-url "${PIP_INDEX_URL}" \
            --retries 10 --timeout 60 \
            -r requirements-pro.lock; \
    fi

# 备份容器（compose 的 backup 服务）与后端共用本镜像，靠 pg_dump/psql 做
# PostgreSQL 逻辑备份；slim 基础镜像不带 PostgreSQL 客户端，缺了它 nightly
# 备份每晚都只打一行"找不到 pg_dump"。客户端 17 可直连 16 服务端。
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*

COPY app ./app
COPY alembic.ini ./
COPY migrations ./migrations
COPY scripts ./scripts
# 技能正文的运行时唯一真源是 skill_configs 表，仓库只保留这一份导出快照；
# 快照不进镜像时，容器化部署的库里就永远没有技能，入口脚本也无从同步。
COPY seeds ./seeds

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
