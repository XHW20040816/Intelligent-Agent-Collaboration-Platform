# IACP 五类 Agent 服务镜像（code/test/review/doc/plan）
#
# 与 backend 镜像共享同一组基础依赖版本（requirements.lock.txt 锁定）；
# 额外默认安装 Pro 执行面依赖（CrewAI 等，见下方 INSTALL_PRO_EXTRAS），
# 因为 Doc Agent 的多阶段文档流水线就跑在这个容器里。
#
# 构建（在 iacp/ 目录下）:
#   docker build -t iacp-agents -f agents/Dockerfile .
#   docker build -t iacp-agents:slim --build-arg INSTALL_PRO_EXTRAS=0 -f agents/Dockerfile .
#
# 本地 Compose 不用此镜像（与生产一样复用 iacp-backend + 只读挂载）；
# Kubernetes 用此镜像运行 iacp-agents 工作负载（deploy/k8s/agents.yaml）。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /workspace

# 依赖精确锁定 + 哈希校验，先装依赖再拷代码，利用层缓存。
# 注意构建上下文是 iacp/，故 lock 文件路径带 agents/ 前缀。
#
# 重试与超时不是可选项：直连 pypi.org 时大包下载常在中途被 TLS 断流
#   SSLError(SSL: UNEXPECTED_EOF_WHILE_READING) → "No matching distribution"
# 看着像版本不存在，其实是索引页/包没取到。backend 镜像早就有这两个参数，
# 这里漏了，构建会随机失败在一次无关的依赖上。
COPY agents/shared/requirements.lock.txt ./requirements.lock.txt
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir --require-hashes \
        --index-url "${PIP_INDEX_URL}" --retries 10 --timeout 60 \
        -r requirements.lock.txt

# Pro 执行面可选依赖：**默认安装**，与 backend 镜像的默认（不装）相反。
#
# 两边取舍不同：API 侧的降级路径本身就是生产形态（开关关掉照样能跑），
# 而 Agent 侧唯一的价值就是这些框架——缺了 crewai，Doc Agent 的
# _maybe_crewai_document 只在第一行 import 失败后返回 None，外部看到的是
# "文档照常生成、只是慢一点"，实际四阶段流水线一次都没跑过。
# 想回到最小镜像就 --build-arg INSTALL_PRO_EXTRAS=0。
#
# 与 backend 一样使用独立哈希锁：langchain-core 要求 packaging<26，
# 与基础锁的最新传递依赖冲突，无法并进单一哈希锁。
# requirements-pro.lock 由 uv 按 Docker 目标平台 manylinux_2_28 /
# Python 3.12 生成，安装时强制 --require-hashes。
COPY backend/requirements-pro.txt backend/requirements-pro.lock backend/requirements-base-constraints.txt ./
ARG INSTALL_PRO_EXTRAS=1
RUN if [ "$INSTALL_PRO_EXTRAS" = "1" ]; then \
        pip install --no-cache-dir --require-hashes --index-url "${PIP_INDEX_URL}" \
            --retries 10 --timeout 60 \
            -r requirements-pro.lock; \
    fi

COPY launch_agents.py agents.json ./
COPY agents ./agents

# 非 root 运行：uid/gid 10001 与 deploy/k8s/agents.yaml 的 securityContext 对齐。
# /workspace/.agent_state 是注册令牌等状态的落盘目录（compose/k8s 均挂卷覆盖）。
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /workspace/.agent_state \
    && chown -R 10001:10001 /workspace

# 五类 Agent 的 HTTP 端口（与 agents.json 一致）
EXPOSE 8001 8002 8003 8004 8005

# 容器级兜底探活（单进程 8001）；K8s 用 exec 探针覆盖 8001-8005 全部进程
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=3)"

USER 10001

# 按 agents.json 逐个拉起五类 Agent HTTP 服务并注册到平台
ENTRYPOINT ["python", "launch_agents.py"]
