"""编排器端到端派发探针（在 iacp-api Pod 内运行）。

补的缺口
--------
此前所有「真实执行」证据都停在 Agent 侧入口：直接调
``agents.shared.agent_server._maybe_crewai_document`` 或 ``/task``，证明的是
"给这个入口一份输入，它能产出文档"。但平台自己的主链路
「HTTP 鉴权 → 建意图（parse_intent 调模型）→ 建 pro 任务（DAG + 子任务）
→ start → 派单到 Agent → 回写 messages」从未在集群里发生过一次：
数据库里 ``messages`` 为 0 行、``intents`` 为 0 行，任务行是脚本直插的。

根因不是"没写业务代码"，而是两道真实的闸门从未被打开：

1. Agent 自注册后状态是 ``pending``，必须管理员 ``POST /agents/{id}/approve``
   才会变成 ``online``；``create_task_from_intent`` 只匹配 online/busy，
   而集群里 ``users`` 为 0，连一个能审批的管理员都不存在。
2. 意图解析要求模型输出**可 json.loads 的规划**，测试夹具 mock-llm 原本只回
   散文，意图会稳定落到 ``failed``。

本脚本按真实用户路径把这两道闸门走一遍，判据全部来自接口响应与数据库，
不看日志文案。用法（在 API Pod 内）::

    kubectl exec -i <api-pod> -n iacp -- python - < scripts/orchestrator_e2e_probe.py

输出 JSON 到 stdout，可直接落成 ``k8s-evidence/orchestrator-scenario.json``。
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timezone

import httpx

PLATFORM = os.environ.get("PLATFORM_URL", "http://127.0.0.1:8000/api/v1")
WAIT_SECONDS = int(os.environ.get("PROBE_WAIT_SECONDS", "360"))
POLL_SECONDS = float(os.environ.get("PROBE_POLL_SECONDS", "5"))
# 全新集群里 Agent 靠 30s 心跳自注册，等待窗口要覆盖多个心跳周期
AGENT_REGISTER_WAIT_SECONDS = int(os.environ.get("PROBE_AGENT_WAIT_SECONDS", "180"))
AGENT_REGISTER_POLL_SECONDS = float(os.environ.get("PROBE_AGENT_POLL_SECONDS", "5"))

USERNAME = os.environ.get("PROBE_ADMIN_USERNAME", "e2e_orchestrator_admin")
PASSWORD = os.environ.get("PROBE_ADMIN_PASSWORD", "E2eProbe2026x")

DOC_REQUEST = (
    "为平台的文档生成接口 /api/v1/pro/documents/generate 写一份接口说明文档，"
    "需要说明输入输出、调用方式和失败时的返回。"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Probe:
    def __init__(self) -> None:
        self.checks: list[dict] = []
        self.state: dict = {}

    def check(self, name: str, ok: bool, detail: str) -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    def report(self) -> dict:
        ok = all(c["ok"] for c in self.checks)
        return {
            "generated_at": _now(),
            "component": "编排器端到端：HTTP 鉴权 → 建意图 → 建 pro 任务 → 派单 → 子任务完成 → messages",
            "platform": PLATFORM,
            "ok": ok,
            "passed": sum(1 for c in self.checks if c["ok"]),
            "total": len(self.checks),
            "checks": self.checks,
            "state": self.state,
        }

    # ---------- 用户与令牌 ----------

    async def ensure_admin(self, client: httpx.AsyncClient) -> dict:
        """保证存在一个管理员账号，并按平台自己的 JWT 规则签发 access token。

        首个注册用户即管理员：集群 users 为空时走注册接口创建（真实密码哈希
        与角色判定都在 auth_service 里）；已存在则直接复用。
        """
        from sqlalchemy import select

        from app.config import settings
        from app.core.jwt_utils import create_access_token
        from app.db import async_session
        from app.models.user import User

        async with async_session() as db:
            row = await db.execute(select(User).where(User.role == "admin").limit(1))
            admin = row.scalar_one_or_none()
            created = False
            if admin is None:
                # 配了 BOOTSTRAP_ADMIN_TOKEN 时首次注册必须带引导令牌。
                # 探针在 Pod 内跑，直接读平台自己的 settings（运维视角），
                # 不把令牌硬编码进仓库。
                bootstrap = (settings.bootstrap_admin_token or "").strip()
                resp = await client.post(
                    "/auth/register",
                    headers={"X-Bootstrap-Token": bootstrap} if bootstrap else None,
                    json={
                        "username": USERNAME,
                        "password": PASSWORD,
                        "nickname": "端到端探针管理员",
                    },
                )
                ok = resp.status_code in (200, 201)
                self.check(
                    "register_first_admin",
                    ok,
                    f"HTTP {resp.status_code} {resp.text[:120]}",
                )
                if not ok:
                    return {}
                created = True
                row = await db.execute(select(User).where(User.username == USERNAME))
                admin = row.scalar_one_or_none()
            if admin is None:
                self.check("admin_exists", False, "注册后仍查不到管理员账号")
                return {}
            token = create_access_token(str(admin.id), admin.role, admin.username)
            self.state["user"] = {
                "id": str(admin.id),
                "username": admin.username,
                "role": admin.role,
                "created": created,
            }
            self.check(
                "admin_ready",
                admin.role == "admin",
                f"{admin.username} role={admin.role} (created={created})",
            )
            return {"Authorization": f"Bearer {token}"}

    # ---------- Agent 审批闸门 ----------

    async def approve_agents(
        self, client: httpx.AsyncClient, headers: dict, agent_type: str
    ) -> dict:
        """审批目标 Agent：pending → online。

        这是此前链表都没起来的真正闸门：未经审批的 Agent 不会被任何任务匹配到，
        即使 endpoint 已经注册好。
        """
        # Agent 自注册靠 30s 心跳，全新集群里 Pod 刚起时 /agents 还是空的。
        # 本地集群早就注册好，所以这个竞态只在 CI 全新集群暴露过一次。
        wait_deadline = time.monotonic() + AGENT_REGISTER_WAIT_SECONDS
        target = None
        items: list = []
        while True:
            resp = await client.get("/agents", headers=headers, params={"page_size": 100})
            body = resp.json() if resp.status_code == 200 else {}
            items = body.get("items") if isinstance(body, dict) else body
            if not isinstance(items, list):
                items = []
            target = next(
                (a for a in items if a.get("type") == agent_type and a.get("endpoint")),
                None,
            )
            if target is not None or time.monotonic() >= wait_deadline:
                break
            await asyncio.sleep(AGENT_REGISTER_POLL_SECONDS)
        if target is None:
            self.check(
                f"{agent_type}_registered",
                False,
                f"等待 {AGENT_REGISTER_WAIT_SECONDS}s 后仍未找到带 endpoint 的 "
                f"{agent_type}；agents={[a.get('name') for a in items][:6]}",
            )
            return {}
        before = target.get("status")
        if before != "online":
            resp = await client.post(f"/agents/{target['id']}/approve", headers=headers)
            self.check(
                f"{agent_type}_approved",
                resp.status_code == 200,
                f"HTTP {resp.status_code} {before} → {resp.json().get('status') if resp.status_code == 200 else resp.text[:100]}",
            )
            target = resp.json() if resp.status_code == 200 else target
        else:
            self.check(f"{agent_type}_approved", True, f"已是 online（无需审批）")

        # 审批只改数据库；真正会派单的是这个 endpoint，先确认它活着
        health = await client.get(target["endpoint"].rstrip("/") + "/health")
        self.check(
            f"{agent_type}_endpoint_alive",
            health.status_code == 200,
            f"GET {target['endpoint']}/health → HTTP {health.status_code}",
        )
        self.state[agent_type] = {
            "id": target.get("id"),
            "name": target.get("name"),
            "status": target.get("status"),
            "endpoint": target.get("endpoint"),
        }
        return target

    # ---------- 意图 → 任务 → 派发 ----------

    async def create_intent(self, client: httpx.AsyncClient, headers: dict) -> dict:
        resp = await client.post(
            "/intents",
            headers={**headers, "Idempotency-Key": f"e2e-{uuid.uuid4().hex}"},
            json={"user_input": DOC_REQUEST, "new_project_name": "端到端验证项目"},
        )
        body = resp.json() if resp.status_code < 300 else {"error": resp.text[:200]}
        parsed = body.get("parsed") or {}
        subtasks = parsed.get("subtasks") or []
        self.check(
            "intent_created",
            resp.status_code == 201 and body.get("status") == "parsed",
            f"HTTP {resp.status_code} status={body.get('status')} err={(parsed.get('error') or '')[:120]}",
        )
        self.check(
            "intent_has_doc_subtask",
            any(s.get("agent_type") == "doc_agent" for s in subtasks),
            f"intent_type={parsed.get('intent_type')} subtasks={[s.get('agent_type') for s in subtasks]}",
        )
        self.state["intent"] = {
            "id": body.get("id"),
            "status": body.get("status"),
            "intent_type": parsed.get("intent_type"),
            "subtasks": [
                {
                    "node_id": s.get("node_id"),
                    "agent_type": s.get("agent_type"),
                    "files": s.get("files") or [],
                }
                for s in subtasks
            ],
        }
        return body

    async def create_task(
        self, client: httpx.AsyncClient, headers: dict, intent_id: str
    ) -> dict:
        resp = await client.post(
            "/tasks",
            headers={**headers, "Idempotency-Key": f"e2e-{uuid.uuid4().hex}"},
            json={"intent_id": intent_id, "runtime_profile": "pro"},
        )
        body = resp.json() if resp.status_code < 300 else {"error": resp.text[:200]}
        self.check(
            "task_created_pro",
            resp.status_code == 201 and body.get("runtime_profile") == "pro",
            f"HTTP {resp.status_code} profile={body.get('runtime_profile')} err={body.get('error', '')[:120]}",
        )
        self.state["task"] = {
            "id": body.get("id"),
            "status": body.get("status"),
            "runtime_profile": body.get("runtime_profile"),
        }
        return body

    async def start_and_wait(
        self, client: httpx.AsyncClient, headers: dict, task_id: str
    ) -> dict:
        resp = await client.post(f"/executions/{task_id}/start", headers=headers)
        self.check(
            "execution_started",
            resp.status_code == 200,
            f"HTTP {resp.status_code} {resp.text[:120]}",
        )

        deadline = time.time() + WAIT_SECONDS
        started = time.time()
        last = {}
        while time.time() < deadline:
            detail = await client.get(f"/tasks/{task_id}", headers=headers)
            if detail.status_code == 200:
                last = detail.json()
                if last.get("status") in ("completed", "failed", "cancelled"):
                    break
            await asyncio.sleep(POLL_SECONDS)

        subs = last.get("subtasks") or []
        done = [s for s in subs if s.get("status") == "completed"]

        def _text_of(output: dict | None) -> str:
            """产出结构随 Agent 类型不同（doc 是 documentation，code 是 code/result）。

            取"最长的字符串字段"比硬编码键名稳：换了 Agent 类型也不会静默判失败。
            """
            if not isinstance(output, dict):
                return ""
            candidates = [
                v for v in output.values() if isinstance(v, str) and not v.startswith("<")
            ]
            return max(candidates, key=len) if candidates else ""

        outputs = [_text_of(s.get("output")) for s in done]
        text = max(outputs, key=len) if outputs else ""
        self.check(
            "task_terminal_completed",
            last.get("status") == "completed",
            f"status={last.get('status')} 等待 {time.time() - started:.0f}s",
        )
        self.check(
            "subtask_completed",
            bool(done) and len(done) == len(subs),
            f"completed={len(done)}/{len(subs)} "
            f"errors={[ (s.get('error_message') or '')[:80] for s in subs if s.get('error_message') ]}",
        )
        self.check(
            "doc_output_non_empty",
            len(text) >= 100,
            f"产出 {len(text)} 字符（平台自身质量阈值 100）：{text[:60]!r}",
        )
        warnings = [
            w
            for s in done
            for w in ((s.get("output") or {}).get("_validation_warnings") or [])
        ]
        self.check(
            "no_validation_warnings",
            not warnings,
            f"{warnings[:2]}" if warnings else "无质量告警",
        )
        self.state["task"].update(
            {
                "status": last.get("status"),
                "execution_id": last.get("execution_id"),
                "engine_version": last.get("engine_version"),
                "subtasks": [
                    {
                        "node_id": s.get("node_id"),
                        "status": s.get("status"),
                        "output_keys": list((s.get("output") or {})),
                        "output_chars": len(_text_of(s.get("output"))),
                        "error": (s.get("error_message") or "")[:160],
                    }
                    for s in subs
                ],
            }
        )
        self.state["document_chars"] = len(text)
        self.state["document_head"] = text[:160]
        return last

    # ---------- 协议日志回查 ----------

    # ---------- 模型调用计数夹具 ----------

    async def model_call_count(self) -> int:
        """mock-llm 的 /stats：返回它累计收到的 chat/completions 次数。"""
        try:
            async with httpx.AsyncClient(timeout=10.0) as mc:
                resp = await mc.get("http://mock-llm:8000/stats")
                if resp.status_code == 200:
                    return int(resp.json().get("chat_completions", -1))
        except Exception as exc:  # noqa: BLE001 - 夹具可观测性失败不能盖过主链路判据
            self.check("mock_stats_reachable", False, f"{type(exc).__name__}: {exc}")
            return -1
        return -1

    async def inspect_messages(self, task_id: str) -> None:
        """messages 是派单的审计日志：REQUEST 由编排器写，回复由 Agent 写。

        只看"有没有行"不够 —— 必须看到双向，否则可能只是建单时插了一条。
        """
        from sqlalchemy import select, func

        from app.db import async_session
        from app.models.message import Message

        async with async_session() as db:
            rows = await db.execute(
                select(Message.performative, func.count())
                .where(Message.session_id == task_id)
                .group_by(Message.performative)
            )
            by_perf = {str(k): int(v) for k, v in rows.all()}
            senders = await db.execute(
                select(Message.sender_id, func.count())
                .where(Message.session_id == task_id)
                .group_by(Message.sender_id)
            )
            by_sender = {str(k): int(v) for k, v in senders.all()}
        total = sum(by_perf.values())
        self.state["messages"] = {
            "total": total,
            "by_performative": by_perf,
            "by_sender": by_sender,
        }
        self.check("messages_written", total >= 2, f"共 {total} 行，performative={by_perf}")
        self.check(
            "messages_bidirectional",
            "REQUEST" in by_perf and len(by_sender) >= 2,
            f"发送方 {len(by_sender)} 个：{list(by_sender)[:4]}",
        )

    async def inspect_message_envelope(self, task_id: str) -> None:
        from sqlalchemy import select

        from app.db import async_session
        from app.models.message import Message

        async with async_session() as db:
            row = await db.execute(
                select(Message.content)
                .where(Message.session_id == task_id, Message.performative == "REQUEST")
                .limit(1)
            )
            content = row.scalar_one_or_none() or {}
        profile = content.get("runtime_profile")
        crewai = content.get("pro_crewai_enabled")
        proxy = content.get("model_proxy")
        self.check(
            "envelope_carries_pro_profile",
            profile == "pro" and crewai is True and bool(proxy),
            f"runtime_profile={profile} pro_crewai_enabled={crewai} model_proxy={'已省略' if proxy else None}",
        )


async def main() -> int:
    p = Probe()
    async with httpx.AsyncClient(base_url=PLATFORM, timeout=180.0) as client:
        headers = await p.ensure_admin(client)
        if not headers:
            print(json.dumps(p.report(), ensure_ascii=False, indent=2))
            return 1

        agent = await p.approve_agents(client, headers, "doc_agent")
        if not agent:
            # 没 Agent 就别再建意图/任务了，否则级联一堆无意义失败
            print(json.dumps(p.report(), ensure_ascii=False, indent=2))
            return 1

        intent = await p.create_intent(client, headers)
        if not intent.get("id"):
            print(json.dumps(p.report(), ensure_ascii=False, indent=2))
            return 1

        task = await p.create_task(client, headers, intent["id"])
        if not task.get("id"):
            print(json.dumps(p.report(), ensure_ascii=False, indent=2))
            return 1

        calls_before = await p.model_call_count()
        await p.start_and_wait(client, headers, task["id"])
        calls_after = await p.model_call_count()
        delta = calls_after - calls_before if calls_before >= 0 and calls_after >= 0 else -1
        # 四阶段各一轮：提纲 / 正文 / 审查 / 修订。规划审查若也调模型只会更多。
        p.check(
            "crewai_four_stage_calls",
            delta >= 4,
            f"start 前后 chat/completions 差值 {delta}（{calls_before} → {calls_after}），四阶段至少 4 次",
        )
        p.state["model_calls"] = {
            "before": calls_before,
            "after": calls_after,
            "delta": delta,
        }
        await p.inspect_messages(task["id"])
        await p.inspect_message_envelope(task["id"])

    print(json.dumps(p.report(), ensure_ascii=False, indent=2))
    return 0 if all(c["ok"] for c in p.checks) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
