# IACP 五类 Agent 服务镜像（code/test/review/doc/plan）
#
# 与 backend 镜像共享同一组基础依赖版本（requirements.lock 锁定），
# 但只包含 Agent 运行所需的最小依赖与代码，避免把后端全量打进 Agent 容器。
#
# 构建（在 iacp/ 目录下）:
#   docker build -t iacp-agents -f agents/Dockerfile .
#
# 本地 Compose 不用此镜像（与生产一样复用 iacp-backend + 只读挂载）；
# Kubernetes 用此镜像运行 iacp-agents 工作负载（deploy/k8s/agents.yaml）。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /workspace

# 与 backend/requirements.lock 对齐的依赖版本（方案 7.6 统一配置契约）
RUN pip install --no-cache-dir \
    fastapi==0.136.1 \
    uvicorn==0.47.0 \
    httpx==0.28.1 \
    pydantic==2.13.4 \
    openai==2.37.0

COPY launch_agents.py agents.json ./
COPY agents ./agents

# 五类 Agent 的 HTTP 端口（与 agents.json 一致）
EXPOSE 8001 8002 8003 8004 8005

# 按 agents.json 逐个拉起五类 Agent HTTP 服务并注册到平台
ENTRYPOINT ["python", "launch_agents.py"]
