"""项目产物的路径安全、目录清单与跨进程写租约。

从 execution_engine 抽出的纯项目文件层：不包含任务编排与 Agent 调用，
便于单独测试路径穿越、清单读取和写锁，也避免所有修改都挤在 2000+ 行的
执行引擎里。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.code_index import normalize_rel_path
from app.core.paths import projects_root
from app.core.redis_client import acquire_lock, release_lock
from app.models.intent import Intent
from app.models.project import Project
from app.models.task import Task as TaskModel

PROJECTS_DIR = projects_root()

# 模型产出禁止写入的目录：node_modules 里的 tsc 会被验证流程当编译器执行，
# 允许模型写入等于把"生成项目"变成主机任意代码执行。manifest 的 .iacp
# 由 _write_manifest 直接拼路径，不走这里，因此无需例外。
_PROTECTED_DIRS = {
    "node_modules", "venv", ".venv", "env", "__pycache__", ".git",
    ".sandbox", ".iacp", ".pytest_cache", ".mypy_cache",
}


def _safe_project_path(root: Path, rel_path: str) -> Path:
    """将模型返回的相对路径安全地拼接到项目目录，拒绝路径穿越与保留目录。"""
    rel = str(rel_path).replace("\\", "/").lstrip("/")
    parts = [p for p in rel.split("/") if p and p != "."]
    for part in parts:
        if part.lower() in _PROTECTED_DIRS:
            raise ValueError(f"禁止写入保留目录: {part}")
    root_resolved = root.resolve()
    candidate = (root_resolved / rel).resolve()
    if os.path.commonpath([str(candidate), str(root_resolved)]) != str(root_resolved):
        raise ValueError(f"非法文件路径: {rel_path}")
    return candidate


async def _resolve_project_dir(db: AsyncSession, task_id: str) -> Path | None:
    """按 task → intent → project 找到项目的磁盘目录。"""
    task_row = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
    task = task_row.scalar_one_or_none()
    if not task or not task.intent_id:
        return None
    intent_row = await db.execute(select(Intent).where(Intent.id == task.intent_id))
    intent = intent_row.scalar_one_or_none()
    if not intent or not intent.project_id:
        return None
    return PROJECTS_DIR / intent.project_id


async def _load_existing_project_files(
    db: AsyncSession,
    task_id: str,
    paths: list[str],
    max_total: int = 120_000,
) -> dict[str, str]:
    """读取本节点要重写的文件现状。

    没有这一步，"在已有项目上加功能"是做不到的：模型只会凭空写出同名文件，
    把用户原来的实现整段覆盖掉。拿到现状后 prompt 里会明确要求保留现有接口。
    """
    if not paths:
        return {}
    project_dir = await _resolve_project_dir(db, task_id)
    if project_dir is None or not project_dir.is_dir():
        return {}

    out: dict[str, str] = {}
    used = 0
    for rel in paths:
        try:
            filepath = _safe_project_path(project_dir, rel)
        except ValueError:
            continue
        if not filepath.is_file():
            continue
        try:
            content = await asyncio.to_thread(filepath.read_text, "utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if used + len(content) > max_total:
            logger.warning(f"[Context] 已有文件总量超限，{rel} 不再注入")
            break
        out[rel] = content
        used += len(content)
    return out


async def _project_inventory(
    db: AsyncSession, task_id: str, limit: int = 200
) -> list[str]:
    """项目目录里已有的文件清单（只列路径，不含内容）。

    规划只列"这次要新建的文件"，但用户往往是"在已有项目上加功能"。
    不给清单的话，模型看不到已有模块，会重新造一遍同名文件并覆盖原实现。
    """
    project_dir = await _resolve_project_dir(db, task_id)
    if project_dir is None or not project_dir.is_dir():
        return []

    def _walk() -> list[str]:
        out: list[str] = []
        for root, dirs, names in os.walk(project_dir):
            # 依赖目录与 .iacp（项目元数据/manifest）不是项目内容，
            # 列进上下文只会白占 token，还可能被模型当成要改的文件。
            dirs[:] = [
                d for d in dirs
                if d not in (".iacp", "__pycache__", "node_modules", ".git", "venv", ".venv")
            ]
            for name in names:
                if name.endswith((".tmp", ".pyc")):
                    continue
                rel = Path(root, name).relative_to(project_dir).as_posix()
                out.append(rel)
                if len(out) >= limit:
                    return out
        return out

    try:
        return await asyncio.to_thread(_walk)
    except OSError as exc:
        logger.warning(f"[Context] 读取项目清单失败: {exc}")
        return []


def _auto_project_name(intent: Intent) -> str:
    """给自动创建的项目取一个可读名字：意图首行的前 24 个字符。"""
    raw = (intent.user_input or "").strip()
    first_line = raw.splitlines()[0] if raw else ""
    name = first_line.strip()[:24].strip()
    if not name:
        name = f"任务{(intent.id or '')[:8]}"
    return name


async def _resolve_or_create_project(
    db: AsyncSession, intent: Intent, fallback_owner_id: str = ""
) -> Project:
    """取意图关联的项目；没有关联就自动建一个，避免产物无处可落。

    前端"选择关联项目"是可选项：不选项目、也不勾"创建新项目"直接提交意图，
    是用户最容易走的一条路。此前 `_save_code_to_project` 遇到
    `intent.project_id is None` 直接 return，结果是任务显示"已完成"、
    但代码全部被丢弃（既不落盘，也没有任何项目可见）。

    这里改为兜底自动建项目并回填 `intent.project_id`，保证这条路径同样有产物。
    """
    if intent.project_id:
        result = await db.execute(select(Project).where(Project.id == intent.project_id))
        project = result.scalar_one_or_none()
        if project is not None:
            return project
        logger.warning(
            f"[ProjectSave] 意图 {intent.id[:8]} 关联的项目 {intent.project_id[:8]} 已不存在，重新创建"
        )

    # 项目 ID 由意图 ID 派生：多 worker 同时首次落盘时，两边会算出同一个 ID，
    # 后插入的那个撞主键而不是各自建一个项目（否则用户会看到两个同名项目，
    # 其中一个只有一半文件）。
    # sha1 只用来从意图 ID 派生稳定主键（指纹用途，不是安全校验）
    project_id = "proj_" + hashlib.sha1(
        intent.id.encode("utf-8"), usedforsecurity=False
    ).hexdigest()[:16]
    existing = (
        await db.execute(select(Project).where(Project.id == project_id))
    ).scalar_one_or_none()
    if existing is not None:
        intent.project_id = existing.id
        await db.commit()
        return existing

    project = Project(
        id=project_id,
        name=_auto_project_name(intent),
        description="由意图执行自动创建",
        # 旧数据的 intent 可能没有 owner_id，用任务上的归属兜底，
        # 否则自动建出来的项目 owner 为空，只有管理员能看到，等于白建
        owner_id=intent.owner_id or fallback_owner_id or "",
        files=[],
        file_count=0,
        total_size=0,
    )
    db.add(project)
    try:
        await db.flush()
    except IntegrityError:
        # 并发首次落盘：另一个 worker 刚建好同一个项目
        await db.rollback()
        project = (
            await db.execute(select(Project).where(Project.id == project_id))
        ).scalar_one_or_none()
        if project is None:
            raise
        intent.project_id = project.id
        await db.commit()
        return project
    intent.project_id = project.id
    await db.commit()
    logger.info(
        f"[ProjectSave] 意图 {intent.id[:8]} 未关联项目，已自动创建：{project.name}"
    )
    return project


# 进程内按项目串行化写盘：同一层多个节点并发完成时，都去改 project.files 这个
# JSON 列，不加锁会互相覆盖（A 节点写的文件记录被 B 节点读到旧快照后写没）。
# key 带 loop id：测试/worker 各自的事件循环不能共用同一个 Lock。
_project_locks: dict[tuple[int, str], asyncio.Lock] = {}


def _project_lock(project_id: str) -> asyncio.Lock:
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    key = (loop_id, project_id)
    lock = _project_locks.get(key)
    if lock is None:
        # 换事件循环时清掉旧条目，避免字典随测试/重启无限增长
        if len(_project_locks) > 256:
            for stale in [k for k in _project_locks if k[0] != loop_id]:
                _project_locks.pop(stale, None)
        lock = asyncio.Lock()
        _project_locks[key] = lock
    return lock


@asynccontextmanager
async def _project_write_lease(project_id: str):
    """项目写的跨进程互斥：进程内 Lock + Redis 锁。

    进程内 asyncio.Lock 在 `uvicorn --workers > 1` 下形同虚设：两个 worker 各读
    一份 `project.files` 快照、各自整列覆盖，后提交的把前一个写的文件记录抹掉
    （磁盘文件还在，但项目页少文件、`file_count` 对不上）。

    拿不到 Redis 锁不阻塞写盘（磁盘写本身幂等、丢不起产物），但必须留日志：
    否则又退化成"看起来没事、其实丢记录"。
    """
    async with _project_lock(project_id):
        token: str | None = None
        lock_name = f"project:write:{project_id}"
        try:
            token = await acquire_lock(
                lock_name, ttl_seconds=120, retry_times=10, retry_delay=0.2
            )
        except Exception as exc:  # Redis 不可用：单进程靠本地锁，多进程靠行锁
            logger.debug(f"[ProjectSave] 获取项目写锁异常: {exc}")
        if token is None:
            logger.warning(
                f"[ProjectSave] 项目 {project_id[:8]} 未取得跨进程写锁，"
                "退化为单进程串行（多 worker 下可能丢文件记录）"
            )
        try:
            yield
        finally:
            if token:
                await release_lock(lock_name, token)


def _write_manifest(project_dir: Path, data: dict) -> None:
    """把"这批文件是怎么来的"写到 .iacp/manifest.json。

    没有它，用户看到半成品项目只能看到文件列表，不知道哪个节点没跑完、
    哪个文件是哪个节点写的、编译为什么没过。目录以 . 开头，不会混进项目
    文件清单与上下文注入。
    """
    try:
        meta_dir = project_dir / ".iacp"
        meta_dir.mkdir(parents=True, exist_ok=True)
        target = meta_dir / "manifest.json"
        tmp = target.with_name("manifest.json.tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, target)
    except OSError as exc:
        logger.warning(f"[ProjectSave] 写 manifest 失败: {exc}")


def _missing_entry_files(
    subtasks, project_dir: Path, spec: dict
) -> tuple[list[str], list[str]]:
    """规划声明的入口文件是否真的落到了磁盘上。

    返回 (缺失的入口路径, 声明过它的节点 ID)。

    为什么单独查：`compileall` 少一个文件不会报错，`_pick_entries` 找不到声明的
    入口时会静默退化成"随便找个 main.py"，于是"入口都没生成"的项目拿到
    "编译验证通过"。缺件属于"一定起不来"，必须判失败，并且要能定位回节点，
    否则自动修复只重跑编译出错的节点，漏掉该写却没写的那个。
    """
    entries: list[str] = []
    for item in (spec or {}).get("entry_points") or []:
        if not isinstance(item, str):
            continue
        rel = normalize_rel_path(item)
        if rel and rel not in entries:
            entries.append(rel)
    if not entries:
        return [], []

    missing: list[str] = []
    for rel in entries:
        try:
            exists = (Path(project_dir) / rel).is_file()
        except OSError:
            exists = False
        if not exists:
            missing.append(rel)
    if not missing:
        return [], []

    owners: list[str] = []
    for st in subtasks:
        files = {
            normalize_rel_path(str(f))
            for f in ((st.input_data or {}).get("files") or [])
            if isinstance(f, str)
        }
        if any(m in files for m in missing):
            node = str(st.node_id or st.id)
            if node not in owners:
                owners.append(node)
    return missing, owners
