# -*- coding: utf-8 -*-
"""运行时的目录解析。

产物目录默认在 `backend/../uploads/projects`；云上部署时把 NAS 挂到 ECS，
用 `PROJECTS_ROOT=/mnt/iacp/projects` 指过去即可，代码里不再出现第二处硬编码。
"""
from __future__ import annotations

import os
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent


def _from_settings(name: str) -> str:
    try:
        from app.config import settings

        return (getattr(settings, name, "") or "").strip()
    except Exception:  # 配置导入失败时退回纯环境变量，避免循环依赖
        return ""


def projects_root() -> Path:
    """项目产物根目录。

    优先级：环境变量 IACP_PROJECTS_ROOT > settings.projects_root > 默认 uploads/projects。
    """
    raw = (os.environ.get("IACP_PROJECTS_ROOT") or "").strip() or _from_settings("projects_root")
    root = Path(raw).expanduser() if raw else _BACKEND_DIR / "uploads" / "projects"
    root.mkdir(parents=True, exist_ok=True)
    return root


def uploads_root() -> Path:
    raw = (os.environ.get("IACP_UPLOADS_ROOT") or "").strip() or _from_settings("uploads_root")
    root = Path(raw).expanduser() if raw else _BACKEND_DIR / "uploads"
    root.mkdir(parents=True, exist_ok=True)
    return root
