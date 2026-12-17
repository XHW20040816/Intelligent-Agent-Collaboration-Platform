"""运行期依赖契约：配置选中的后端，必须真的装得上。

历史行为是"装不上就换一个等价实现"——LangGraph 缺失走内置确定性循环、
aiokafka 缺失退回 Redis Streams、AutoGen/CrewAI 缺失走内置讨论。所谓"等价"
只是注释里的承诺：同一个任务在两台机器上跑的是两套代码，覆盖率再高也证明
不了两条路径语义一致。答辩现场最可能的组合恰恰是"只装了基础依赖"的机器，
于是演示走的那条分支，恰好是平时测试最少覆盖的那条。

现在只保留两条规则：

1. 配置选中了哪个后端（或地址给了、等于选了 Kafka），依赖缺失就是**启动期
   失败**——报错说清缺哪个包、哪个开关触发的、怎么改；
2. 不想装依赖，就显式关掉对应能力（``PRO_LANGGRAPH_ENABLED=false``、
   ``PRO_AUTOGEN_ENABLED=false``、``EVENT_BUS=redis``）。运行期不再有
   第二条"反正也能跑"的路。

为什么不干脆删掉内置实现：删掉之后本地无 Docker、无 Kafka、无 Pro 依赖的
最小镜像就完全起不来，而这套代码的价值之一是"任何机器上都能跑通主链路"。
显式开关保留了这条路，但把它从"默认兜底"降级成"你必须自己写下来"。
"""
from __future__ import annotations

from dataclasses import dataclass

from app.config import settings


@dataclass(frozen=True)
class Requirement:
    """一条"配置要求某依赖"的事实。"""

    module: str  # 需要 import 的模块名
    switch: str  # 触发它的配置项（报错里要出现）
    hint: str  # 修复建议


def _importable(module: str) -> bool:
    try:
        __import__(module)
    except Exception:  # noqa: BLE001 - 依赖不完整（缺二级依赖）同样算缺失
        return False
    return True


def _kafka_selected() -> bool:
    mode = (settings.event_bus or "auto").strip().lower()
    if mode == "kafka":
        return True
    # auto：给了地址就等于选了 Kafka；没给地址才是 Redis Streams
    return mode == "auto" and bool(settings.kafka_bootstrap_servers)


def active_requirements() -> list[Requirement]:
    """当前配置声明的全部依赖。顺序固定，报错稳定可断言。"""
    reqs: list[Requirement] = []
    if settings.pro_langgraph_enabled:
        reqs.append(
            Requirement(
                module="langgraph",
                switch="PRO_LANGGRAPH_ENABLED=true（默认）",
                hint="装 Pro 依赖（INSTALL_PRO_EXTRAS=1 / requirements-pro.lock），"
                "或显式设 PRO_LANGGRAPH_ENABLED=false 改用内置确定性循环",
            )
        )
    if settings.pro_langchain_enabled:
        reqs.append(
            Requirement(
                module="langchain_openai",
                switch="PRO_LANGCHAIN_ENABLED=true（默认）",
                hint="装 Pro 依赖（requirements-pro.lock 含 langchain-openai），"
                "或显式设 PRO_LANGCHAIN_ENABLED=false 走原版 OpenAI SDK 封装",
            )
        )
    if _kafka_selected():
        reqs.append(
            Requirement(
                module="aiokafka",
                switch="EVENT_BUS=kafka 或 已配置 KAFKA_BOOTSTRAP_SERVERS",
                hint="装 aiokafka，或显式设 EVENT_BUS=redis（Streams 总线）",
            )
        )
    if settings.pro_autogen_enabled:
        reqs.append(
            Requirement(
                module="autogen_agentchat",
                switch="PRO_AUTOGEN_ENABLED=true",
                hint="装 autogen-agentchat，或设 PRO_AUTOGEN_ENABLED=false 用内置讨论",
            )
        )
    if settings.pro_crewai_enabled:
        reqs.append(
            Requirement(
                module="crewai",
                switch="PRO_CREWAI_ENABLED=true",
                hint="装 crewai，或设 PRO_CREWAI_ENABLED=false 用内置文档流水线",
            )
        )
    if settings.neo4j_enabled:
        reqs.append(
            Requirement(
                module="neo4j",
                switch="NEO4J_ENABLED=true",
                hint="装 neo4j 驱动，或设 NEO4J_ENABLED=false（向量检索仍然可用）",
            )
        )
    return reqs


def missing_requirements() -> list[Requirement]:
    return [req for req in active_requirements() if not _importable(req.module)]


def assert_runtime_ready() -> None:
    """启动期契约校验。缺依赖直接拒绝启动，不允许"降级也能跑"。"""
    missing = missing_requirements()
    if not missing:
        return
    lines = [
        f"  - 缺少 {req.module}（由 {req.switch} 触发）：{req.hint}" for req in missing
    ]
    raise RuntimeError(
        "运行期依赖不满足，拒绝启动（不存在'缺依赖就用等价实现'的路径）：\n"
        + "\n".join(lines)
    )


def describe_backends() -> dict[str, str]:
    """当前实际生效的后端，用于启动日志与排查"到底跑的是哪条路"。"""
    from app.pro.bus import bus_mode

    return {
        "graph": "langgraph" if settings.pro_langgraph_enabled else "builtin-loop",
        "bus": bus_mode(),
        "autogen": "on" if settings.pro_autogen_enabled else "off",
        "crewai": "on" if settings.pro_crewai_enabled else "off",
        "neo4j": "on" if settings.neo4j_enabled else "off",
    }
