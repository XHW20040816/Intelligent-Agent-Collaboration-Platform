"""
自愈模块 — 断路器、故障转移、降级策略、自适应重试。

组件:
- CircuitBreaker: 基于 Redis 的断路器，三种状态 CLOSED → OPEN → HALF_OPEN
- AgentFailover: 同类型 Agent 故障转移
- DegradationStrategy: 任务降级 (full_cycle → code_agent → LLM 纯文本兜底，
  见 DEGRADATION_CHAIN；None 表示不走 Agent 协议、直接由 LLM 纯文本执行)
- AdaptiveRetry: 自适应参数调整 (降低温度、简化 prompt)
"""
from __future__ import annotations

import asyncio
import time
from enum import Enum
from typing import Any, Awaitable, Callable

from loguru import logger

from app.core.observability import log_swallowed


async def _check_task_cancelled(task_id: str) -> bool:
    """检查任务是否已被取消（惰性导入避免循环依赖）。"""
    if not task_id:
        return False
    try:
        from app.core.redis_client import check_cancellation
        return await check_cancellation(task_id)
    except Exception:
        return False


class TaskCancelledError(Exception):
    """任务已被取消的异常，用于在自愈流程中中断执行。"""
    pass


class CircuitOpenError(RuntimeError):
    """断路器 OPEN 跳过主 Agent；保留原因给群内求助与最终错误信息。"""


# ═══════════════════════════════════════════════════════════════════
# 配置
# ═══════════════════════════════════════════════════════════════════

HEALING_CONFIG = {
    "base_backoff_seconds": 5,
    "max_backoff_seconds": 30,
    # 断路器参数
    "circuit_failure_threshold": 3,       # 连续失败 N 次 → OPEN
    "circuit_half_open_timeout": 60,      # OPEN 后等 N 秒 → HALF_OPEN
    "circuit_success_to_close": 2,        # HALF_OPEN 需连续成功 N 次 → CLOSED
    # 故障转移
    "failover_max_agents": 2,             # 最多尝试 N 个备用 Agent
    # 降级
    "degradation_enabled": True,
}


def _get_max_retries() -> int:
    """获取 max_retries，优先读取 config.settings，回退到默认值。"""
    try:
        from app.config import settings
        return settings.max_retries
    except Exception:
        return 3


def get_healing_config() -> dict:
    """返回自愈重试的参数配置。"""
    return HEALING_CONFIG


# 断路器状态唯一来源是 Redis。Redis 不可用时统一按「放行」处理（fail-open），
# 不再维护进程内状态，避免同一 Agent 在不同进程/不同时间出现判定不一致。
# ═══════════════════════════════════════════════════════════════════
# 断路器 (Circuit Breaker) — 基于 Redis，多进程共享
# ═══════════════════════════════════════════════════════════════════

class CircuitState(str, Enum):
    """断路器状态：closed（正常）→ open（熔断）→ half_open（试探恢复）。"""
    CLOSED = "closed"         # 正常通行
    OPEN = "open"             # 熔断，拒绝请求
    HALF_OPEN = "half_open"   # 试探恢复


class CircuitBreaker:
    """基于 Redis 的断路器，状态机多进程共享。

    每个 Agent 在 Redis 中存储一个 hash (cb:{agent_key})，字段:
        state, failures, successes, opened_at, probe, probe_token, generation

    状态机:
        CLOSED ──(连续失败 >= threshold)──▶ OPEN
        OPEN ──(超时 timeout 秒后)─────▶ HALF_OPEN
        HALF_OPEN ──(成功 >= success_to_close)──▶ CLOSED
        HALF_OPEN ──(再次失败)──────────▶ OPEN
    """

    PREFIX = "cb:"

    def _key(self, agent_key: str) -> str:
        return f"{self.PREFIX}{agent_key}"

    async def _get_redis(self):
        from app.core.redis_client import get_redis
        return await get_redis()

    async def _read(self, agent_key: str) -> dict:
        try:
            r = await self._get_redis()
            data = await r.hgetall(self._key(agent_key))
        except Exception as e:
            logger.warning(f"[CircuitBreaker] Redis 不可用，按 CLOSED 处理: {e}")
            return {"state": CircuitState.CLOSED, "failures": "0", "successes": "0", "opened_at": "0"}
        if not data:
            return {"state": CircuitState.CLOSED, "failures": "0", "successes": "0", "opened_at": "0"}
        return {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v for k, v in data.items()}

    async def acquire_request(self, agent_key: str) -> tuple[bool, str]:
        """原子获取执行许可；HALF_OPEN 探测返回用于结果校验的令牌。"""
        lua = """
        local key = KEYS[1]
        local timeout = tonumber(ARGV[1])
        local now = tonumber(ARGV[2])

        local state = redis.call('HGET', key, 'state') or 'closed'
        local opened_at = tonumber(redis.call('HGET', key, 'opened_at') or '0')

        if state == 'open' then
            if now - opened_at >= timeout then
                local generation = redis.call('HINCRBY', key, 'generation', 1)
                redis.call('HSET', key, 'state', 'half_open', 'successes', '0',
                           'probe', '1', 'probe_token', generation, 'opened_at', now)
                return {1, tostring(generation)}
            end
            return {0, ''}
        elseif state == 'half_open' then
            local probe = redis.call('HGET', key, 'probe')
            if probe == '1' and now - opened_at < timeout then
                return {0, ''}
            end
            local generation = redis.call('HINCRBY', key, 'generation', 1)
            redis.call('HSET', key, 'probe', '1', 'probe_token', generation, 'opened_at', now)
            return {1, tostring(generation)}
        end
        return {1, ''}
        """
        try:
            r = await self._get_redis()
            result = await r.eval(lua, 1, self._key(agent_key),
                                  HEALING_CONFIG["circuit_half_open_timeout"],
                                  int(time.time()))
            return bool(result[0]), str(result[1])
        except Exception as e:
            logger.warning(f"[CircuitBreaker] Redis 不可用，fail-open 放行: {e}")
            return True, ""

    async def allow_request(self, agent_key: str) -> bool:
        """检查是否允许请求；需要记录探测结果时使用 acquire_request。"""
        allowed, _ = await self.acquire_request(agent_key)
        return allowed

    async def record_success(self, agent_key: str, probe_token: str = "") -> None:
        """记录一次成功调用；过期探测结果不能覆盖新探测或 OPEN 状态。"""
        lua = """
        local key = KEYS[1]
        local threshold = tonumber(ARGV[1])
        local probe_token = ARGV[2]
        local state = redis.call('HGET', key, 'state') or 'closed'

        if state == 'half_open' then
            local current_token = redis.call('HGET', key, 'probe_token') or ''
            if probe_token == '' or current_token ~= probe_token then
                return 0
            end
            redis.call('HSET', key, 'failures', '0', 'probe', '0')
            local successes = tonumber(redis.call('HINCRBY', key, 'successes', 1) or '0')
            if successes >= threshold then
                redis.call('HSET', key, 'state', 'closed', 'successes', '0', 'probe', '0')
            end
        elseif state == 'closed' then
            redis.call('HSET', key, 'failures', '0')
        end
        return 1
        """
        try:
            r = await self._get_redis()
            await r.eval(lua, 1, self._key(agent_key),
                         HEALING_CONFIG["circuit_success_to_close"],
                         probe_token)
        except Exception as e:
            logger.warning(f"[CircuitBreaker] Redis 不可用，忽略成功记录: {e}")

    async def record_failure(self, agent_key: str, probe_token: str = "") -> None:
        """记录一次失败调用；过期探测结果不能覆盖新探测或 OPEN 状态。"""
        lua = """
        local key = KEYS[1]
        local threshold = tonumber(ARGV[1])
        local now = tonumber(ARGV[2])
        local probe_token = ARGV[3]
        local state = redis.call('HGET', key, 'state') or 'closed'

        if state == 'half_open' then
            local current_token = redis.call('HGET', key, 'probe_token') or ''
            if probe_token == '' or current_token ~= probe_token then
                return 0
            end
            redis.call('HINCRBY', key, 'failures', 1)
            redis.call('HSET', key, 'state', 'open', 'opened_at', now, 'probe', '0')
        elseif state == 'closed' then
            local failures = tonumber(redis.call('HINCRBY', key, 'failures', 1) or '0')
            redis.call('HSET', key, 'last_failure_at', now)
            if failures >= threshold then
                redis.call('HSET', key, 'state', 'open', 'opened_at', now, 'probe', '0')
            end
        end
        return 1
        """
        try:
            r = await self._get_redis()
            await r.eval(lua, 1, self._key(agent_key),
                         HEALING_CONFIG["circuit_failure_threshold"],
                         int(time.time()),
                         probe_token)
        except Exception as e:
            logger.warning(f"[CircuitBreaker] Redis 不可用，忽略失败记录: {e}")

    async def get_state(self, agent_key: str) -> CircuitState:
        """读取某 Agent 当前的断路器状态。"""
        data = await self._read(agent_key)
        return CircuitState(data.get("state", CircuitState.CLOSED))

    async def reset(self, agent_key: str) -> None:
        """清除某 Agent 的断路器记录，恢复为 closed。"""
        try:
            r = await self._get_redis()
            await r.delete(self._key(agent_key))
        except Exception as exc:
            log_swallowed(__name__, "reset", exc, level="warning")


# 全局单例
_circuit_breaker: CircuitBreaker | None = None


def get_circuit_breaker() -> CircuitBreaker:
    """获取进程内共享的断路器单例。"""
    global _circuit_breaker
    if _circuit_breaker is None:
        _circuit_breaker = CircuitBreaker()
    return _circuit_breaker


# ═══════════════════════════════════════════════════════════════════
# 降级策略
# ═══════════════════════════════════════════════════════════════════

DEGRADATION_CHAIN: dict[str, list[str | None]] = {
    # full_cycle → 只生成代码 → LLM 纯文本兜底
    "full_cycle": ["code_agent", None],
    "code_generation": [None],
    "test_generation": [None],
    "code_review": [None],
    "doc_generation": [None],
}


def get_degradation_agent_types(original_type: str) -> list[str | None]:
    """获取降级链路。

    None 表示最终兜底：直接用 LLM 以纯文本方式执行，不再走 Agent 协议。

    Example:
        original_type = "full_cycle"
        → ["code_agent", None]
        表示先尝试 code_agent，失败后用 LLM 纯文本
    """
    return DEGRADATION_CHAIN.get(original_type, [None])


# ═══════════════════════════════════════════════════════════════════
# 自适应参数调整
# ═══════════════════════════════════════════════════════════════════

class AdaptiveParams:
    """根据重试次数动态调整 LLM 调用参数。"""

    @staticmethod
    def for_attempt(attempt: int, base_temperature: float = 0.3) -> dict:
        """重试次数越大 → 温度越高（增加随机性尝试不同输出）。"""
        temp = min(base_temperature + attempt * 0.15, 0.9)
        return {
            "temperature": round(temp, 2),
        }

    @staticmethod
    def simplify_prompt(base_prompt: str, attempt: int) -> str:
        """重试时追加"更简短"的收敛指令，但 **不截断 prompt**。

        历史实现是 `base_prompt[:500]` / `base_prompt[:200]`：code_agent 的 prompt
        有 500+ 字符，截断把任务描述、用户意图、输出格式示例一起切掉了。
        第 2 次重试只剩 200 字符的开场白（连任务是什么都没有），模型只能瞎写，
        于是"自愈重试"反而比首次更差，最后以校验失败告终。

        任务描述是 prompt 里唯一不可省的部分，所以只追加指令、不删内容：
        降低输出规模靠"少写解释/少写无关文件"，不靠删掉需求。
        """
        if attempt <= 0:
            return base_prompt
        if attempt == 1:
            return (
                f"{base_prompt}\n\n"
                "注意：请直接输出最核心的结果，不要额外解释，缩短输出。"
            )
        return (
            f"{base_prompt}\n\n"
            "要求：只输出最关键的部分，省略解释性文字和无关文件，不要输出占位代码。"
        )


# ═══════════════════════════════════════════════════════════════════
# 指数退避重试 (保留原有功能)
# ═══════════════════════════════════════════════════════════════════

async def with_retry(
    fn: Callable[[], Awaitable[Any]],
    max_retries: int | None = None,
    on_retry: Callable[[int, Exception], Awaitable[None]] | None = None,
) -> Any:
    """带指数退避的重试执行器。"""
    if max_retries is None:
        max_retries = _get_max_retries()

    base = HEALING_CONFIG["base_backoff_seconds"]
    cap = HEALING_CONFIG["max_backoff_seconds"]
    last_exc: Exception | None = None

    for attempt in range(max_retries + 1):
        try:
            return await fn()
        except Exception as e:
            last_exc = e
            if attempt < max_retries:
                delay = min(base * (2 ** attempt), cap)
                if on_retry:
                    await on_retry(attempt + 1, e)
                await asyncio.sleep(delay)

    raise last_exc  # type: ignore[misc]


# ═══════════════════════════════════════════════════════════════════
# 自愈编排器 (组合断路器 + 故障转移 + 降级)
# ═══════════════════════════════════════════════════════════════════

class AttemptContext:
    """单次重试尝试的上下文，传给回调函数。"""

    def __init__(self):
        self.attempt: int = 0                 # 当前重试次数 (0 = 首次)
        self.agent_id: str | None = None      # 当前使用的 Agent ID
        self.agent_type: str = "code_agent"   # 当前尝试的 agent_type
        self.failed_agent_ids: list[str] = [] # 本子任务已失败的 Agent
        self.is_degraded: bool = False        # 是否已进入降级模式
        self.degradation_level: int = 0       # 降级层级
        self.last_error: Exception | None = None  # 最近一次失败的原因（群内求助时告知成员）


async def self_healing_execute(
    primary_agent_id: str | None,
    agent_type: str,
    db,  # AsyncSession
    execute_with_agent: Callable[[str, str, str], Awaitable[dict]],
    execute_llm_fallback: Callable[[str, int], Awaitable[dict]],
    on_attempt: Callable[[AttemptContext, Exception | None], Awaitable[None]] | None = None,
    query_text: str = "",
    task_id: str = "",
    find_backup: Callable[[AttemptContext, list[str]], Awaitable[dict | None]] | None = None,
    owner_id: str = "",
) -> dict:
    """自愈编排：断路器 + 故障转移 + 降级策略 的完整执行流程。

    执行顺序:
    1. 检查主 Agent 断路器状态
    2. 断路器关闭 → 尝试主 Agent
    3. 主 Agent 失败 → （可选）群内求助：由 find_backup 找自愿接手的成员
    4. 断路器打开 / 主 Agent 失败 / 求助无果 → 查找同类型备用 Agent
    5. 所有 Agent 不可用 / 失败 → 降级策略
    6. 降级耗尽 → LLM 纯文本兜底

    Args:
        primary_agent_id: 首选 Agent ID (可为 None)
        agent_type: 智能体类型
        db: 数据库会话
        execute_with_agent: 使用特定 Agent 执行的函数 (agent_id, agent_type, attempt) -> dict
        execute_llm_fallback: LLM 兜底函数 (agent_type, attempt) -> dict
        on_attempt: 每次尝试后的回调，参数 (AttemptContext, 异常或 None)
        find_backup: 主 Agent 失败后的群内求助回调 (ctx, 已失败的 Agent ID 列表) -> {id, name} | None。
            返回 None、抛异常或接手者也失败时，继续走原有的同类型备用链路。

    Returns:
        执行结果 dict

    Raises:
        RuntimeError: 所有策略均失败
    """
    from app.services.agent_service import (
        list_online_agents,
    )

    cb = get_circuit_breaker()
    ctx = AttemptContext()
    ctx.agent_type = agent_type
    ctx.failed_agent_ids = []
    # 记录最后一次失败的真实原因：所有策略耗尽后只抛"自愈失败"会让调用方
    # （子任务 error_message、前端、日志）看不到根因，排查时只能靠猜。
    last_error: Exception | None = None

    # ─── 阶段 1: 断路器检查 + 主 Agent ────────────────────────────────
    if primary_agent_id:
        if await _check_task_cancelled(task_id):
            raise TaskCancelledError(f"任务 {task_id} 已被取消")
        allowed, probe_token = await cb.acquire_request(primary_agent_id)
        if not allowed:
            logger.warning(
                f"[SelfHealing] 断路器 OPEN，跳过主 Agent {primary_agent_id[:8]}..."
            )
            # 跳过不等于没有原因：求助成员与最终错误都要能看到"熔断"这个根因
            circuit_error = CircuitOpenError(
                f"断路器 OPEN，跳过主 Agent {primary_agent_id}"
            )
            ctx.last_error = circuit_error
            last_error = circuit_error
            ctx.failed_agent_ids.append(primary_agent_id)
        else:
            try:
                ctx.agent_id = primary_agent_id
                ctx.attempt = 0
                result = await execute_with_agent(primary_agent_id, agent_type, 0)
                await cb.record_success(primary_agent_id, probe_token)
                if on_attempt:
                    await on_attempt(ctx, None)
                return result
            except Exception as e:
                await cb.record_failure(primary_agent_id, probe_token)
                ctx.failed_agent_ids.append(primary_agent_id)
                ctx.last_error = e
                last_error = e
                logger.warning(
                    f"[SelfHealing] 主 Agent {primary_agent_id[:8]} 失败: {e}"
                )

    # ─── 阶段 1.5: 群内求助（仅动态成团模式启用）──────────────────────
    # 求助是增强能力：回调异常、无人应答或接手者失败都不能改变原有自愈结果。
    if find_backup is not None and ctx.failed_agent_ids:
        if await _check_task_cancelled(task_id):
            raise TaskCancelledError(f"任务 {task_id} 已被取消")
        helper = None
        try:
            helper = await find_backup(ctx, list(ctx.failed_agent_ids))
        except Exception as exc:
            log_swallowed(__name__, "find_backup", exc, level="warning")
        if helper and helper.get("id"):
            helper_id = str(helper["id"])
            allowed, probe_token = await cb.acquire_request(helper_id)
            if allowed:
                ctx.agent_id = helper_id
                ctx.attempt += 1
                try:
                    logger.info(
                        f"[SelfHealing] 群内求助 → {helper.get('name', helper_id[:8])} 接手"
                    )
                    result = await execute_with_agent(helper_id, agent_type, ctx.attempt)
                    await cb.record_success(helper_id, probe_token)
                    if on_attempt:
                        await on_attempt(ctx, None)
                    return result
                except Exception as e:
                    await cb.record_failure(helper_id, probe_token)
                    ctx.failed_agent_ids.append(helper_id)
                    last_error = e
                    logger.warning(f"[SelfHealing] 接手者 {helper_id[:8]} 也失败: {e}")
                    if on_attempt:
                        await on_attempt(ctx, e)

    # ─── 阶段 2: 故障转移 — 查找同类型备用 Agent ────────────────────────
    online_agents = await list_online_agents(db, owner_id=owner_id)
    candidates = []
    for a in online_agents:
        if a["type"] == agent_type and a["id"] not in ctx.failed_agent_ids:
            candidates.append(a)

    # 语义相似度排序：最匹配的备选排在最前
    if query_text and len(candidates) > 1:
        try:
            from app.core.agent_discovery import search_agents
            valid_ids = {c["id"] for c in candidates}
            scored = await asyncio.to_thread(
                search_agents, query_text, max(len(candidates), 5), valid_ids
            )
            scored_map = {agent_id: s for agent_id, s in scored}
            candidates.sort(
                key=lambda a: scored_map.get(a["id"], -1.0),
                reverse=True,
            )
            logger.info(
                f"[SelfHealing] 故障转移候选按语义排序: "
                f"{[(c['name'], round(scored_map.get(c['id'], -1), 2)) for c in candidates[:3]]}"
            )
        except Exception as exc:
            log_swallowed(__name__, "self_healing_execute", exc, level="warning")

    for idx, alt_agent in enumerate(candidates[:HEALING_CONFIG["failover_max_agents"]]):
        if await _check_task_cancelled(task_id):
            raise TaskCancelledError(f"任务 {task_id} 已被取消")
        alt_id = alt_agent["id"]
        allowed, probe_token = await cb.acquire_request(alt_id)
        if not allowed:
            continue
        ctx.agent_id = alt_id
        ctx.attempt = idx + 1

        try:
            logger.info(f"[SelfHealing] 故障转移 → 备用 Agent {alt_agent['name']}({alt_id[:8]})")
            result = await execute_with_agent(alt_id, agent_type, ctx.attempt)
            await cb.record_success(alt_id, probe_token)
            if on_attempt:
                await on_attempt(ctx, None)
            return result
        except Exception as e:
            await cb.record_failure(alt_id, probe_token)
            ctx.failed_agent_ids.append(alt_id)
            last_error = e
            logger.warning(f"[SelfHealing] 备用 Agent {alt_id[:8]} 也失败: {e}")
            if on_attempt:
                await on_attempt(ctx, e)

    # ─── 阶段 3: 降级策略 ───────────────────────────────────────────
    if HEALING_CONFIG["degradation_enabled"]:
        if await _check_task_cancelled(task_id):
            raise TaskCancelledError(f"任务 {task_id} 已被取消")
        degradation_chain = get_degradation_agent_types(agent_type)
        for level, degraded_type in enumerate(degradation_chain):
            if degraded_type == agent_type:
                continue  # 跳过原始类型（已在阶段 1-2 尝试）
            if degraded_type is None:
                # 最终兜底: LLM 纯文本
                logger.info(f"[SelfHealing] 降级至 LLM 纯文本兜底 (level={level})")
                ctx.is_degraded = True
                ctx.degradation_level = level
                try:
                    result = await execute_llm_fallback(agent_type, ctx.attempt)
                    if on_attempt:
                        await on_attempt(ctx, None)
                    return result
                except Exception as e:
                    logger.error(f"[SelfHealing] LLM 兜底失败: {type(e).__name__}: {e}")
                    last_error = e
                    if on_attempt:
                        await on_attempt(ctx, e)
                    break

            # 尝试降级到另一个 agent_type
            alt_agents = []
            for a in online_agents:
                if a["type"] == degraded_type and a["id"] not in ctx.failed_agent_ids:
                    alt_agents.append(a)

            for alt in alt_agents[:1]:
                alt_id = alt["id"]
                allowed, probe_token = await cb.acquire_request(alt_id)
                if not allowed:
                    continue
                ctx.agent_id = alt_id
                ctx.is_degraded = True
                ctx.degradation_level = level
                ctx.attempt += 1

                try:
                    logger.info(
                        f"[SelfHealing] 降级 {agent_type} → {degraded_type} "
                        f"(Agent: {alt['name']}({alt_id[:8]}))"
                    )
                    result = await execute_with_agent(alt_id, degraded_type, ctx.attempt)
                    await cb.record_success(alt_id, probe_token)
                    if on_attempt:
                        await on_attempt(ctx, None)
                    return result
                except Exception as e:
                    await cb.record_failure(alt_id, probe_token)
                    ctx.failed_agent_ids.append(alt_id)
                    last_error = e
                    logger.warning(f"[SelfHealing] 降级 Agent {alt_id[:8]} 失败: {e}")
                    if on_attempt:
                        await on_attempt(ctx, e)

            # 该层级无可用 Agent → 直接用 LLM 按降级类型生成
            try:
                logger.info(
                    f"[SelfHealing] 降级 {agent_type} → LLM({degraded_type})"
                )
                ctx.attempt += 1
                result = await execute_llm_fallback(degraded_type, ctx.attempt)
                if on_attempt:
                    await on_attempt(ctx, None)
                return result
            except Exception as e:
                last_error = e
                logger.warning(
                    f"[SelfHealing] 降级 LLM({degraded_type}) 失败: {type(e).__name__}: {e}"
                )
                if on_attempt:
                    await on_attempt(ctx, e)

    cause = (
        f"{type(last_error).__name__}: {last_error}"
        if last_error is not None
        else "无可用 Agent，且降级链路全部失败"
    )
    raise RuntimeError(
        f"自愈失败: agent_type={agent_type}, "
        f"failed_agents={[a[:8] for a in ctx.failed_agent_ids]}, 最后错误={cause}"
    ) from last_error
