"""项目产物落盘与最终化（从 execution_engine 抽出的职责边界）。

只负责"节点/任务产物 → 项目目录与项目记录"这一段：规划汇总、路径安全落盘、
冲突检测、编译验证定档（ready/unverified/broken/partial）与 manifest 写入。
不含任务编排、Agent 调用、竞速与自愈重试，这些仍留在 execution_engine。

从 execution_engine 抽出（原文件 2377 行），函数体保持原样；execution_engine
通过兼容 import 重导出全部名字，历史导入路径 ``from app.core.execution_engine import
_finalize_project`` 等继续可用。
"""
from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.code_index import normalize_rel_path, syntax_error
from app.core.observability import log_swallowed
from app.core.output_parsing import LANG_EXT
from app.core.project_files import (
    PROJECTS_DIR,
    _missing_entry_files,
    _project_write_lease,
    _resolve_or_create_project,
    _safe_project_path,
    _write_manifest,
)
from app.core.project_manifest import merge_dependency_file, validate_project_files
from app.core.time_utils import utcnow
from app.models.intent import Intent
from app.models.project import Project
from app.models.task import SubTask
from app.models.task import Task as TaskModel


def _projects_dir() -> Path:
    """返回项目落盘根目录。

    这些函数原本定义在 execution_engine，历史测试通过 patch
    ``execution_engine.PROJECTS_DIR`` 重定向落盘根目录。拆分后若只读本模块常量，
    该 patch 会失效；因此运行时优先读取 execution_engine 的同名属性（延迟导入避开
    模块初始化期的循环导入），读不到再用本模块常量。这样保持原 monkeypatch 契约。
    """
    try:
        from app.core import execution_engine as engine

        return engine.PROJECTS_DIR
    except (ImportError, AttributeError):  # pragma: no cover - 独立使用本模块时
        return PROJECTS_DIR


def _engine_attr(name: str, default):
    """取 execution_engine 的同名符号，历史测试 patch 主模块函数时仍生效。

    簇内函数互相调用（如 _finalize_project → _persist_planned）原本在同一模块，
    测试用 ``monkeypatch.setattr(execution_engine, '_persist_planned', ...)`` 注入替身。
    拆分后默认仍取本模块函数对象（= execution_engine 的 re-export），因此正常行为
    完全不变；仅当测试 patch 了主模块符号时才改走替身，保持既有测试契约。
    """
    try:
        from app.core import execution_engine as engine

        return getattr(engine, name, default)
    except ImportError:  # pragma: no cover - 独立使用本模块时
        return default


# ---- _node_label + _collect_planned 前的注释在 679-690 [orig 692-695] ----
def _node_label(subtask: SubTask) -> str:
    node = str(subtask.node_id or subtask.id)
    desc = (subtask.description or "")[:40]
    return f"{node}({desc})" if desc else node

# ---- _collect_planned [orig 698-788] ----
def _collect_planned(
    subtasks,
    *,
    statuses: tuple[str, ...] = ("completed",),
) -> tuple[dict[str, dict], dict[str, list[str]]]:
    """把子任务产物汇总成 path → {content, language, owners, nodes}。

    只收 completed 的节点：失败/取消节点的产出没有通过校验，写进项目只会
    让半成品里混入坏文件。

    返回 (planned, node_files)；node_files 用于把编译错误定位回具体节点。
    """
    planned: dict[str, dict] = {}
    node_files: dict[str, list[str]] = {}

    for st in subtasks:
        if statuses and st.status not in statuses:
            continue
        if not st.output_data:
            continue
        node = str(st.node_id or st.id)
        label = _node_label(st)
        # 规划类产物是文本计划，不是源码，不能写进项目目录
        if (
            "plan" in st.output_data
            and "code" not in st.output_data
            and "files" not in st.output_data
        ):
            continue

        if isinstance(st.output_data.get("files"), dict):
            lang = st.output_data.get("language", "python")
            for raw_path, content in st.output_data["files"].items():
                if raw_path.startswith("_"):
                    continue  # 跳过 _language 等元数据
                if not isinstance(content, str) or not content.strip():
                    continue
                rel = normalize_rel_path(raw_path)
                if not rel:
                    logger.warning(f"[ProjectSave] 跳过非法路径: {raw_path}")
                    continue
                slot = planned.setdefault(
                    rel, {"content": "", "language": lang, "owners": [], "nodes": []}
                )
                # 同一路径出现不同内容：不再“后写者覆盖”。保留首份内容只用于
                # 诊断，落盘阶段会跳过该文件并把项目判 broken，避免静默丢代码。
                if slot["content"] and slot["content"] != content:
                    slot["conflict"] = True
                    conflict_nodes = slot.setdefault(
                        "conflict_nodes", list(slot.get("nodes") or [])
                    )
                    if node not in conflict_nodes:
                        conflict_nodes.append(node)
                    if label not in slot["owners"]:
                        slot["owners"].append(label)
                    if node not in slot["nodes"]:
                        slot["nodes"].append(node)
                    bucket = node_files.setdefault(node, [])
                    if rel not in bucket:
                        bucket.append(rel)
                    continue
                slot["content"] = content
                slot["language"] = lang
                if label not in slot["owners"]:
                    slot["owners"].append(label)
                if node not in slot["nodes"]:
                    slot["nodes"].append(node)
                bucket = node_files.setdefault(node, [])
                if rel not in bucket:
                    bucket.append(rel)
        else:
            code = st.output_data.get("code") or st.output_data.get("tests") or ""
            if not code:
                continue
            lang = st.output_data.get("language", "python")
            ext = LANG_EXT.get(lang, "py")
            safe_type = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in node)
            # 文件名按节点稳定生成：节点级 flush 与最终 finalize 会重复收集，
            # 用递增序号会导致同一节点产出两个名字的文件。
            filename = f"{safe_type}.{ext}" if safe_type else f"generated.{ext}"
            planned[filename] = {
                "content": code,
                "language": lang,
                "owners": [label],
                "nodes": [node],
            }
            bucket = node_files.setdefault(node, [])
            if filename not in bucket:
                bucket.append(filename)

    return planned, node_files

# ---- _persist_planned [orig 791-1032] ----
async def _persist_planned(
    db: AsyncSession,
    task: TaskModel,
    planned: dict[str, dict],
    *,
    phase: str = "node",
) -> dict:
    """把一批产物写到项目目录并更新项目记录。

    phase="node"   节点完成时的增量提交（状态置 building）
    phase="final"  任务结束时的收敛提交（状态由调用方决定）
    """
    out: dict = {
        "project": None,
        "written": [],
        "conflicts": {},
        "skipped_conflicts": [],
        "report": None,
    }
    if not planned:
        return out

    intent_result = await db.execute(select(Intent).where(Intent.id == task.intent_id))
    intent = intent_result.scalar_one_or_none()
    if not intent:
        return out

    project = await _resolve_or_create_project(
        db, intent, fallback_owner_id=getattr(task, "owner_id", "") or ""
    )
    project_dir = _projects_dir() / project.id
    conflicts = {
        p: list(v.get("owners") or [])
        for p, v in planned.items()
        if len(v.get("owners") or []) > 1 or v.get("conflict")
    }
    out["project"] = project
    out["conflicts"] = conflicts
    out["skipped_conflicts"] = [
        {
            "path": p,
            "owners": list(v.get("owners") or []),
            "nodes": list(v.get("conflict_nodes") or v.get("nodes") or []),
        }
        for p, v in planned.items()
        if v.get("conflict")
    ]

    async with _project_write_lease(project.id):
        # 拿到锁后再读一次项目行：另一个 worker 可能刚提交过一批文件记录，
        # 用进来时的旧快照合并会把它的记录抹掉。PostgreSQL 下顺带加行锁，
        # 即使 Redis 不可用也能保证"读 → 合并 → 写"不被并发穿插。
        try:
            locked = await db.execute(
                select(Project)
                .where(Project.id == project.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            project = locked.scalar_one_or_none() or project
        except Exception as exc:  # pragma: no cover - 行锁失败时继续写盘
            logger.debug(
                f"[ProjectSave] 获取项目行锁失败（继续写盘）: {exc}"
            )  # pragma: no cover

        project_dir.mkdir(parents=True, exist_ok=True)

        # 共享卷配额：模型产物是主要磁盘写入方，不设上限时一个账号可以靠
        # 反复提交任务把卷写满，拖垮所有租户的落盘与 DB 写入。
        # 覆盖写只计净增量；超限让任务以明确原因失败（而不是静默不落盘）。
        existing_sizes = {
            info.get("path"): int(info.get("size") or 0)
            for info in (project.files or [])
            if isinstance(info, dict) and info.get("path")
        }
        incoming_bytes = 0
        for rel, slot in planned.items():
            try:
                incoming_bytes += max(
                    0,
                    len(str(slot.get("content") or "").encode("utf-8"))
                    - existing_sizes.get(rel, 0),
                )
            except Exception:  # noqa: BLE001  # pragma: no cover - 产物结构异常
                continue  # pragma: no cover
        from app.services.storage_quota import (
            StorageQuotaExceeded,
            assert_within_quota,
        )

        try:
            await assert_within_quota(db, project.owner_id, incoming_bytes)
        except StorageQuotaExceeded as exc:
            logger.error(f"[ProjectSave] {exc}")
            # 上面可能已经拿到项目行的 FOR UPDATE 锁：不释放的话，后续用
            # 独立会话收敛/失败落库会等这把锁，表现为任务卡在 running。
            try:
                await db.rollback()
            except Exception as exc:  # noqa: BLE001 - 回滚失败由连接关闭兜底
                log_swallowed(__name__, "_persist_planned", exc, level="warning")
            raise

        file_infos: list[dict] = []
        for rel, slot in sorted(planned.items()):
            # 规划/运行期发现同一文件有不同内容：拒绝写入，避免“后写者
            # 静默覆盖先写者”。具体冲突在 _finalize_project 里转成验证失败，
            # 让项目进入 broken 并触发按节点修复，而不是当作成功。
            if slot.get("conflict"):
                logger.error(
                    f"[ProjectSave] 拒绝写入冲突文件 {rel}："
                    f"节点 {', '.join(str(n) for n in (slot.get('conflict_nodes') or []))}"
                )
                continue
            content = slot["content"]
            try:
                filepath = _safe_project_path(project_dir, rel)
            except ValueError as e:
                logger.warning(f"[ProjectSave] 跳过非法路径: {e}")
                continue

            # 依赖清单与已有内容合并（多节点各自产出时的关键）
            if filepath.is_file():
                try:
                    old = await asyncio.to_thread(filepath.read_text, "utf-8")
                except (OSError, UnicodeDecodeError):
                    old = ""
                merged = merge_dependency_file(rel, old, content)
                if merged != content:
                    logger.info(
                        f"[ProjectSave] 合并依赖清单 {rel}（已有 {len(old)} → {len(merged)} 字符）"
                    )
                content = merged

            err = syntax_error(rel, content)

            def _write(target: Path = filepath, text: str = content) -> int:
                target.parent.mkdir(parents=True, exist_ok=True)
                # 临时名带 pid + 随机后缀：固定 ".tmp" 在同一项目并发写入
                # （两个子任务改同一批文件）时会互相覆盖，写出半截内容；
                # finally 里清理，避免进程中断把临时文件留在项目树里。
                tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
                try:
                    tmp.write_text(text, encoding="utf-8")
                    os.replace(tmp, target)
                finally:
                    tmp.unlink(missing_ok=True)
                return target.stat().st_size

            try:
                size = await asyncio.to_thread(_write)
            except OSError as e:
                logger.error(f"[ProjectSave] 写入 {rel} 失败: {e}")
                continue

            info = {
                "path": rel,
                "size": size,
                "owners": slot["owners"],
                "valid": err is None,
                "node": ",".join(slot.get("nodes") or []),
            }
            if err:
                info["syntax_error"] = err
                logger.warning(f"[ProjectSave] {rel} 语法有问题: {err}")
            if rel in conflicts:
                info["conflict"] = True
            file_infos.append(info)
            out["written"].append(info)

        if not file_infos:
            return out

        # 节点重跑后，上一轮产出的文件可能已经不在这次的产物里（典型：模型上轮
        # 把 "<tool_call>" 写成了 4.py，这轮改成 tests/test_auth.py）。旧文件留在
        # 磁盘上会让沙箱一直编译失败，"修复坏节点"永远修不好，所以这里把
        # 本次跑过、且本轮不再产出的旧文件清掉。
        touched_nodes = {
            str(n) for slot in planned.values() for n in (slot.get("nodes") or [])
        }
        current_paths = {info["path"] for info in file_infos}
        pruned: list[dict] = []
        for info in list(project.files or []):
            if not isinstance(info, dict) or not info.get("path"):
                continue
            path = info["path"]
            if path in current_paths:
                continue
            record_nodes = {
                n.strip() for n in str(info.get("node") or "").split(",") if n.strip()
            }
            # 只清理「本轮重跑节点独占」的旧文件：多节点共用的、或别的节点产出
            # 的文件一律保留，避免修复一个节点把别的节点成果删掉。
            if not record_nodes or not record_nodes.issubset(touched_nodes):
                continue
            try:
                stale = _safe_project_path(project_dir, path)
            except ValueError:  # pragma: no cover - 历史脏数据中的非法路径
                continue
            try:
                if stale.is_file():
                    stale.unlink()
            except OSError as exc:  # pragma: no cover - 文件被占用/权限异常
                logger.warning(
                    f"[ProjectSave] 清理旧产物 {path} 失败: {exc}"
                )  # pragma: no cover
                continue  # pragma: no cover
            pruned.append(info)
        if pruned:
            logger.info(
                f"[ProjectSave] 清理节点重跑后的旧产物 {len(pruned)} 个: "
                f"{', '.join(str(i.get('path')) for i in pruned[:5])}"
            )
            pruned_paths = {str(i.get("path")) for i in pruned}
            project.files = [
                info
                for info in (project.files or [])
                if not (isinstance(info, dict) and str(info.get("path")) in pruned_paths)
            ]

        # 以 path 为键合并：重复执行同一任务时覆盖旧记录，避免文件列表膨胀
        by_path: dict[str, dict] = {}
        for info in list(project.files or []):
            if isinstance(info, dict) and info.get("path"):
                by_path[info["path"]] = info
        for info in file_infos:
            by_path[info["path"]] = info

        existing_files = list(by_path.values())
        project.files = existing_files
        project.file_count = len(existing_files)
        project.total_size = sum(int(f.get("size", 0)) for f in existing_files)
        if phase == "node" and (getattr(project, "status", None) or "ready") != "building":
            # 执行期间一律 building：上一轮可能是 partial/broken，用户点开项目页
            # 应该看到"正在生成"，而不是上一轮的结论。
            project.status = "building"
        await db.commit()

    logger.info(
        f"[ProjectSave/{phase}] 项目 {project.name}：写盘 {len(file_infos)} 个文件，"
        f"累计 {project.file_count} 个，冲突 {len(conflicts)}"
    )
    return out

# ---- _flush_subtask_output [orig 1035-1089] ----
async def _flush_subtask_output(task_id: str, subtask_id: str) -> None:
    """节点完成即落盘（独立会话，失败不影响任务推进）。

    这是"部分落盘"的入口：只要某个节点产出了合格代码，它在磁盘上就已经存在，
    后面任何节点挂掉都不会把它带走。
    """
    from app.db import async_session

    try:
        async with async_session() as db:
            subtask = (
                await db.execute(select(SubTask).where(SubTask.id == subtask_id))
            ).scalar_one_or_none()
            if subtask is None or subtask.status != "completed":
                return
            task = (
                await db.execute(select(TaskModel).where(TaskModel.id == task_id))
            ).scalar_one_or_none()
            if task is None:
                return
            planned, _ = _collect_planned([subtask])
            if not planned:
                return
            # 增量落盘只允许写"本节点独占"的文件：如果同一路径在 DAG 里
            # 还被别的节点声明，先不写，交给最终 _collect_planned 做冲突判定。
            # 否则节点 B 的增量提交会立刻覆盖节点 A 刚写的内容。
            dag_def = getattr(task, "dag_definition", None)
            owners_by_file: dict[str, set[str]] = {}
            if isinstance(dag_def, dict):
                for n in dag_def.get("nodes") or []:
                    nid = str(n.get("node_id") or "")
                    for f in n.get("files") or []:
                        owners_by_file.setdefault(
                            normalize_rel_path(str(f)), set()
                        ).add(nid)
            allowed: dict = {}
            for rel, slot in planned.items():
                owners = owners_by_file.get(normalize_rel_path(rel))
                if owners and owners != {str(subtask.node_id)}:
                    logger.warning(
                        f"[ProjectSave] 节点 {subtask.node_id} 试图写非独占文件 "
                        f"{rel}（归属 {sorted(owners)}），延迟到最终收敛"
                    )
                    continue
                allowed[rel] = slot
            if not allowed:
                return
            out = await _engine_attr("_persist_planned", _persist_planned)(db, task, allowed, phase="node")
            if out.get("skipped_conflicts"):
                logger.error(
                    f"[ProjectSave] 节点 {subtask.node_id} 产出与其它节点冲突，"
                    f"已拒绝写入: {[i['path'] for i in out['skipped_conflicts']]}"
                )
    except Exception as exc:
        logger.warning(f"[ProjectSave] 节点产物落盘失败（不影响任务）: {exc}")

# ---- _settle_aborted_project [orig 1092-1143] ----
async def _settle_aborted_project(task_id: str) -> dict:
    """任务被中止（失败/取消/超时/异常）后收敛项目：独立会话，尽力而为。

    为什么单独开 session：中止时 execute_task 手里的会话可能已被 rollback 或
    正处在 CancelledError 传播中，拿它写库会把"保住已完成产物"这件事也一起带走。

    为什么按子任务终态判断而不是任务状态：执行超时是 wait_for 取消协程，
    task.status 此刻仍是 running；只有子任务状态能说明"到底跑完了几个节点"。

    一个节点都没完成时直接返回：没有产物可保，不应该在项目页留下一个空的
    "半成品"。
    """
    from app.db import async_session

    try:
        async with async_session() as db:
            task = (
                await db.execute(select(TaskModel).where(TaskModel.id == task_id))
            ).scalar_one_or_none()
            if task is None:
                return {}
            subtasks = list(
                (await db.execute(select(SubTask).where(SubTask.task_id == task_id)))
                .scalars()
                .all()
            )
            if not any(st.status == "completed" for st in subtasks):
                return {}
            if getattr(task, "status", "") == "cancelled":
                outcome = "cancelled"
            else:
                outcome = "failed"

            # 被强行中断的节点会停在 running/waiting/verifying：不就地收敛的话，
            # manifest 里会写进"永远在执行"的节点，续跑时也无法从干净的终态开始。
            unfinished = [
                st for st in subtasks
                if st.status in ("pending", "waiting", "running", "healing", "verifying")
            ]
            for st in unfinished:
                st.status = "failed"
                st.error_message = st.error_message or "执行被中止（超时/取消/进程退出），未产出结果"
                st.completed_at = st.completed_at or utcnow()
            if unfinished:
                await db.commit()

            return await _engine_attr("_finalize_project", _finalize_project)(db, task, outcome)
    except BaseException as exc:
        # 这里可能正处在 CancelledError 传播中：清理失败只能记日志，
        # 不能盖掉原始的中止原因。
        logger.warning(f"[ProjectSave] 中止任务 {task_id[:8]} 产物落盘失败: {exc}")
        return {}

# ---- _finalize_project [orig 1146-1393] ----
async def _finalize_project(db: AsyncSession, task: TaskModel, outcome: str) -> dict:
    """任务结束时收敛项目状态：补写全部产物 + 编译验证 + 状态定档。

    outcome: completed / failed / cancelled
    返回 {"project", "status", "verify", "broken_nodes", "saved"}
    """
    from app.core.sandbox import verify_project

    result: dict = {
        "project": None,
        "status": "",
        "verify": None,
        "broken_nodes": [],
        "saved": 0,
    }
    try:
        subtask_result = await db.execute(select(SubTask).where(SubTask.task_id == task.id))
        subtasks = list(subtask_result.scalars().all())
        planned, node_files = _collect_planned(subtasks)

        completed = [st for st in subtasks if st.status == "completed"]
        failed = [st for st in subtasks if st.status == "failed"]

        if not planned:
            logger.info(f"[ProjectSave] 任务 {task.id[:8]} 没有代码产物，跳过项目收敛")
            return result

        persist = await _engine_attr("_persist_planned", _persist_planned)(db, task, planned, phase="final")
        project = persist["project"]
        if project is None:
            return result
        result["project"] = project
        result["saved"] = len(persist["written"] or [])

        project_dir = _projects_dir() / project.id
        spec = {}
        if isinstance(getattr(task, "dag_definition", None), dict):
            spec = task.dag_definition.get("project") or {}
        skipped_conflicts = list(persist.get("skipped_conflicts") or [])

        # 只有"任务跑完了"才做编译验证：失败任务的半成品本来就不完整，
        # 拿它去编译只会得到一屏必然的错误。
        verify = None
        if outcome == "completed":
            verify = await verify_project(
                project_dir,
                language=spec.get("language") or "",
                entry_points=spec.get("entry_points") or [],
            )
            if skipped_conflicts:
                from app.core.sandbox import StageResult

                verify.stages.append(
                    StageResult(
                        "ownership",
                        False,
                        errors=[
                            f"文件 {item['path']} 被多个节点写入且内容不一致"
                            f"（{', '.join(str(n) for n in item.get('nodes') or [])}），"
                            "已拒绝覆盖写入"
                            for item in skipped_conflicts[:5]
                        ],
                    )
                )
                verify.ok = False
            # 缺件检查：规划里声明"某个节点要产出 app/main.py"，结果谁都没写出来。
            # 这种情况 compileall 是过得去的（少一个文件不报错），沙箱会说"验证通过"，
            # 但项目按规划根本起不来——这正是"能跑"最典型的假阳性。
            # 只把**入口文件**缺失判为失败：其它文件少一个不一定影响启动，
            # 一律判死会把正常项目打成 broken，反而制造新的误报。
            missing, missing_nodes = _missing_entry_files(subtasks, project_dir, spec)
            if missing:
                from app.core.sandbox import StageResult

                verify.stages.append(
                    StageResult(
                        "entry",
                        False,
                        errors=[
                            f"入口文件 {p} 未生成（规划声明要产出，实际文件不存在）"
                            for p in missing[:5]
                        ],
                    )
                )
                verify.ok = False
                result["missing_entries"] = missing
                logger.warning(
                    f"[ProjectSave] 任务 {task.id[:8]} 入口文件未产出: "
                    f"{', '.join(missing[:5])}"
                )
            result["verify"] = verify.to_dict()

            broken_nodes: list[str] = []
            # 缺件的责任节点也要进 broken_nodes，否则"自动修复"只重跑编译出错的
            # 节点，漏掉"该写却没写"的那个，修完还是缺文件。
            for node in missing_nodes:
                if node not in broken_nodes:
                    broken_nodes.append(node)
            # 冲突文件的责任节点同样进 broken_nodes：修复轮按节点重跑，
            # 否则项目会一直 broken 但不知道该修谁。
            for item in skipped_conflicts:
                for node in item.get("nodes") or []:
                    if node not in broken_nodes:
                        broken_nodes.append(node)
            result["conflict_paths"] = [
                item["path"] for item in skipped_conflicts
            ]
            owned = {normalize_rel_path(p): p for p in planned}
            legacy_broken: list[str] = []
            for path in verify.broken_files:
                rel = normalize_rel_path(path)
                slot = planned.get(path) or planned.get(owned.get(rel, ""), {})
                if not slot:
                    # 编译不过、但这次任务没有任何节点声明产出它：多半是上一轮
                    # 留下的坏文件。修复轮只重跑本次任务的节点，永远修不到它，
                    # 对上"怎么修都还是 broken"的用户必须说清楚是哪几个文件。
                    legacy_broken.append(rel or path)
                    continue
                for node in slot.get("nodes", []):
                    if node not in broken_nodes:
                        broken_nodes.append(node)
            result["broken_nodes"] = broken_nodes
            result["legacy_broken"] = legacy_broken
            result["broken_paths"] = verify.broken_files

        if outcome == "completed":
            if verify is None or not verify.ok:
                status = "broken"
            elif (list(getattr(verify, "degraded", None) or [])
                  or not getattr(verify, "verified", True)):
                # 第五种状态：节点全部完成、没有编译错误，但验证有缺口
                # （没做类型检查/没做启动验证/语言不支持）。过去它被写成
                # "ready + 未全验"，用户看到"就绪"就以为全都验过了。
                status = "unverified"
            else:
                status = "ready"
        else:
            # 半成品：有产物就保留，并明确告诉用户"不完整"
            status = "partial"

        project.status = status
        project.status_detail = {
            "outcome": outcome,
            "task_id": task.id,
            "completed_nodes": len(completed),
            "failed_nodes": [
                {
                    "node": str(st.node_id or st.id),
                    "description": (st.description or "")[:80],
                    "error": (st.error_message or "")[:300],
                }
                for st in failed
            ],
            "total_nodes": len(subtasks),
            "saved_files": project.file_count,
            "message": _status_message(status, len(completed), len(subtasks)),
        }
        if result.get("missing_entries"):
            # 说清楚"哪里不完整"：只说"编译未通过"会让人去翻一堆没问题的文件
            project.status_detail["missing_entries"] = result["missing_entries"][:5]
            project.status_detail["message"] += (
                f"；入口文件未生成：{', '.join(result['missing_entries'][:3])}"
            )
        if result.get("conflict_paths"):
            conflicts = list(result["conflict_paths"])
            project.status_detail["conflict_files"] = conflicts[:20]
            project.status_detail["message"] += (
                f"；{len(conflicts)} 个文件被多个节点写入且内容不一致，"
                f"已拒绝覆盖：{', '.join(conflicts[:3])}"
            )
        # 记住"哪些文件/节点编译不过"：broken 项目的修复入口（续跑只重跑这些
        # 节点）靠它定位，否则用户只能整任务重跑。
        if verify is not None:
            project.status_detail["broken_files"] = list(result.get("broken_paths") or [])[:20]
            project.status_detail["broken_nodes"] = list(result.get("broken_nodes") or [])
            degraded = list(getattr(verify, "degraded", None) or [])
            if status == "unverified":
                # 不能一边说"就绪/编译验证通过"一边说"没做类型检查"：结论要
                # 一致。直接沿用沙箱自己的结论（它会区分"编译过了但没验全"
                # 和"压根没验"，例如 Java/Go 这种暂不支持的语言）。
                project.status_detail["verify_degraded"] = (
                    degraded[:5] or ["未完成完整验证（部分检查被跳过）"]
                )
                project.status_detail["message"] = (
                    f"全部 {len(completed)}/{len(subtasks)} 个节点完成，"
                    f"{verify.summary()}"
                )
        legacy_broken = (result.get("legacy_broken") or []) if verify is not None else []
        if legacy_broken:
            project.status_detail["legacy_broken_files"] = legacy_broken[:20]
            project.status_detail["message"] += (
                f"；另有 {len(legacy_broken)} 个历史文件编译不过"
                f"（{', '.join(legacy_broken[:3])}{'…' if len(legacy_broken) > 3 else ''}），"
                "它们不是本次任务的产物，需手动修改或删除"
            )
        if verify is not None:
            project.verify = verify.to_dict()
        elif status == "partial":
            # 半成品没有做编译验证（本来就不完整），旧的验证结论对应的是上一批
            # 文件，留着会让人以为"这份代码验证过了"
            project.verify = {
                "ok": None,
                "stages": [],
                "skipped": "半成品未做编译验证（任务未跑完）",
            }
        await db.commit()

        _write_manifest(
            project_dir,
            {
                "version": 1,
                "project_id": project.id,
                "task_id": task.id,
                "intent_id": task.intent_id,
                "outcome": outcome,
                "status": status,
                "updated_at": utcnow().isoformat() + "Z",
                "nodes": {
                    str(st.node_id or st.id): {
                        "status": st.status,
                        "description": (st.description or "")[:120],
                        "files": node_files.get(str(st.node_id or st.id), []),
                        "error": (st.error_message or "")[:300] if st.status != "completed" else "",
                    }
                    for st in subtasks
                },
                "verify": (verify.to_dict() if verify is not None else project.verify or {}),
            },
        )

        logger.info(
            f"[ProjectSave] 任务 {task.id[:8]} 收敛为 {status}："
            f"{len(completed)}/{len(subtasks)} 个节点完成，"
            f"{project.file_count} 个文件"
            + (f"，编译验证{'通过' if verify and verify.ok else '未通过'}" if verify else "")
        )
        result["status"] = status
        return result
    except Exception as exc:
        logger.warning(f"[ProjectSave] 项目收敛失败（不影响任务状态）: {exc}")
        try:
            await db.rollback()
        except Exception as exc:  # pragma: no cover - 回滚失败属双故障
            log_swallowed(
                __name__, "_finalize_project", exc, level="warning"
            )  # pragma: no cover
        return result


# ---- _status_message [orig 1461-1470] ----
def _status_message(status: str, completed: int, total: int) -> str:
    if status == "ready":
        return f"全部 {total} 个节点完成，编译验证通过"
    if status == "unverified":
        return f"全部 {total} 个节点完成，但没有完成完整验证（详见验证结论）"
    if status == "broken":
        return f"{completed}/{total} 个节点完成，但编译验证未通过"
    if status == "partial":
        return f"半成品：{completed}/{total} 个节点完成，已完成的代码已保留"
    return f"生成中：{completed}/{total} 个节点完成"

# ---- _save_code_to_project [orig 1473-1500] ----
async def _save_code_to_project(db: AsyncSession, task: TaskModel):
    """兼容入口：把当前任务所有已完成节点的产物一次性落盘。

    保留这个名字是因为它是"项目级落盘"的稳定语义入口（任务结束、测试、
    手工修复都用它）；实际写盘与状态维护都在 _persist_planned 里。
    """
    subtask_result = await db.execute(select(SubTask).where(SubTask.task_id == task.id))
    subtasks = list(subtask_result.scalars().all())
    planned, _ = _collect_planned(subtasks)
    if not planned:
        logger.info(f"[ProjectSave] 任务 {task.id[:8]} 没有代码产物，跳过落盘")
        return
    await _engine_attr("_persist_planned", _persist_planned)(db, task, planned, phase="final")

    # 项目级一致性校验：跨文件 import 是否都能落到真实文件上。
    # 编译验证（sandbox）比它更严格，这里只保留轻量静态检查用于日志。
    spec = {}
    if isinstance(getattr(task, "dag_definition", None), dict):
        spec = task.dag_definition.get("project") or {}
    report = validate_project_files(
        {rel: slot["content"] for rel, slot in planned.items()},
        language=spec.get("language") or "python",
        entry_points=spec.get("entry_points") or [],
    )
    for item in report["errors"][:10]:
        logger.warning(f"[ProjectSave] 项目校验: {item}")
    for item in report["warnings"][:10]:  # pragma: no cover - 仅日志输出
        logger.warning(f"[ProjectSave] 项目校验: {item}")  # pragma: no cover
