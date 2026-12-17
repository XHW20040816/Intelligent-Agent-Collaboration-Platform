"""托管进程跨 worker 注册表与控制面（Redis）。

多 worker 部署下，托管子进程只属于拉起它的那个 worker（进程句柄不可跨
进程共享），但**控制面**可以走 Redis：

- **注册表**：属主 worker 启动成功后写入 ``iacp:managed:agent:<id>``
  （属主 worker、pid、endpoint、state），由 lifespan 循环周期续期并顺带
  校验本地句柄还活着；属主崩溃后条目随 TTL 消失，其它 worker 据此如实
  报告"不在运行"，而不是各自凭空臆断。
- **双启防护**：启动前 ``SET NX`` 预留，防止两个 worker 并发拉起同一
  Agent（进程内 ``_pending`` 集合只覆盖本进程）。
- **停止路由**：本 worker 不持有句柄时，经 pub/sub 向属主下发停止指令并
  等待 ACK；超时未确认则如实报错，不做"只清 DB 端点"的假停止。

fail-open 原则：Redis 不可用时注册表操作静默降级（返回 None / False），
不阻塞本 worker 的正常生命周期；此时多 worker 语义退化为与旧版一致。
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid

from loguru import logger

from app.core.observability import log_swallowed
from app.core.redis_client import get_pubsub_redis, get_redis

MANAGED_PREFIX = "iacp:managed:agent:"
ACK_PREFIX = "iacp:managed:ack:"
CTL_CHANNEL = "iacp:managed:ctl"
# 注册表 TTL 必须 ≫ 心跳周期（lifespan 循环 30s），留足抖动余量；
# 属主崩溃后条目在 TTL 内消失，其它 worker 与 keepalive 判定才收敛。
REGISTRY_TTL = 90
RESERVE_TTL = 30
STOP_ACK_TIMEOUT = 6.0


def worker_key() -> str:
    """当前进程的注册表身份；与 worker 注册表（iacp:worker:<pid>）同构。"""
    return str(os.getpid())


async def reserve(agent_id: str, ttl: int = RESERVE_TTL) -> bool:
    """启动前跨 worker 预留（SET NX）。False 表示已被其它 worker 占住。"""
    try:
        r = await get_redis()
        return bool(
            await r.set(
                f"{MANAGED_PREFIX}{agent_id}",
                json.dumps({"worker": worker_key(), "state": "starting"}),
                ex=ttl,
                nx=True,
            )
        )
    except Exception as exc:  # noqa: BLE001 - Redis 不可用时退化为尽力而为
        log_swallowed(__name__, "managed_registry_reserve", exc, level="debug")
        return True


async def register(agent_id: str, payload: dict, ttl: int = REGISTRY_TTL) -> None:
    """启动成功后写入完整条目（覆盖 starting 预留）。"""
    try:
        r = await get_redis()
        entry = {"worker": worker_key(), **payload, "state": "running"}
        await r.set(f"{MANAGED_PREFIX}{agent_id}", json.dumps(entry), ex=ttl)
    except Exception as exc:  # noqa: BLE001
        log_swallowed(__name__, "managed_registry_register", exc, level="debug")


async def get_entry(agent_id: str) -> dict | None:
    """读取注册表条目；Redis 不可用或无条目返回 None（视为未知/未运行）。"""
    try:
        r = await get_redis()
        raw = await r.get(f"{MANAGED_PREFIX}{agent_id}")
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        return json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        log_swallowed(__name__, "managed_registry_get", exc, level="debug")
        return None


async def has_entry(agent_id: str) -> bool | None:
    """keepalive 判定用的三态查询：True 有条目 / False 无条目 / None 未知。

    与 ``get_entry`` 的区别在 Redis 故障语义：None 明确表示"判不了"，
    调用方必须 fail-open，不能把"未知"当成"属主已死"去杀进程。
    """
    try:
        r = await get_redis()
        return bool(await r.exists(f"{MANAGED_PREFIX}{agent_id}"))
    except Exception as exc:  # noqa: BLE001
        log_swallowed(__name__, "managed_registry_has", exc, level="debug")
        return None


async def delete_entry(agent_id: str) -> None:
    try:
        r = await get_redis()
        await r.delete(f"{MANAGED_PREFIX}{agent_id}")
    except Exception as exc:  # noqa: BLE001
        log_swallowed(__name__, "managed_registry_delete", exc, level="debug")


async def running_ids() -> set[str]:
    """全集群范围内"声称在运行"的托管 Agent id 集合（本地之外的部分）。"""
    ids: set[str] = set()
    try:
        r = await get_redis()
        prefix_len = len(MANAGED_PREFIX)
        async for key in r.scan_iter(match=f"{MANAGED_PREFIX}*", count=200):
            ids.add(key[prefix_len:] if isinstance(key, str) else key.decode()[prefix_len:])
    except Exception as exc:  # noqa: BLE001
        log_swallowed(__name__, "managed_registry_scan", exc, level="debug")
    return ids


async def heartbeat_owned(ttl: int = REGISTRY_TTL) -> int:
    """续期本 worker 持有的注册表条目，并顺带校验本地句柄还活着。

    属主 worker 是唯一权威：句柄已退出（崩溃）就删除条目，让全集群尽快
    收敛到"不在运行"；句柄正常则续期。Redis 不可用时跳过本轮。
    """
    from app.services.agent_runtime import runtime_manager

    renewed = 0
    try:
        r = await get_redis()
        prefix_len = len(MANAGED_PREFIX)
        async for key in r.scan_iter(match=f"{MANAGED_PREFIX}*", count=200):
            raw = await r.get(key)
            if not raw:
                continue
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            try:
                entry = json.loads(raw)
            except ValueError:
                await r.delete(key)
                continue
            if entry.get("worker") != worker_key():
                continue
            agent_id = (
                key[prefix_len:] if isinstance(key, str) else key.decode()[prefix_len:]
            )
            if runtime_manager.is_running(agent_id):
                await r.set(key, raw, ex=ttl)
                renewed += 1
            else:
                # 句柄没了还占着注册表会挡住重启与 keepalive 判定，主动清掉
                await r.delete(key)
    except Exception as exc:  # noqa: BLE001
        log_swallowed(__name__, "managed_registry_heartbeat", exc, level="debug")
    return renewed


async def request_remote_stop(
    agent_id: str, entry: dict, timeout: float = STOP_ACK_TIMEOUT
) -> dict | None:
    """向属主 worker 下发停止指令并等待 ACK；超时返回 None（未确认）。"""
    req_id = uuid.uuid4().hex
    try:
        r = await get_redis()
        await r.publish(
            CTL_CHANNEL,
            json.dumps({
                "req": req_id,
                "action": "stop",
                "agent_id": agent_id,
                "worker": entry.get("worker"),
            }),
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = await r.get(f"{ACK_PREFIX}{req_id}")
            if raw:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                return json.loads(raw)
            await asyncio.sleep(0.2)
        return None
    except Exception as exc:  # noqa: BLE001
        log_swallowed(__name__, "managed_registry_remote_stop", exc, level="warning")
        return None


async def _handle_ctl_message(payload: dict) -> None:
    """处理一条停止指令：校验属主身份 → 本地回收 → 写 ACK。"""
    from app.services.agent_runtime import runtime_manager

    agent_id = str(payload.get("agent_id") or "")
    if not agent_id or payload.get("action") != "stop":
        return
    entry = await get_entry(agent_id)
    # 重复指令/竞态防御：条目属主与指令声明不一致时不操作、也不回 ACK，
    # 让发起方超时后走"未确认"的诚实失败路径。
    if entry is None or entry.get("worker") != payload.get("worker"):
        return
    if entry.get("worker") != worker_key():
        return
    ok = await asyncio.to_thread(runtime_manager.stop, agent_id)
    if ok:
        await delete_entry(agent_id)
    try:
        r = await get_redis()
        await r.set(
            f"{ACK_PREFIX}{payload.get('req')}",
            json.dumps({"ok": ok, "worker": worker_key()}),
            ex=15,
        )
    except Exception as exc:  # noqa: BLE001
        log_swallowed(__name__, "managed_ctl_ack", exc, level="warning")


async def ctl_loop() -> None:
    """订阅控制通道并处理指令（lifespan 后台任务，每个 worker 一个）。

    订阅必须走 `get_pubsub_redis()`（独立池、socket_timeout=None）：业务池在
    redis-py 8 下默认 5 秒读超时，空闲 5 秒即抛 TimeoutError，导致每 5 秒
    误重连一次并刷 WARNING。Redis 断连时 pubsub.listen() 仍会抛异常：
    外层 `ctl_loop_resilient` 负责退避重连。
    """
    r = await get_pubsub_redis()
    pubsub = r.pubsub()
    await pubsub.subscribe(CTL_CHANNEL)
    try:
        async for msg in pubsub.listen():
            if msg.get("type") != "message":
                continue
            data = msg.get("data")
            if isinstance(data, bytes):
                data = data.decode("utf-8")
            try:
                payload = json.loads(data)
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            try:
                await _handle_ctl_message(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单条指令失败不拖垮订阅
                log_swallowed(__name__, "managed_ctl_message", exc, level="warning")
    finally:
        try:
            await pubsub.aclose()
        except Exception as exc:  # noqa: BLE001
            log_swallowed(__name__, "managed_ctl_close", exc, level="debug")


async def ctl_loop_resilient() -> None:
    """ctl_loop 的重连包装：Redis 抖动断开后退避重试，取消时干净退出。"""
    while True:
        try:
            await ctl_loop()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ManagedAgent] 控制通道断开，5s 后重连: {exc}")
            await asyncio.sleep(5)


async def release_owned_entries() -> None:
    """worker 退出时删除自己持有的注册表条目（缩短其它 worker 的误判窗口）。"""
    from app.services.agent_runtime import runtime_manager

    try:
        r = await get_redis()
        async for key in r.scan_iter(match=f"{MANAGED_PREFIX}*", count=200):
            raw = await r.get(key)
            if not raw:
                continue
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if entry.get("worker") == worker_key():
                await r.delete(key)
        # 本 worker 持有的句柄已由 runtime_manager.shutdown 回收，这里兜底清残余
        for agent_id in list(runtime_manager._procs):  # noqa: SLF001 - 同包内清理
            await delete_entry(agent_id)
    except Exception as exc:  # noqa: BLE001
        log_swallowed(__name__, "managed_registry_release", exc, level="debug")
