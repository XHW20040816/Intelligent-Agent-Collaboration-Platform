#!/usr/bin/env python3
"""六项组件「真实执行」探针 —— 在集群 Pod 内运行。

与 ``backend/tests`` 里的单测不同：这里不 mock 框架本身，让 LangChain /
AutoGen / CrewAI / LangGraph / Neo4j 各自真的跑一遍，模型端点指向集群内的
mock-llm（``deploy/k8s/test/mock-llm.yaml``）。

为什么需要它：依赖装进镜像、代码 import 得进来，都不等于跑过。此前的验证
只断言了「Pod 就绪 / 探针通过」，而这些框架全部躺在开关后面（本地 overlay
把 PRO_LANGGRAPH/PRO_LANGCHAIN/NEO4J 置成 false），每次执行实际走的都是
降级路径 —— 全绿但什么都没证明。本脚本的判据是**返回值里如实标注的后端**，
不是「包能不能 import」。

用法（在 api Pod 内）::

    kubectl exec -i -n iacp deploy/iacp-api -- python - < scripts/pro_engines_probe.py

输出：逐项 JSON（name / ok / detail），非 0 退出表示有断言失败。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid

PROBE_AGENT = "probe-mock-llm"
DEFAULT_BASE_URL = "http://mock-llm:8000/v1"
DEFAULT_MODEL = "mock-chat"


def check(name: str, ok: bool, detail: str = "") -> dict:
    return {"name": name, "ok": bool(ok), "detail": str(detail)[:400]}


async def ensure_probe_agent(base_url: str, model: str) -> str:
    """注册/更新探针用的模型配置（密钥加密入库，与前端注册同一条路径）。"""
    from sqlalchemy import select

    from app.db import async_session
    from app.models.agent import Agent
    from app.schemas.agent import encrypt_api_key

    encrypted, prefix = encrypt_api_key("mock-key")
    async with async_session() as db:
        row = (
            await db.execute(select(Agent).where(Agent.name == PROBE_AGENT))
        ).scalar_one_or_none()
        if row is None:
            row = Agent(
                name=PROBE_AGENT,
                type="custom",
                model=model,
                api_format="openai_chat",
                api_key_hash=encrypted,
                api_key_prefix=prefix,
                base_url=base_url,
                endpoint=base_url,
                status="online",
                capabilities=[],
                description="引擎真实执行验证用，可随时删除",
            )
            db.add(row)
        else:
            row.model = model
            row.base_url = base_url
            row.endpoint = base_url
            row.api_key_hash = encrypted
            row.status = "online"
            row.last_error = None
        await db.commit()
        return str(row.id)


async def resolve_config():
    from app.core.llm_client import resolve_registered_agent_config
    from app.db import async_session

    async with async_session() as db:
        return await resolve_registered_agent_config(db)


async def probe_langchain(config) -> dict:
    """LangChain：真实 ChatOpenAI.ainvoke，backend 必须是 langchain-chatopenai。"""
    from app.pro.llm_adapter import langchain_available, pro_chat_completion

    if not langchain_available():
        return check("langchain_chatopenai", False, "langchain_available() = False")
    result = await pro_chat_completion(
        config, [{"role": "user", "content": "请输出一句话确认链路可用。"}]
    )
    return check(
        "langchain_chatopenai",
        result.backend == "langchain-chatopenai" and bool(result.text),
        f"backend={result.backend} text={result.text[:60]!r}",
    )


async def probe_autogen(config) -> dict:
    """AutoGen：真实 RoundRobinGroupChat 双智能体讨论，backend 应为 autogen。"""
    from app.pro.extensions import autogen_available, plan_with_review
    from app.pro.llm_adapter import pro_chat_completion

    if not autogen_available():
        return check("autogen_groupchat", False, "autogen_available() = False")

    async def call_model(messages: list[dict]) -> str:
        out = await pro_chat_completion(config, messages)
        return out.text

    started = time.time()
    result = await plan_with_review(
        "验证 AutoGen 群聊链路",
        "背景：需要一个可执行的分阶段方案",
        call_model,
        max_rounds=2,
        model_config=config,
    )
    elapsed = round(time.time() - started, 1)
    ok = (
        result.get("backend") == "autogen-agentchat"
        and int(result.get("model_calls") or 0) >= 2
        and bool(result.get("transcript"))
    )
    return check(
        "autogen_groupchat",
        ok,
        f"backend={result.get('backend')} rounds={result.get('rounds')} "
        f"model_calls={result.get('model_calls')} "
        f"accepted={result.get('accepted')} transcript={len(result.get('transcript') or [])} "
        f"degraded={result.get('degraded') or '-'} 耗时={elapsed}s",
    )


async def probe_crewai(config) -> dict:
    """CrewAI：真实 Crew（架构师/作者/审查者）四阶段文档流水线。"""
    from app.pro.extensions import crewai_available, generate_document
    from app.pro.llm_adapter import pro_chat_completion

    if not crewai_available():
        return check("crewai_document", False, "crewai_available() = False")

    async def call_model(messages: list[dict]) -> str:
        out = await pro_chat_completion(config, messages)
        return out.text

    started = time.time()
    result = await generate_document(
        "验证 CrewAI 文档流水线",
        "背景：需要一个结构化文档产物",
        call_model,
        model_config=config,
    )
    elapsed = round(time.time() - started, 1)
    files = result.get("files") or {}
    text = "\n".join(str(v) for v in files.values())
    ok = result.get("pipeline") == "crewai" and bool(result.get("crewai_enabled")) and bool(text)
    return check(
        "crewai_document",
        ok,
        f"pipeline={result.get('pipeline')} crewai_enabled={result.get('crewai_enabled')} "
        f"stages={len(result.get('stage_outputs') or [])} chars={len(text)} "
        f"degraded={result.get('degraded') or '-'} 耗时={elapsed}s",
    )


async def probe_langgraph() -> dict:
    """LangGraph：编译图 + 真实 ainvoke 驱动状态机。

    这里刻意不假装"8 个阶段节点全部跑过"：没有子任务的任务在第一个调度
    节点就会收敛到终态（node_results 为空）。本项能证明的是图真的被
    ``ainvoke`` 执行了——``graph_backend`` 只在 LangGraph 分支里写入，
    且终态、``state_version`` 都是图节点写回 Checkpoint 的结果；
    节点级执行由 ``tests/test_dual_profile.py`` 的合成子任务用例覆盖。
    """
    from app.pro import checkpoint as checkpoint_store
    from app.db import async_session
    from app.models.task import Task as TaskModel
    from app.pro.graph import (
        PHASE_NODES,
        _build_langgraph,
        langgraph_available,
        run_pro_execution,
    )

    if not langgraph_available():
        return check("langgraph_execution", False, "langgraph_available() = False")

    try:
        compiled = _build_langgraph()
        graph_nodes = sorted(compiled.get_graph().nodes)
    except Exception as exc:  # noqa: BLE001
        return check("langgraph_execution", False, f"编译失败: {type(exc).__name__}: {exc}")

    async with async_session() as db:
        task = TaskModel(
            status="pending",
            runtime_profile="pro",
            engine_version="pro-langgraph-v1",
            dag_definition={"probe": "pro-engines", "trace": str(uuid.uuid4())},
            state_version=0,
        )
        db.add(task)
        await db.commit()
        task_id, execution_id = str(task.id), str(task.execution_id)

    result = await run_pro_execution(task_id, preclaimed=True)

    async with async_session() as db:
        state = await checkpoint_store.load(db, execution_id) or {}
    backend = state.get("graph_backend")
    expected = {name for name, _ in PHASE_NODES} | {"__start__", "__end__"}
    ok = (
        backend == "langgraph"
        and set(graph_nodes) == expected
        and state.get("done") is True
        and int(state.get("state_version") or 0) >= 1
    )
    return check(
        "langgraph_execution",
        ok,
        f"task={task_id[:8]} graph_backend={backend} "
        f"终态={state.get('current_node')} done={state.get('done')} "
        f"state_version={state.get('state_version')} "
        f"图节点数={len(graph_nodes)} 返回值={json.dumps(result, ensure_ascii=False)[:120]}",
    )


async def probe_neo4j() -> dict:
    """Neo4j：真实 MERGE 写入 + 回读，节点数必须增加。"""
    from app.pro.extensions import _get_driver, neo4j_available, sync_ontology_event

    if not neo4j_available():
        return check("neo4j_write", False, "neo4j_available() = False")

    concept = f"probe:engines:{uuid.uuid4().hex[:8]}"
    driver = _get_driver()

    async def count_nodes() -> int:
        async with driver.session() as session:
            record = await (await session.run("MATCH (n) RETURN count(n) AS c")).single()
        return int(record["c"])

    try:
        before = await count_nodes()
        written = await sync_ontology_event(
            {
                "concept_id": concept,
                "name": "引擎验证概念",
                "owner_id": "probe",
                "project_id": "probe-project",
                "occurred_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
        )
        after = await count_nodes()
        async with driver.session() as session:
            record = await (
                await session.run(
                    "MATCH (c:Concept {concept_id: $cid})-[r]->() RETURN count(r) AS c",
                    cid=concept,
                )
            ).single()
            rel = int(record["c"])
    finally:
        await driver.close()

    ok = written.get("status") == "ok" and after > before and rel >= 1
    return check(
        "neo4j_write",
        ok,
        f"status={written.get('status')} 节点 {before}→{after} 关系数={rel} "
        f"concept={concept}",
    )


async def probe_kafka() -> dict:
    """Kafka：确认总线后端是 kafka（消费链路另有 k8s_runtime_verify 覆盖）。"""
    from app.pro.bus import bus_mode

    mode = bus_mode()
    return check("kafka_bus_backend", mode == "kafka", f"bus_mode={mode}")


async def main() -> int:
    base_url = os.environ.get("MOCK_LLM_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    model = os.environ.get("MOCK_LLM_MODEL", DEFAULT_MODEL)

    from app.config import settings

    checks = [
        check("config_langgraph", settings.pro_langgraph_enabled,
              f"PRO_LANGGRAPH_ENABLED={settings.pro_langgraph_enabled}"),
        check("config_langchain", settings.pro_langchain_enabled,
              f"PRO_LANGCHAIN_ENABLED={settings.pro_langchain_enabled}"),
        check("config_autogen", settings.pro_autogen_enabled,
              f"PRO_AUTOGEN_ENABLED={settings.pro_autogen_enabled}"),
        check("config_crewai", settings.pro_crewai_enabled,
              f"PRO_CREWAI_ENABLED={settings.pro_crewai_enabled}"),
        check("config_plan_review", settings.pro_plan_review_enabled,
              f"PRO_PLAN_REVIEW_ENABLED={settings.pro_plan_review_enabled}"),
        check("config_neo4j", settings.neo4j_enabled,
              f"NEO4J_ENABLED={settings.neo4j_enabled} uri={settings.neo4j_uri}"),
    ]

    agent_id = await ensure_probe_agent(base_url, model)
    checks.append(check("probe_model_registered", True,
                        f"agent={agent_id[:8]} base_url={base_url} model={model}"))

    config = await resolve_config()
    checks.append(check("model_config_resolved", config is not None,
                        f"model={getattr(config, 'model', None)} "
                        f"base_url={getattr(config, 'base_url', None)} "
                        f"fmt={getattr(getattr(config, 'api_format', None), 'value', None)}"))

    for probe in (probe_langchain, probe_autogen, probe_crewai):
        if config is None:
            checks.append(check(probe.__name__, False, "无可用模型配置"))
            continue
        try:
            checks.append(await probe(config))
        except Exception as exc:  # noqa: BLE001 - 单点失败不掩盖其它断言
            checks.append(check(probe.__name__, False, f"{type(exc).__name__}: {exc}"))

    for probe in (probe_langgraph, probe_neo4j, probe_kafka):
        try:
            checks.append(await probe())
        except Exception as exc:  # noqa: BLE001
            checks.append(check(probe.__name__, False, f"{type(exc).__name__}: {exc}"))

    failed = [c for c in checks if not c["ok"]]
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "instance": os.environ.get("POD_NAME") or os.environ.get("HOSTNAME", ""),
        "total": len(checks),
        "passed": len(checks) - len(failed),
        "ok": not failed,
        "checks": checks,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(text)
    out = os.environ.get("PROBE_JSON_OUT", "")
    if out:
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(text)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
