"""自愈模块测试 — 断路器、降级策略、自适应参数。"""
import pytest
import pytest_asyncio

from app.core.self_healing import (
    HEALING_CONFIG,
    AdaptiveParams,
    CircuitBreaker,
    get_circuit_breaker,
    get_degradation_agent_types,
)


@pytest_asyncio.fixture
async def _clean_circuit_state():
    """清理 Redis 中的断路器状态，避免用例间互相污染。

    断路器状态只有 Redis 一个来源，因此 Redis 不可用时直接跳过状态机用例。
    每个用例先重建连接池，避免连接池绑定到上一个已关闭的事件循环。
    """
    from app.core import self_healing as sh
    from app.core.redis_client import close_redis

    await close_redis()
    try:
        r = await sh.get_circuit_breaker()._get_redis()
        await r.ping()
    except Exception as exc:
        pytest.fail(
            f"需要 Redis：断路器状态只存在于 Redis，静默跳过等于状态机从未被验证（{exc}）；"
            "请启动 Redis 或设置 TEST_REDIS_URL",
            pytrace=False,
        )

    keys = await r.keys("cb:*")
    if keys:
        await r.delete(*keys)
    yield
    keys = await r.keys("cb:*")
    if keys:
        await r.delete(*keys)
    await close_redis()


async def _force_open_timeout(cb, agent_key: str) -> None:
    """把 OPEN 的 opened_at 置为 0，模拟熔断超时。"""
    r = await cb._get_redis()
    await r.hset(cb._key(agent_key), "opened_at", 0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_clean_circuit_state")
class TestCircuitBreaker:
    """断路器状态机测试（基于 Redis 的异步实现）。"""

    async def test_initial_state(self):
        cb = CircuitBreaker()
        await cb.reset("agent-1")
        assert (await cb.get_state("agent-1")).value == "closed"

    async def test_closed_allows_request(self):
        cb = CircuitBreaker()
        await cb.reset("agent-1c")
        assert await cb.allow_request("agent-1c")

    async def test_open_after_threshold(self):
        cb = CircuitBreaker()
        await cb.reset("agent-1o")
        threshold = HEALING_CONFIG["circuit_failure_threshold"]
        for _ in range(threshold):
            await cb.record_failure("agent-1o")
        assert (await cb.get_state("agent-1o")).value == "open"
        assert not await cb.allow_request("agent-1o")

    async def test_half_open_after_timeout(self):
        cb = CircuitBreaker()
        await cb.reset("agent-2")
        for _ in range(HEALING_CONFIG["circuit_failure_threshold"]):
            await cb.record_failure("agent-2")
        assert (await cb.get_state("agent-2")).value == "open"
        # 模拟 OPEN 超时：将 opened_at 置为很久以前
        await _force_open_timeout(cb, "agent-2")
        assert await cb.allow_request("agent-2")
        assert (await cb.get_state("agent-2")).value == "half_open"

    async def test_half_open_probe_timeout_allows_new_probe(self):
        cb = CircuitBreaker()
        await cb.reset("agent-2-timeout")
        for _ in range(HEALING_CONFIG["circuit_failure_threshold"]):
            await cb.record_failure("agent-2-timeout")
        await _force_open_timeout(cb, "agent-2-timeout")
        allowed, first_token = await cb.acquire_request("agent-2-timeout")
        assert allowed
        assert not await cb.allow_request("agent-2-timeout")

        await _force_open_timeout(cb, "agent-2-timeout")
        allowed, second_token = await cb.acquire_request("agent-2-timeout")
        assert allowed
        assert second_token != first_token

    async def test_stale_probe_result_is_ignored(self):
        cb = CircuitBreaker()
        await cb.reset("agent-2-stale")
        for _ in range(HEALING_CONFIG["circuit_failure_threshold"]):
            await cb.record_failure("agent-2-stale")
        await _force_open_timeout(cb, "agent-2-stale")
        allowed, stale_token = await cb.acquire_request("agent-2-stale")
        assert allowed

        await _force_open_timeout(cb, "agent-2-stale")
        allowed, current_token = await cb.acquire_request("agent-2-stale")
        assert allowed
        assert current_token != stale_token

        await cb.record_failure("agent-2-stale", stale_token)
        assert (await cb.get_state("agent-2-stale")).value == "half_open"

        await cb.record_success("agent-2-stale", current_token)
        assert (await cb.get_state("agent-2-stale")).value == "half_open"

    async def test_half_open_success_to_closed(self):
        cb = CircuitBreaker()
        await cb.reset("agent-3")
        # 制造 HALF_OPEN：熔断 → 超时 → 探测放行
        for _ in range(HEALING_CONFIG["circuit_failure_threshold"]):
            await cb.record_failure("agent-3")
        await _force_open_timeout(cb, "agent-3")
        allowed, probe_token = await cb.acquire_request("agent-3")
        assert allowed
        assert (await cb.get_state("agent-3")).value == "half_open"
        # HALF_OPEN 下连续成功 success_to_close 次 → CLOSED
        for index in range(HEALING_CONFIG["circuit_success_to_close"]):
            if index > 0:
                allowed, probe_token = await cb.acquire_request("agent-3")
                assert allowed
            await cb.record_success("agent-3", probe_token)
        assert (await cb.get_state("agent-3")).value == "closed"

    async def test_half_open_failure_back_to_open(self):
        cb = CircuitBreaker()
        await cb.reset("agent-4")
        for _ in range(HEALING_CONFIG["circuit_failure_threshold"]):
            await cb.record_failure("agent-4")
        await _force_open_timeout(cb, "agent-4")
        allowed, probe_token = await cb.acquire_request("agent-4")
        assert allowed
        assert (await cb.get_state("agent-4")).value == "half_open"
        await cb.record_failure("agent-4", probe_token)
        assert (await cb.get_state("agent-4")).value == "open"

    async def test_success_resets_failures(self):
        cb = CircuitBreaker()
        await cb.reset("agent-5")
        await cb.record_failure("agent-5")
        await cb.record_failure("agent-5")
        await cb.record_success("agent-5")
        # 两次失败后成功 → 失败计数器归零
        data = await cb._read("agent-5")
        assert int(data.get("failures", "0")) == 0

    async def test_reset(self):
        cb = CircuitBreaker()
        for _ in range(5):
            await cb.record_failure("agent-6")
        await cb.reset("agent-6")
        assert (await cb.get_state("agent-6")).value == "closed"
        data = await cb._read("agent-6")
        assert int(data.get("failures", "0")) == 0

    async def test_singleton(self):
        cb1 = get_circuit_breaker()
        cb2 = get_circuit_breaker()
        assert cb1 is cb2


class TestFailOpen:
    """Redis 不可用时断路器统一 fail-open，不再回落到进程内状态。"""

    @pytest.mark.asyncio
    async def test_redis_down_allows_request(self, monkeypatch):
        from app.core import self_healing as sh

        async def _raise(self):
            raise RuntimeError("redis down in test")

        monkeypatch.setattr(sh.CircuitBreaker, "_get_redis", _raise)

        cb = sh.CircuitBreaker()
        assert await cb.allow_request("fail-open-1") is True
        assert (await cb.get_state("fail-open-1")).value == "closed"
        # 记录成功/失败不应抛异常，也不应产生本地状态
        await cb.record_success("fail-open-1")
        await cb.record_failure("fail-open-1")
        assert not hasattr(sh, "_local_circuit")


class TestDegradationChain:
    """降级策略测试。"""

    def test_full_cycle_degradation(self):
        chain = get_degradation_agent_types("full_cycle")
        assert chain == ["code_agent", None]

    def test_single_type_degradation(self):
        chain = get_degradation_agent_types("code_generation")
        assert chain == [None]

    def test_unknown_type(self):
        chain = get_degradation_agent_types("unknown_type")
        assert chain == [None]


class TestCircuitOpenContext:
    """断路器 OPEN 跳过主 Agent 时，仍要把原因传给群内求助与最终错误。"""

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("_clean_circuit_state")
    async def test_open_circuit_keeps_reason_for_group_help(self, monkeypatch):
        import app.services.agent_service as agent_service
        from app.core import self_healing as sh

        async def _not_cancelled(task_id):
            return False

        async def _no_agents(db, owner_id=""):
            return []

        async def _execute(agent_id, agent_type, attempt):
            raise AssertionError("断路器 OPEN 时不应执行主 Agent")

        async def _llm(agent_type, attempt):
            return {"ok": "llm"}

        seen = {}

        async def _backup(ctx, failed_ids):
            seen["error"] = ctx.last_error
            seen["failed_ids"] = list(failed_ids)
            return None

        monkeypatch.setattr(sh, "_check_task_cancelled", _not_cancelled)
        monkeypatch.setattr(agent_service, "list_online_agents", _no_agents)

        cb = sh.get_circuit_breaker()
        await cb.reset("primary-open")
        for _ in range(HEALING_CONFIG["circuit_failure_threshold"]):
            await cb.record_failure("primary-open")

        result = await sh.self_healing_execute(
            primary_agent_id="primary-open",
            agent_type="code_agent",
            db=None,
            execute_with_agent=_execute,
            execute_llm_fallback=_llm,
            find_backup=_backup,
        )

        assert result == {"ok": "llm"}
        assert seen["failed_ids"] == ["primary-open"]
        assert isinstance(seen["error"], sh.CircuitOpenError)


class TestAdaptiveParams:
    """自适应参数测试。"""

    def test_temperature_increases(self):
        p0 = AdaptiveParams.for_attempt(0)
        p1 = AdaptiveParams.for_attempt(1)
        p2 = AdaptiveParams.for_attempt(2)
        assert p0["temperature"] < p1["temperature"] < p2["temperature"]

    def test_temperature_capped(self):
        p = AdaptiveParams.for_attempt(10)
        assert p["temperature"] <= 0.9

    def test_simplify_prompt_attempt_0(self):
        original = "你需要生成完整的代码，包含导入、类定义、单元测试..."
        result = AdaptiveParams.simplify_prompt(original, 0)
        assert result == original

    def test_simplify_prompt_attempt_1(self):
        original = "A" * 600 + "\n任务描述：实现登录接口"
        result = AdaptiveParams.simplify_prompt(original, 1)
        # 不能截断：任务描述必须完整保留，只追加收敛指令
        assert original in result
        assert "实现登录接口" in result
        assert "核心" in result

    def test_simplify_prompt_attempt_2(self):
        original = "A" * 300 + "\n任务描述：实现登录接口"
        result = AdaptiveParams.simplify_prompt(original, 2)
        assert original in result
        assert "实现登录接口" in result
        assert "不要解释" in result or "省略解释" in result
