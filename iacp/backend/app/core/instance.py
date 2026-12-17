"""进程实例标识：多副本部署下把日志与探针结果归因到具体 Pod。

应用本身不调用 Kubernetes API（不引入集群耦合），只消费部署层通过
Downward API 注入的 ``POD_NAME``；容器内没有该变量时依次回退到
``INSTANCE_ID``、``HOSTNAME``（Docker 默认写入容器 ID）与主机名，
因此 Docker Compose 单机部署同样能得到稳定标识。

取值顺序反过来的原因：``POD_NAME`` 由清单显式注入且语义明确，
而 Compose 下 ``HOSTNAME`` 就是容器 ID，二者都不需要业务代码分支。
"""
from __future__ import annotations

import hashlib
import os
import socket
from functools import lru_cache

from loguru import logger

_LOG_CONTEXT_INSTALLED = False


@lru_cache(maxsize=1)
def instance_id() -> str:
    """当前进程的实例标识，用于日志、健康响应与排障对齐。"""
    for key in ("POD_NAME", "INSTANCE_ID", "HOSTNAME"):
        value = os.environ.get(key, "").strip()
        if value:
            return value[:128]
    try:
        host = socket.gethostname()
    except OSError:  # pragma: no cover - 极端环境无主机名
        return "unknown"
    # 宿主机名常是开发者的真实姓名或公司内网机名，而 /health/live 是不鉴权的
    # 公开探针；这里只保留一段稳定摘要：同一台机器仍能区分，但读不出原文。
    return "local-" + hashlib.sha256(host.encode("utf-8")).hexdigest()[:8]


@lru_cache(maxsize=1)
def workload_kind() -> str:
    """工作负载类型：Worker 取 ``WORKER_KIND``，Web/API 统一记为 api。"""
    return os.environ.get("WORKER_KIND", "").strip() or "api"


def install_log_context() -> None:
    """给每条日志补 ``instance`` / ``workload`` 字段。

    只写 ``record.extra``，不改默认格式，避免影响既有日志解析；
    JSON sink 或 loguru 的 ``{extra[instance]}`` 可直接使用。
    滚动发布时同一时刻会有新旧 Pod 并存，没有实例字段就无法判断
    某条错误来自哪个副本。
    """
    global _LOG_CONTEXT_INSTALLED
    if _LOG_CONTEXT_INSTALLED:
        return

    def _patch(record: dict) -> None:
        record["extra"].setdefault("instance", instance_id())
        record["extra"].setdefault("workload", workload_kind())

    logger.configure(patcher=_patch)
    _LOG_CONTEXT_INSTALLED = True
