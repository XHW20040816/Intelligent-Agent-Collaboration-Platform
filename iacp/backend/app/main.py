import asyncio
import os
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger
from sqlalchemy import func, inspect, select, text

from app.api.deps import check_system_health
from app.api.v1.router import api_router
from app.config import get_worker_count, is_production, settings
from app.core.auth_middleware import BearerAuthMiddleware
from app.core.instance import install_log_context, instance_id, workload_kind
from app.core.observability import log_swallowed
from app.core.origin_guard import OriginGuardMiddleware
from app.core.redis_client import (
    close_redis,
    redis_health_check,
    refresh_worker_registry,
    task_heartbeat_alive,
    unregister_worker,
)
from app.db import async_session, engine
from app.models.task import Task
from app.services.agent_service import schedule_discovery_index_rebuild
from app.services.intent_service import fail_stale_parsing_intents
from app.services.maintenance import purge_refresh_tokens, run_message_cleanup

# 新增表一律进这张清单：库停在旧迁移时必须启动即失败，而不是等到
# 动态成团执行到一半才因为缺表报错。
REQUIRED_TABLES = {
    "agents", "projects", "intents", "tasks", "subtasks", "messages",
    "agent_groups", "group_members", "teams", "organizations", "organization_quotas",
}
# 关键列用于识别“表存在但结构过旧”的库
REQUIRED_COLUMNS = {
    # owner_id：智能体按用户隔离（缺列会让"我的智能体"列表直接抛 SQL 错误）
    "agents": {"base_url", "api_key_prefix", "last_error", "auth_token_enc", "owner_id"},
    "intents": {"semantic_context", "project_id", "owner_id"},
    # status/status_detail/verify 是项目状态机依赖的列。早期版本只检查 owner_id，
    # 库停在旧迁移时启动会"通过"，随后所有项目接口都因缺列 500。
    "projects": {"owner_id", "status", "status_detail", "verify"},
    "tasks": {"owner_id"},
    # 知识条目的归属列 + 可见性 ACL 四列：缺任何一列，知识列表/详情/质量报告
    # 都会在查询时 500。只靠版本号拦不住"列没加、版本号已盖章"的库
    # （手工改库、恢复旧备份后补版本号）。
    "knowledge_articles": {
        "owner_id", "visibility", "project_id", "team_id", "content_hash",
    },
    # token_version 是中间件每个认证请求都要读的列（改密后作废旧 access token）。
    # 库停在旧迁移时必须启动即失败：否则服务正常起来，但所有鉴权请求都因
    # 缺列抛 SQL 错误，表现是"整站 503"，排查成本极高。
    "users": {"token_version", "team_id", "org_id"},
    "teams": {"name"},
    "organizations": {"name", "slug", "status"},
    "organization_quotas": {"org_id", "enabled"},
}
# 必须与 alembic head 一致——不再手写迁移号，而是启动时从迁移脚本目录动态
# 解析 head（新增迁移后自动跟随，不会出现"常量停在上一版"的假告警）。
# 解析失败（目录异常/多 head）时返回 None，_check_schema 会降级为只做列检查。
def _alembic_head() -> str | None:
    """从 migrations 目录解析当前迁移链的 head 版本号。

    注意：ScriptDirectory 需要传 migrations 根目录（内部约定到 <dir>/versions
    下扫描迁移文件），传 versions 本身会得到空结果。
    """
    from alembic.script import ScriptDirectory

    migrations_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "migrations")
    )
    try:
        heads = ScriptDirectory(migrations_dir).get_heads()
    except Exception:
        return None
    if len(heads) != 1:
        # 迁移链分叉（两个分支各自加了迁移）时无法确定目标版本，_check_schema
        # 会降级成"只查列"，版本漂移被静默掩盖。这里必须喊出来，否则要等到
        # 某个接口因为缺表/缺列 500 才会发现。
        logger.warning(
            f"[Startup] 迁移链存在 {len(heads)} 个 head：{sorted(heads)}，"
            "请先执行 alembic merge 合并，否则不校验迁移版本"
        )
        return None
    return heads[0]


async def _check_schema() -> bool:
    """启动时检查迁移是否已执行；建表只由 Alembic 负责，避免两套结构来源。"""
    try:
        # 列快照要覆盖"要求列"里出现的所有表（含 knowledge_articles 这类
        # 不在 REQUIRED_TABLES 里的表），否则它们的列检查会永远判定缺失。
        checked_tables = set(REQUIRED_TABLES) | set(REQUIRED_COLUMNS)
        async with engine.connect() as conn:
            snapshot = await conn.run_sync(
                lambda sync_conn: {
                    "tables": set(inspect(sync_conn).get_table_names()),
                    "columns": {
                        t: {c["name"] for c in inspect(sync_conn).get_columns(t)}
                        for t in checked_tables
                        if t in inspect(sync_conn).get_table_names()
                    },
                }
            )
            version = None
            if "alembic_version" in snapshot["tables"]:
                result = await conn.execute(text("SELECT version_num FROM alembic_version"))
                version = result.scalar()
    except Exception as exc:
        logger.error(f"[Startup] 数据库连接失败: {exc}")
        return False

    missing = REQUIRED_TABLES - snapshot["tables"]
    if missing:
        logger.error(
            "[Startup] 数据库表结构缺失 "
            f"({', '.join(sorted(missing))})，请先执行: alembic upgrade head"
        )
        return False

    outdated = []
    for table, required in REQUIRED_COLUMNS.items():
        absent = required - snapshot["columns"].get(table, set())
        if absent:
            outdated.append(f"{table}.{','.join(sorted(absent))}")
    if outdated:
        logger.error(
            "[Startup] 数据库列缺失 "
            f"({'; '.join(outdated)})，请先执行: alembic upgrade head"
        )
        return False

    expected = _alembic_head()
    if expected is None:
        logger.warning(
            "[Startup] 无法解析 alembic head（迁移目录缺失或多 head），"
            "跳过版本比对，仅保留列结构检查"
        )
    elif version != expected:
        # fail fast：结构不匹配时带病启动，比直接退出危险得多——接口会以一种
        # 看起来像业务错误的方式（500/字段缺失）持续失败，排查成本高得多。
        logger.error(
            f"[Startup] 迁移版本不匹配：当前 {version or '未记录'}，"
            f"期望 {expected}。请执行 alembic upgrade head"
        )
        return False
    return True


async def _warn_open_registration() -> None:
    """空库 + 未配置引导令牌 = 首个注册者自动成为管理员。

    这是本地演示最省事、上线最危险的一种默认：谁先注册谁就拿到 admin
    （改 Agent 密钥、看全部证据、无限提交任务烧 LLM）。启动时明确说出来，
    避免部署到公网后才发现。
    """
    if (settings.bootstrap_admin_token or "").strip():
        return
    try:
        from app.models.user import User

        async with async_session() as session:
            total = (
                await session.execute(select(func.count()).select_from(User))
            ).scalar() or 0
    except Exception:
        return
    if total == 0:
        message = (
            "[Startup] 安全提示：系统还没有任何用户，且 BOOTSTRAP_ADMIN_TOKEN 为空 —— "
            "第一个调用 /auth/register 的人会直接成为管理员。公网部署前请设置该变量。"
        )
        if is_production():
            raise RuntimeError(
                message + " 生产环境已拒绝启动：请先设置 BOOTSTRAP_ADMIN_TOKEN。"
            )
        logger.warning(message)


async def recover_orphan_tasks(min_idle_seconds: int = 60) -> int:
    """回收"执行者已死"的 running 任务：优先重新投递，超过上限才判失败。

    判据是执行引擎周期性续期的 Redis 心跳，而不是执行锁是否被持有：
    - 进程崩溃后锁会残留到 TTL（task_timeout+300s），只看锁会让任务卡一小时；
    - 多 worker 滚动重启时，正在执行的 worker 仍有心跳，不会被误杀。

    DB 行即持久化队列：重投 = running → pending（原子条件更新、累计次数）+
    未完成子任务重置，再交给后台执行入口；已完成节点保留，等价于自动续跑。
    超过 orphan_requeue_max_attempts 才收敛为 failed，避免必崩任务无限重投。

    心跳只在 Redis 可用时有效；拿不到结果（None）时跳过，避免误伤。
    """
    recovered = 0
    async with async_session() as session:
        running = (
            await session.execute(select(Task).where(Task.status == "running"))
        ).scalars().all()

    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        seconds=min_idle_seconds
    )
    for task in running:
        alive = await task_heartbeat_alive(task.id)
        if alive is not False:
            continue  # 仍存活，或 Redis 不可用无法判断
        if task.updated_at and task.updated_at > cutoff:
            continue  # 刚进入 running，给执行引擎一个心跳周期

        if await _requeue_or_fail_orphan(task.id):
            recovered += 1
    return recovered


def _audit_permission_matrix() -> None:
    """启动自检：写接口必须登记鉴权规则，或在路由上声明权限依赖。

    中间件对"未命中规则"的路径只要求登录，靠路由内的 owner 校验兜底；
    新增接口漏写兜底就等于对所有登录用户开放。这里把结果打进启动日志，
    自检本身失败不能阻止启动。
    """
    try:
        from app.core.permissions import unguarded_write_routes

        unguarded = unguarded_write_routes(app.routes)
    except Exception as e:  # noqa: BLE001 - 自检失败只降级为告警
        logger.warning(f"[Startup] 鉴权矩阵自检失败: {e}")
        return
    if unguarded:
        logger.error(
            f"[Startup] {len(unguarded)} 个写接口未登记鉴权规则，当前仅要求登录："
            + ", ".join(unguarded)
        )


async def _requeue_or_fail_orphan(task_id: str) -> bool:
    """把无心跳的 running 任务重新入队；达到重投上限时收敛为 failed。"""
    from sqlalchemy import update

    from app.core.execution_engine import _fail_task, _finalize_project
    from app.core.execution_router import (
        enqueue_pro_command,
        is_external_mode,
    )
    from app.core.redis_client import force_release_lock
    from app.models.task import SubTask

    async with async_session() as session:
        task = (
            await session.execute(select(Task).where(Task.id == task_id))
        ).scalar_one_or_none()
        if task is None or task.status != "running":
            return False
        profile = getattr(task, "runtime_profile", "flash") or "flash"

        attempts = int(task.dispatch_attempts or 0)
        can_requeue = (
            settings.orphan_requeue_enabled
            and attempts < settings.orphan_requeue_max_attempts
        )

        if can_requeue:
            # 原子 running → pending 并累加重投次数：多 worker 看门狗只有一个成功
            claimed = await session.execute(
                update(Task)
                .where(Task.id == task_id, Task.status == "running")
                .values(status="pending", dispatch_attempts=attempts + 1)
            )
            if claimed.rowcount != 1:  # pragma: no cover - 多 worker 抢占竞态
                await session.rollback()  # pragma: no cover
                return False
            # 未完成子任务回到 pending；已完成/已取消保留（等价于续跑）
            await session.execute(
                update(SubTask)
                .where(
                    SubTask.task_id == task_id,
                    SubTask.status.notin_(("completed", "cancelled")),
                )
                .values(
                    status="pending",
                    error_message=None,
                    started_at=None,
                    completed_at=None,
                )
            )
            if is_external_mode() and profile == "pro":
                # Pro 重投命令与状态变更同事务，Relay 稍后发布
                enqueue_pro_command(session, task, "execution.requested", extra={"action": "requeue"})
            await session.commit()
            next_attempt = attempts + 1
        else:
            await session.rollback()

    if not can_requeue:
        await _fail_task(task_id, "执行进程异常退出（任务已无执行心跳，且超过自动重投上限）")
        # 进程崩溃没有走正常的任务收尾：这里补一次项目收敛，否则已完成节点的
        # 产物会一直停在 building（"生成中"），用户永远等不到结果。
        try:
            async with async_session() as settle:
                fresh = (
                    await settle.execute(select(Task).where(Task.id == task_id))
                ).scalar_one_or_none()
                if fresh is not None:
                    await _finalize_project(settle, fresh, "failed")
        except Exception as e:
            logger.warning(f"[Watchdog] 任务 {task_id[:8]} 产物收敛失败: {e}")
        return True

    # 执行者确认死亡后遗留的执行锁 TTL 可能长达一小时，必须先强制清理才能重投
    await force_release_lock(f"task:exec:{task_id}")
    if is_external_mode():
        if profile == "flash":
            from app.core.redis_client import push_flash_task

            await push_flash_task(task_id)
        # Pro 的 Outbox 命令已在上面同事务写入
    else:
        from app.core.execution_router import dispatch_after_commit as _dispatch

        async with async_session() as fresh_session:
            fresh = (
                await fresh_session.execute(select(Task).where(Task.id == task_id))
            ).scalar_one_or_none()
        if fresh is not None:
            await _dispatch(fresh, preclaimed=False)
    logger.warning(
        f"[Watchdog] 任务 {task_id[:8]}（{profile}）执行进程已消失，"
        f"自动重新投递（第 {next_attempt} 次）"
    )
    return True


async def _worker_registry_loop() -> None:
    """周期性刷新活跃 worker 数（兜底 uvicorn --workers / gunicorn 未注入环境变量）。"""
    while True:
        try:
            count = await refresh_worker_registry()
            # 本 worker 持有的托管进程注册表条目同步续期：属主是唯一权威，
            # 句柄已退出的条目会被顺带清掉，全集群状态才能收敛。
            from app.services import agent_runtime_registry

            await agent_runtime_registry.heartbeat_owned()
            if count > 1 and get_worker_count() == 1:
                logger.debug(f"[Startup] 注册表探测到 {count} 个 worker（环境变量未设置）")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"[Startup] worker 注册表刷新失败: {e}")
        await asyncio.sleep(30)


async def _managed_ctl_supervised() -> None:
    """托管进程控制通道的重连包装：Redis 抖动断开后退避重试。

    取消（worker 退出）时直接透传，不做任何清理——注册表条目的最终释放
    在 lifespan finally 里统一处理。
    """
    from app.services.agent_runtime_registry import ctl_loop_resilient

    await ctl_loop_resilient()


async def _run_single_leader(lock_name: str, ttl_seconds: int, action) -> None:
    """多副本 API 下的单实例后台任务：拿不到 leader 锁直接跳过本轮。

    单 worker / Redis 不可用时 acquire_lock 会退化为进程内锁，不会影响本地运行。
    """
    from app.core.redis_client import acquire_lock, release_lock

    token = await acquire_lock(lock_name, ttl_seconds=ttl_seconds, retry_times=0)
    if token is None:
        return
    try:
        await action()
    finally:
        await release_lock(lock_name, token)


async def _orphan_watchdog_loop() -> None:
    """周期性回收孤儿任务：worker 崩溃后不会再有 wait_for 看门狗收敛状态。"""
    while True:
        await asyncio.sleep(60)

        async def _tick() -> None:
            fixed = await recover_orphan_tasks()
            if fixed:
                logger.warning(f"[Watchdog] 已回收 {fixed} 个无心跳的 running 任务")

        try:
            await _run_single_leader("maintenance:orphan_watchdog", 60, _tick)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[Watchdog] 孤儿任务回收失败: {e}")


async def _autoscaler_loop() -> None:
    """周期性按队列深度评估扩缩容：恢复/暂停空闲 Agent 实例。"""
    from app.db import async_session
    from app.services.autoscaler import evaluate

    interval = max(30, settings.autoscaler_interval_seconds)
    while True:
        await asyncio.sleep(interval)

        async def _tick() -> None:
            async with async_session() as session:
                await evaluate(session)

        try:
            await _run_single_leader("maintenance:autoscaler", interval, _tick)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[Autoscaler] 扩缩容评估失败: {e}")


async def _graph_reconcile_loop() -> None:
    """图投影自动对账：启动后补一次，之后按周期只补缺失。

    Neo4j 是派生索引，不能把"图丢了"留给人工脚本：运行期事件投影
    （``agent:*`` 概念 + 执行图）一旦缺失，查询会静默少数据。这里只补
    缺失、不清空图，失败也只告警——图不可用不能反过来影响主链路。
    """
    if not settings.neo4j_enabled or not settings.neo4j_reconcile_enabled:
        return
    await asyncio.sleep(max(1, settings.neo4j_reconcile_initial_delay_seconds))
    first = True
    while True:
        trigger = "startup" if first else "scheduled"
        first = False

        async def _tick(bound_trigger: str = trigger) -> None:
            from app.db import async_session
            from app.services import graph_projection

            async with async_session() as session:
                result = await graph_projection.auto_reconcile(session, trigger=bound_trigger)
            if result.get("written_ok"):
                logger.warning(
                    f"[Graph] 自动补齐图投影 {result['written_ok']} 个节点"
                    f"（missing={result.get('missing', {}).get('total', 0)}）"
                )

        try:
            await _run_single_leader("maintenance:graph_reconcile", 300, _tick)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[Graph] 图投影自动对账失败（不影响主链路）: {e}")

        interval = settings.neo4j_reconcile_interval_seconds
        if interval <= 0:
            return
        await asyncio.sleep(interval)


async def _jwt_rotation_loop() -> None:
    """每天检查一次文件密钥环，active key 到期后自动轮换。"""
    from app.core import jwt_keys

    while True:
        await asyncio.sleep(3600)
        try:
            rotated = await asyncio.to_thread(jwt_keys.rotate_if_due)
            if rotated:
                logger.warning(f"[JWT] 密钥自动轮换：{rotated['old_kid']} -> {rotated['new_kid']}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"[JWT] 自动轮换失败: {exc}")


async def _message_cleanup_loop() -> None:
    """周期性清理 messages 表（协议审计日志会无限增长）。

    多 worker 下由 run_message_cleanup 内部的 Redis 锁保证只有一个进程执行。
    同一循环顺带执行分片上传会话 GC（各自有独立 Redis 锁与间隔）。
    """
    while True:
        try:
            await run_message_cleanup()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[Maintenance] messages 清理失败: {e}")

        # refresh_tokens 每次登录/刷新都新增一行，过期与已撤销的行必须定期清理，
        # 否则表会随登录次数线性膨胀。与 messages 清理解耦：关掉 messages
        # 清理不应该顺带让这张表无限增长。
        try:
            token_stats = await purge_refresh_tokens()
            if token_stats.get("expired") or token_stats.get("stale_revoked"):
                logger.info(
                    "[Maintenance] refresh_tokens 清理完成："
                    f"过期 {token_stats['expired']} 条，"
                    f"撤销超期 {token_stats['stale_revoked']} 条"
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # pragma: no cover - 清理失败仅告警
            logger.warning(f"[Maintenance] refresh_tokens 清理失败: {e}")  # pragma: no cover

        # 分片上传会话 GC：用户中途关页/断网后的 uploading 会话与孤儿分片
        from app.services.maintenance import run_upload_gc

        try:
            await run_upload_gc()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[Maintenance] 上传会话 GC 失败: {e}")

        # 审计日志保留期清理：把 AUDIT_RETENTION_DAYS 从"配置文件里的承诺"
        # 变成真正会执行的任务（截断最旧记录并推进哈希链锚点）。
        from app.services.maintenance import run_audit_purge

        try:
            await run_audit_purge()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[Maintenance] 审计日志清理失败: {e}")

        # Pro 过程数据保留期清理（幂等记录 / Outbox / Checkpoint）
        from app.services.pro_retention import run_pro_retention

        try:
            await run_pro_retention()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[Maintenance] Pro 数据清理失败: {e}")
        await asyncio.sleep(max(60, settings.message_cleanup_interval))


async def shutdown_managed_agents() -> None:
    """回收「我的智能体」托管子进程（后端退出时调用）。

    这些子进程不在 asyncio 任务表里，lifespan 的 cancel 波及不到；不显式
    stop 就会留下孤儿进程继续占端口、继续向平台发心跳（看起来"还活着"）。
    terminate + wait 最长阻塞数秒，必须放线程池；回收失败只告警，不能让
    退出流程卡住。
    """
    from app.services.agent_runtime import runtime_manager

    try:
        await asyncio.to_thread(runtime_manager.shutdown)
    except Exception as exc:  # noqa: BLE001 - 退出路径不能因回收失败中断
        log_swallowed(__name__, "shutdown_managed_agents", exc, level="warning")


@asynccontextmanager
async def lifespan(app: FastAPI):
    install_log_context()
    logger.info(
        f"[Startup] 实例 {instance_id()} 启动（workload={workload_kind()}，"
        f"workers={get_worker_count()}）"
    )
    # 非生产模式意味着整套安全兜底失效：自助注册默认开放、/docs 可访问、
    # Cookie 不要求 Secure、关键密钥缺失不再 fail-fast。通过隧道或公网域名
    # 对外时这就是线上配置，必须在启动日志里说清楚。
    if not is_production():
        logger.warning(
            f"[Startup] ENVIRONMENT={settings.environment}（非生产模式）："
            "自助注册与 /docs 默认开放、密钥 fail-fast 不生效。"
            "对外提供访问请改用 ENVIRONMENT=production + deploy/aliyun/.env.production"
        )
    if not settings.trust_proxy_headers:
        # 经 nginx/cpolar 转发时 request.client.host 恒为代理地址，所有用户共用
        # 一个 IP 桶：登录失败 20 次/5 分钟即锁死全站，50 次/小时封禁 24 小时，
        # 而且封禁发生在密码校验之前，管理员也进不来。
        logger.warning(
            "[Startup] TRUST_PROXY_HEADERS=false：前面若有反向代理，按 IP 的"
            "登录限流/封禁会退化成全站共享一个桶（20 次失败即全站无法登录）"
        )
    # 运行期依赖契约：配置选中的后端必须真的装得上。历史行为是"装不上就换
    # 一个等价实现"，于是同一个任务在两台机器上跑的是两套代码，覆盖率再高
    # 也证明不了语义一致；而演示机最常见的状态恰好是"只装了基础依赖"。
    # 这里在启动期一次性拒绝，报错里写清缺哪个包、哪个开关触发的。
    from app.core.runtime_requirements import assert_runtime_ready, describe_backends

    assert_runtime_ready()
    logger.info(f"[Startup] 执行面后端：{describe_backends()}")

    schema_ready = await _check_schema()
    if not schema_ready:
        raise RuntimeError("数据库结构检查失败，请执行 alembic upgrade head 后重启")

    # 多 worker 部署下，Redis 承担跨进程锁、限流、取消信号和 WebSocket 广播，
    # 不可用时必须在启动阶段失败，避免静默降级成错误行为。
    if get_worker_count() > 1:
        redis_ok, redis_msg = await redis_health_check()
        if not redis_ok:
            raise RuntimeError(
                f"多 worker 部署要求 Redis 可用（{redis_msg}），请先启动 Redis 后重启"
            )
        logger.info(f"[Startup] 多 worker 模式（{get_worker_count()} workers），Redis 已就绪")

    if schema_ready:
        # 注册当前 worker：仅靠 WEB_CONCURRENCY 无法识别 `uvicorn --workers N`
        # 之类未注入环境变量的多进程部署，运行期用注册表兜底探测。
        await refresh_worker_registry()

        # 空库 + 无引导令牌时，首个注册者会成为管理员：启动就说清楚
        try:
            await _warn_open_registration()
        except RuntimeError:
            raise
        except Exception as e:
            logger.debug(f"[Startup] 开放注册检查失败: {e}")

        # 启动恢复：上次进程退出时仍在 running 的任务不会再有人推进。
        # 判据是执行心跳（进程存活才会续期），多 worker 滚动重启不会误伤。
        try:
            recovered = await recover_orphan_tasks(min_idle_seconds=30)
            if recovered:
                logger.warning(
                    f"[Startup] 已重新投递/收敛 {recovered} 个无执行心跳的 running 任务"
                )
        except Exception as e:
            logger.error(f"[Startup] 孤儿任务恢复失败: {e}")

        # 意图解析在请求内完成，进程中断时可能残留 parsing 状态
        try:
            fixed = await fail_stale_parsing_intents()
            if fixed:
                logger.warning(f"[Startup] 已将 {fixed} 个超时 parsing 意图标记为 failed")
        except Exception as e:
            logger.error(f"[Startup] 清理 parsing 意图失败: {e}")

        # Agent 语义发现索引在启动时后台重建一次
        schedule_discovery_index_rebuild()

        # 自定义角色从数据库加载到进程内权限缓存
        try:
            from app.core.role_sync import load_roles
            from app.db import async_session

            async with async_session() as session:
                await load_roles(session)
        except Exception as e:
            logger.error(f"[Startup] 加载自定义角色失败: {e}")

        # 权限点 seed（幂等）+ 路径规则缓存预热 + pubsub 失效订阅
        perm_syncer = None
        try:
            from app.db import async_session
            from app.services.permission_registry import (
                ensure_loaded,
                seed_builtin_points,
                subscribe_invalidation_resilient,
            )

            async with async_session() as session:
                await seed_builtin_points(session)
                await ensure_loaded(session)
            perm_syncer = asyncio.create_task(subscribe_invalidation_resilient())
        except Exception as e:
            logger.warning(f"[Startup] 权限注册表初始化失败（规则回退内置常量）: {e}")

        # 鉴权矩阵自检：写接口若既没命中路径规则、也没在函数级声明
        # require_admin / require_permission，就只剩"登录即可"这层。新增
        # 路由忘记登记时必须在启动日志里看到，而不是静默对所有登录用户开放。
        _audit_permission_matrix()

        # 密钥管理姿态自检：明文密钥环 / 只读环境变量 / 生产未接 KMS 都在启动
        # 日志里显式告警，避免"文档写了接 KMS、实际还在读明文"。严格模式
        # （JWT_REQUIRE_KMS=true）已在 build_provider 阶段拒绝启动。
        try:
            from app.core.kms import posture_issues

            for issue in posture_issues():
                logger.warning(f"[KMS] {issue}")
        except Exception as e:  # pragma: no cover - 自检失败不阻断启动
            logger.warning(f"[KMS] 姿态自检失败: {e}")

        # 向量栈可用性自检：chromadb / sentence-transformers 是可选依赖，
        # 缺失时证据层与语义检索按降级模式跳过（不拖垮任务执行）。启动日志里
        # 显式写一行，避免"部署漏装依赖、检索一直空、以为是索引没建"。
        try:
            from app.core.rag import vector_stack_missing

            missing = vector_stack_missing()
            if missing:
                logger.warning(
                    f"[RAG] 向量栈缺失（{', '.join(missing)}），证据层与语义检索降级为不可用；"
                    "如需启用请安装 requirements.txt 中的 chromadb / sentence-transformers"
                )
            else:
                logger.info("[RAG] 向量栈依赖齐备（按需懒加载，启动不占内存）")
        except Exception as e:  # pragma: no cover - 自检失败不阻断启动
            logger.warning(f"[RAG] 依赖自检失败: {e}")

        # 运行期看门狗：worker 崩溃后没有 wait_for 收敛任务状态，需要周期回收
        watchdog = asyncio.create_task(_orphan_watchdog_loop())
        registry = asyncio.create_task(_worker_registry_loop())
        # 托管进程控制通道：订阅跨 worker 停止指令（每个 worker 一个订阅者）
        managed_ctl = asyncio.create_task(
            _managed_ctl_supervised()
        )
        # messages 表维护：启动后先跑一次，之后按周期执行
        cleaner = asyncio.create_task(_message_cleanup_loop())
        jwt_rotator = asyncio.create_task(_jwt_rotation_loop())
        # 自定义角色跨进程同步：订阅到变更广播后重载本进程缓存
        from app.core.role_sync import role_sync_loop

        role_syncer = asyncio.create_task(role_sync_loop())

        # 扩缩容看门狗：按队列深度自动暂停/恢复 Agent 实例
        autoscaler_loop = None
        if settings.autoscaler_enabled:
            autoscaler_loop = asyncio.create_task(_autoscaler_loop())

        # 图投影自动对账：Neo4j 只是派生索引，启动后补一次、之后周期补缺失
        graph_reconciler = None
        if settings.neo4j_enabled and settings.neo4j_reconcile_enabled:
            graph_reconciler = asyncio.create_task(_graph_reconcile_loop())

        # embedded 模式没有独立 Relay/Notification Worker：进程内补一条事件桥，
        # 否则 Pro 的 Outbox 事件永远到不了 WebSocket（本地演示看不到实时进度）。
        embedded_bridge: list[asyncio.Task] = []
        from app.core.execution_router import is_external_mode

        if not is_external_mode():
            from app.pro.outbox import relay_loop
            from app.workers.notification_worker import _main as notification_main

            bridge_stop = asyncio.Event()
            embedded_bridge = [
                asyncio.create_task(relay_loop(bridge_stop)),
                asyncio.create_task(notification_main(bridge_stop)),
            ]
            logger.info("[Startup] embedded 模式已启动 Outbox Relay + Notification 桥接")
    else:  # pragma: no cover - 结构检查失败会直接抛错，此分支仅防御未来改动
        watchdog = None
        registry = None
        managed_ctl = None
        cleaner = None
        jwt_rotator = None
        role_syncer = None
        perm_syncer = None
        autoscaler_loop = None
        graph_reconciler = None
        embedded_bridge = []

    try:
        yield
    finally:
        bg_tasks = [t for t in (watchdog, registry, cleaner, jwt_rotator, role_syncer, perm_syncer, autoscaler_loop, graph_reconciler, managed_ctl) if t is not None]
        bg_tasks.extend(embedded_bridge)
        for bg in bg_tasks:
            bg.cancel()
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)
        # 回收「我的智能体」托管子进程：它们不在 asyncio 任务里，不会被上面
        # 的 cancel 波及；不主动 stop 就会变成孤儿进程继续占端口、继续发心跳。
        await shutdown_managed_agents()
        # 清掉本 worker 持有的托管注册表条目，缩短其它 worker 的误判窗口
        from app.services import agent_runtime_registry

        try:
            await agent_runtime_registry.release_owned_entries()
        except Exception as e:
            logger.debug(f"[Startup] 托管注册表清理失败: {e}")
        await unregister_worker()
        await close_redis()


# API 文档开关：公网部署设 DOCS_ENABLED=false，/docs、/redoc、/openapi.json
# 全部下线（404）。nginx 层另有硬屏蔽，这里是应用层双保险。
_docs_kwargs = (
    {}
    if settings.docs_enabled
    else {"docs_url": None, "redoc_url": None, "openapi_url": None}
)
app = FastAPI(title="IACP API", version="1.0.0", lifespan=lifespan, **_docs_kwargs)

app.add_middleware(OriginGuardMiddleware)
app.add_middleware(BearerAuthMiddleware)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """补齐基础安全响应头；TLS/HSTS 仍由反向代理负责。"""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    return response


# CORS 必须最后注册：Starlette 里后注册的中间件在更外层，只有 CORS 在最外层，
# BearerAuth / OriginGuard 直接返回的 401、403 才会带上 Access-Control-* 头。
# 否则跨域部署时浏览器把 401 当成网络错误，前端的刷新续期链路会直接断掉。
_cors_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router, prefix="/api/v1")


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception: {exc}\n{traceback.format_exc()}")
    # 不向客户端泄露内部异常细节（SQL、路径、堆栈信息等）
    return JSONResponse(
        status_code=500,
        content={"detail": "服务器内部错误"},
    )


@app.get("/health")
async def health():
    # 与 /api/v1/health 一致：公开探活只返回整体状态，不泄露内部组件细节。
    result = await check_system_health()
    return {"status": result.get("status", "unknown"), "graph": result.get("graph", "unknown")}


@app.get("/health/live")
async def health_live():
    """存活探针：只证明进程还能响应 HTTP，不检查任何外部依赖。

    与 ``/health`` 的区别在于语义：数据库或 Redis 抖动时，``/health`` 会变成
    degraded，若直接拿它做 liveness，kubelet 会把所有 API 副本一起重启——
    重启既修不好下游，又会在重启窗口里放大故障。liveness 只回答
    "这个容器还需要被重启吗"，依赖问题交给 readiness 摘流量。
    """
    return {"status": "alive", "instance": instance_id(), "workload": workload_kind()}


@app.get("/health/ready")
async def health_ready(response: Response):
    """就绪探针：依赖不可用返回 503，摘出 Service 端点但不重启容器。

    数据库不可用时 API 无法提供任何业务能力，继续接流量只会产生 500，
    因此 readiness 必须跟随依赖状态；恢复后自动重新加入端点。
    """
    result = await check_system_health()
    ready = result.get("status") == "ok"
    response.status_code = 200 if ready else 503
    return {
        "status": "ready" if ready else "not_ready",
        "instance": instance_id(),
        "workload": workload_kind(),
        "graph": result.get("graph", "unknown"),
    }

