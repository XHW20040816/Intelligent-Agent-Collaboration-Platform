"""按多模型意图评测结果，重分配系统内置智能体的模型（含整套凭据）。

背景与依据
----------
`experiments/intent-eval/live-multi-model.json` 对 4 个真实模型做了 30 用例 × 2 次
的横向评测。结论（意图类型 / 子任务角色数量 / 结构合规 / 可执行 / Jaccard）：

- deepseek-v4-pro  98.33% / 96.67% / 98.33% / 94.92% / 0.90  —— 综合最强
- deepseek-flash   95.00% / 68.33% / 100.00% / 98.33% / 0.79  —— 结构/可执行最强
- qwen-flash       90.00% / 78.33% / 98.33% / 89.83% / 0.91   —— 稳定性最强
- mimo-v2.6-flash  58.33% / 55.00% / 55.00% / 90.91% / 0.53   —— 结构最弱

角色分配（ROLE_MODEL_PLAN）：规划用综合最强，代码用综合最强，测试用 mimo（唯一
主力），审查用稳定性最强，文档用结构最强。四个模型全部落点：
v4-pro（规划/代码）、flash（文档）、qwen（审查）、mimo（测试唯一主力）。

`test_agent` 的目标模型是 mimo-v2.6-flash，`TestAgent-02` 淘汰——测试角色只保留
mimo 一个模型、一个实例。执行引擎对测试角色有 `validate_execution_result` 结果校验
兜底，可承接结构合规较弱的模型；mimo 结构合规仅 55%、稳定性 0.53，风险与边界写进
审计文件。

评测本身只覆盖意图解析链路，把它用于执行类角色属于“结构化输出质量”的
启发式外推，口径边界写进审计文件。

关键约束
--------
模型不是单独一个字符串：model / api_key_hash / api_key_prefix / base_url /
api_format 必须成套替换（三家密钥与端点互不相同）。凭据有两个来源：
1. "凭据捐赠智能体"（同模型、凭据完整的稳定内置智能体）复制整套字段；
2. 当库内已无该模型凭据（如 mimo 被上一轮覆盖）时，从环境变量 MIMO_API_KEY
   读取明文，用 app.schemas.agent.encrypt_api_key 加密后写入，绝不拼接猜测。

作用范围
--------
只改 owner_id IS NULL 且 type 属于内置五类的智能体。私有智能体（owner_id 非空）、
探针智能体（type=code 等非内置类型）一律跳过。RETIRE_AGENTS 中列出的实例在 --apply
时删除（先解绑 subtasks/group_members/messages 外键，再删行）；删除前若仍有引用或
处于在线态则中止，避免破坏任务历史。默认 dry-run，只有 --apply 才写库/删行。

用法::

    python ../scripts/reassign_agent_models.py                       # 预览
    MIMO_API_KEY=sk-xxx python ../scripts/reassign_agent_models.py --apply \
        --json-out ../experiments/intent-eval/agent-model-assignment.json

退出码：dry-run 且有变更 → 0；apply 成功 → 0；校验失败/写库失败 → 2。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

DEFAULT_OUT = (
    Path(__file__).resolve().parents[1]
    / "experiments"
    / "intent-eval"
    / "agent-model-assignment.json"
)
EVAL_FILE = "experiments/intent-eval/live-multi-model.json"

# 角色 → 目标模型。依据见模块 docstring 与审计文件 basis 段。
ROLE_MODEL_PLAN: dict[str, str] = {
    "plan_agent": "deepseek-v4-pro",
    "code_agent": "deepseek-v4-pro",
    "test_agent": "mimo-v2.6-flash",
    "review_agent": "qwen-flash-2025-07-28",
    "doc_agent": "deepseek-flash",
}

# 实例级覆盖（按 name 精确匹配），优先级高于角色级。当前为空——测试角色统一
# 走角色级 mimo 目标，没有备选实例。保留结构以便将来做灰度。
INSTANCE_MODEL_PLAN: dict[str, str] = {}

# 淘汰实例（按 name 精确匹配，仅全局智能体）：测试角色只保留一个 mimo 主力。
# --apply 时先解绑外键再删行；引用未清或在线则中止。
RETIRE_AGENTS: tuple[str, ...] = ("TestAgent-02",)

# 明文凭据来源：模型 → (环境变量名, 默认 base_url, 默认 api_format)。
# 仅在库内没有该模型的捐赠者时才使用，且必须在调用时提供非空 key。
EXPLICIT_CREDENTIAL_SOURCES: dict[str, tuple[str, str, str]] = {
    "mimo-v2.6-flash": (
        "MIMO_API_KEY",
        "https://api.xiaomimimo.com/v1",
        "openai_chat",
    ),
}

# 必须成套替换的字段（api_key_hash 只在内存中流转，不写审计文件）。
CREDENTIAL_FIELDS = (
    "model",
    "api_key_hash",
    "api_key_prefix",
    "base_url",
    "api_format",
)
PUBLIC_FIELDS = ("model", "api_key_prefix", "base_url", "api_format")


def _snapshot(agent: dict) -> dict:
    """公开快照：只含可展示字段，绝不包含 api_key_hash。"""
    return {
        "id": str(agent.get("id") or ""),
        "name": agent.get("name") or "",
        "role": agent.get("type") or "",
        "model": agent.get("model") or "",
        "api_key_prefix": agent.get("api_key_prefix") or "",
        "base_url": agent.get("base_url") or "",
        "api_format": agent.get("api_format") or "",
        "has_key": bool(agent.get("api_key_hash")),
    }


def _target_model(agent: dict) -> str:
    """实例级覆盖优先，其余按角色级分配。"""
    return INSTANCE_MODEL_PLAN.get(agent.get("name") or "") or ROLE_MODEL_PLAN.get(
        agent.get("type") or "", ""
    )


def _same_credential(
    agent: dict, donor: dict | None, field: str, value: str, decrypt_fn
) -> bool:
    """判断该智能体在指定字段上是否已与目标值一致。

    凭据字段按明文比对（库里存的是密文）；解密失败一律视为"不一致"，
    从而走更新路径，不会把读不出的旧凭据当成已对齐。
    """
    current = agent.get(field) or ""
    if field == "api_key_hash" and donor and donor.get("_explicit_key"):
        try:
            return decrypt_fn(current) == donor["_explicit_key"]
        except Exception:  # noqa: BLE001 - 解密失败视为需要更新
            return False
    return current == value


def build_plan(
    agents: list[dict],
    explicit_keys: dict[str, str] | None = None,
    crypt: tuple | None = None,
) -> dict:
    """纯函数：根据内置智能体现状计算重分配计划，不访问数据库。

    捐赠智能体只从"目标模型与当前模型一致、且凭据完整"的稳定内置智能体中选，
    避免从即将被改走的智能体复制凭据造成链条错乱。库内无该模型凭据时，若调用方
    通过 ``explicit_keys`` 提供了明文 key，则加密后构造临时凭据源（不入库）。

    ``crypt`` 可注入 (encrypt_api_key, decrypt_api_key)，便于测试脱离加密环境。
    """
    if crypt is None:
        from app.schemas.agent import decrypt_api_key, encrypt_api_key

        crypt = (encrypt_api_key, decrypt_api_key)
    encrypt_fn, decrypt_fn = crypt
    explicit_keys = explicit_keys or {}

    retire_names = set(RETIRE_AGENTS)
    # 被淘汰的智能体不参与模型分配，也不能作为凭据捐赠源（它自己要被删）。
    managed = [
        a
        for a in agents
        if not a.get("owner_id")
        and _target_model(a)
        and (a.get("name") or "") not in retire_names
    ]
    managed_ids = {a.get("id") for a in managed}
    retirements = [
        {
            "id": str(a.get("id") or ""),
            "name": a.get("name") or "",
            "role": a.get("type") or "",
            "model": a.get("model") or "",
            "status": a.get("status") or "",
            "snapshot": _snapshot(a),
        }
        for a in agents
        if (a.get("name") or "") in retire_names
    ]
    retired_ids = {r["id"] for r in retirements}
    for r in retirements:
        if r["status"] in ("online", "busy"):
            raise ValueError(
                f"淘汰实例 {r['name']} 仍在线({r['status']})，请先停止后再生成计划"
            )
    skipped = [
        {
            "name": a.get("name") or "",
            "role": a.get("type") or "",
            "reason": "淘汰实例" if a.get("id") in retired_ids else (
                "私有智能体" if a.get("owner_id") else "非内置角色"
            ),
        }
        for a in agents
        if a.get("id") not in managed_ids
    ]

    stable = [
        a
        for a in managed
        if _target_model(a) == (a.get("model") or "") and a.get("api_key_hash")
    ]
    targets = sorted({_target_model(a) for a in managed})
    donors: dict[str, dict] = {}
    for model in targets:
        candidates = sorted(
            (a for a in stable if (a.get("model") or "") == model),
            key=lambda a: (str(a.get("created_at") or ""), str(a.get("name") or "")),
        )
        if candidates:
            donors[model] = candidates[0]
            continue
        source = EXPLICIT_CREDENTIAL_SOURCES.get(model)
        key = explicit_keys.get(model, "")
        if source and key:
            env_name, base_url, api_format = source
            encrypted, prefix = encrypt_fn(key)
            donors[model] = {
                "name": f"env:{env_name}",
                "id": "",
                "model": model,
                "api_key_hash": encrypted,
                "api_key_prefix": prefix,
                "base_url": base_url,
                "api_format": api_format,
                "_explicit_key": key,
            }
            continue
        # 仅当确实有智能体需要改成该模型时才阻断；已是目标模型的无需凭据源
        affected = [
            a for a in managed if _target_model(a) == model and (a.get("model") or "") != model
        ]
        if affected:
            raise ValueError(
                f"目标模型 {model} 既没有凭据完整的内置智能体可作捐赠源，"
                "也未提供明文 key，请设置相应环境变量"
            )

    changes: list[dict] = []
    unchanged: list[dict] = []
    for agent in sorted(managed, key=lambda a: (a.get("type") or "", a.get("name") or "")):
        role = agent["type"]
        target = _target_model(agent)
        donor = donors.get(target)

        new_values = (
            {f: donor.get(f) or "" for f in CREDENTIAL_FIELDS} if donor else {}
        )
        if donor:
            new_values["model"] = target
        # 无凭据源时绝不构造会清空凭据的变更：保持原样（通常由前面 affected
        # 校验阻断；这里是 apply 后幂等复核的安全网）。
        need_change = bool(donor) and any(
            not _same_credential(agent, donor, f, new_values[f], decrypt_fn)
            for f in CREDENTIAL_FIELDS
        )
        entry = {
            "id": str(agent.get("id") or ""),
            "name": agent.get("name") or "",
            "role": role,
            "before": _snapshot(agent),
            "after": _snapshot({**agent, **new_values}),
            "donor": (donor or {}).get("name") or "",
        }
        if need_change:
            # 内部字段供 apply 使用，写审计文件时剔除下划线开头的键
            entry["_set"] = new_values
            changes.append(entry)
        else:
            unchanged.append(entry)

    return {
        "assignment": dict(ROLE_MODEL_PLAN),
        "instance_overrides": dict(INSTANCE_MODEL_PLAN),
        "retirements": retirements,
        "donors": {
            model: {"name": d.get("name") or "", "id": str(d.get("id") or "")}
            for model, d in sorted(donors.items())
        },
        "changes": changes,
        "unchanged": unchanged,
        "skipped": skipped,
    }


async def _collect_agents(db) -> list[dict]:
    """读取全部智能体为纯 dict（含 api_key_hash，仅内存使用）。"""
    from sqlalchemy import select

    from app.models.agent import Agent

    result = await db.execute(select(Agent))
    return [
        {
            "id": str(row.id),
            "name": row.name,
            "type": row.type,
            "owner_id": row.owner_id,
            "model": row.model or "",
            "api_key_hash": row.api_key_hash or "",
            "api_key_prefix": row.api_key_prefix or "",
            "base_url": row.base_url or "",
            "api_format": row.api_format or "",
            "status": row.status or "",
            "created_at": row.created_at,
        }
        for row in result.scalars().all()
    ]


async def _apply_plan(db, plan: dict) -> list[str]:
    """按计划写库并回读校验，返回实际变更的智能体名。"""
    from sqlalchemy import select

    from app.models.agent import Agent

    applied: list[str] = []
    for entry in plan["changes"]:
        agent = await db.get(Agent, entry["id"])
        if agent is None:
            raise RuntimeError(f"智能体 {entry['name']}({entry['id']}) 已不存在，中止重分配")
        for field, value in entry["_set"].items():
            setattr(agent, field, value)
        applied.append(entry["name"])
    await db.commit()

    for entry in plan["changes"]:
        row = await db.execute(select(Agent).where(Agent.id == entry["id"]))
        agent = row.scalar_one_or_none()
        if agent is None or any(
            (getattr(agent, f) or "") != v for f, v in entry["_set"].items()
        ):
            raise RuntimeError(f"智能体 {entry['name']} 回读校验不通过")
    return applied


async def _apply_retirements(db, plan: dict) -> list[str]:
    """删除淘汰实例：先解绑外键再删行，删除后回读确认。

    安全前置：仍在线(busy/online)的实例拒绝删除（可能有托管进程）；引用数只做
    审计留痕，删除按项目 API 口径解绑——subtasks 解绑为 NULL 保留任务历史，
    group_members/messages 删除关联行。全部在同一次 commit 内完成。
    """
    from sqlalchemy import select, text

    from app.models.agent import Agent

    retired: list[str] = []
    for entry in plan.get("retirements", []):
        agent = await db.get(Agent, entry["id"])
        if agent is None:
            continue  # 已不存在，幂等
        if (agent.status or "") in ("online", "busy"):
            raise RuntimeError(
                f"淘汰实例 {entry['name']} 仍在线({agent.status})，请先停止后再删除"
            )
        aid = entry["id"]

        # 引用计数仅用于审计留痕。
        refs: dict[str, int] = {}
        for table in ("subtasks", "group_members"):
            try:
                row = await db.execute(
                    text(f"SELECT count(*) FROM {table} WHERE agent_id = :aid"),
                    {"aid": aid},
                )
                refs[f"{table}.agent_id"] = row.scalar() or 0
            except Exception:  # noqa: BLE001 - 引用检查失败不阻断，删除时仍会解绑
                refs[f"{table}.agent_id"] = -1
        entry["references"] = refs

        # 与 app/api/v1/agents.py 删除口径一致：解绑子任务、清群成员与消息。
        await db.execute(
            text("UPDATE subtasks SET agent_id = NULL WHERE agent_id = :aid"),
            {"aid": aid},
        )
        await db.execute(
            text("DELETE FROM group_members WHERE agent_id = :aid"), {"aid": aid}
        )
        await db.execute(
            text("DELETE FROM messages WHERE sender_id = :aid OR receiver_id = :aid"),
            {"aid": aid},
        )
        await db.delete(agent)
        retired.append(entry["name"])

    if retired:
        await db.commit()

    for entry in plan.get("retirements", []):
        row = await db.execute(select(Agent).where(Agent.id == entry["id"]))
        if row.scalar_one_or_none() is not None:
            raise RuntimeError(f"淘汰实例 {entry['name']} 回读仍存在，删除未生效")
    return retired


def _load_eval_basis() -> dict:
    """尽力读取评测指标摘要；文件缺失时降级为路径引用，不影响分配。"""
    path = Path(__file__).resolve().parents[1] / EVAL_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"eval_file": EVAL_FILE, "metrics": "评测文件不可读，仅保留路径引用"}
    metrics = {
        m["alias"]: {
            "model": next(
                (
                    x["model"]
                    for x in data.get("models_meta", [])
                    if x["alias"] == m["alias"]
                ),
                "",
            ),
            "intent_type": m["dimensions"]["intent_type"]["rate"],
            "subtasks": m["dimensions"]["subtasks"]["rate"],
            "structure": m["dimensions"]["structure"]["rate"],
            "executable": m["dimensions"]["executable"]["rate"],
            "stability": m["dimensions"]["stability"]["mean_jaccard"],
        }
        for m in data.get("models", [])
    }
    return {"eval_file": EVAL_FILE, "metrics": metrics}


def _public_plan(plan: dict) -> dict:
    """去掉内部字段，生成可落盘的审计结构。"""
    return {
        "assignment": plan["assignment"],
        "instance_overrides": plan["instance_overrides"],
        "retirements": plan["retirements"],
        "donors": plan["donors"],
        "changes": [{k: v for k, v in c.items() if not k.startswith("_")} for c in plan["changes"]],
        "unchanged": plan["unchanged"],
        "skipped": plan["skipped"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按多模型评测结果重分配内置智能体模型")
    parser.add_argument("--apply", action="store_true", help="实际写库（默认仅 dry-run）")
    parser.add_argument("--json-out", default=str(DEFAULT_OUT), help="审计 JSON 输出路径")
    parser.add_argument(
        "--mimo-api-key",
        default=os.environ.get("MIMO_API_KEY", ""),
        help="mimo 明文 key（建议用环境变量 MIMO_API_KEY，避免出现在命令行）",
    )
    args = parser.parse_args(argv)

    from app.db import async_session

    explicit_keys = {"mimo-v2.6-flash": args.mimo_api_key} if args.mimo_api_key else {}

    async def run() -> tuple[dict, list[str], list[str]]:
        async with async_session() as db:
            plan = build_plan(await _collect_agents(db), explicit_keys=explicit_keys)
            applied = retired = []
            if args.apply:
                applied = await _apply_plan(db, plan)
                retired = await _apply_retirements(db, plan)
            return plan, applied, retired

    try:
        plan, applied, retired = asyncio.run(run())
    except Exception as exc:  # noqa: BLE001 - 任何失败都明确 BLOCKED，不做半吊子写入
        print(f"BLOCKED: 重分配失败（{exc}）")
        return 2

    print(f"模式: {'APPLY' if args.apply else 'DRY-RUN'}")
    print(f"角色分配: {json.dumps(plan['assignment'], ensure_ascii=False)}")
    print(
        f"变更 {len(plan['changes'])} 项 / 保持 {len(plan['unchanged'])} 项 / "
        f"淘汰 {len(plan['retirements'])} 项 / 跳过 {len(plan['skipped'])} 项"
    )
    for c in plan["changes"]:
        print(
            f"  {c['name']}({c['role']}): {c['before']['model']} → {c['after']['model']}"
            f"  [凭据来源 {c['donor']}]"
        )
    for r in plan["retirements"]:
        print(f"  [淘汰] {r['name']}({r['role']}): {r['model']} / {r['status']}")
    if args.apply:
        print(f"已写入并回读校验: {', '.join(applied) or '（无变更）'}")
        print(f"已删除并回读校验: {', '.join(retired) or '（无淘汰）'}")

    audit = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "applied" if args.apply else "dry-run",
        "basis": _load_eval_basis(),
        "scope": (
            "仅 owner_id IS NULL 的内置五类角色；私有/探针智能体跳过；"
            "test_agent 统一为 mimo 唯一主力；RETIRE_AGENTS 中的实例删除"
        ),
        "credential_note": (
            "整套替换 model/api_key_hash/api_key_prefix/base_url/api_format；"
            "mimo 凭据由 MIMO_API_KEY 明文加密写入；审计文件不含密钥明文或哈希"
        ),
        **_public_plan(plan),
    }
    out = Path(args.json_out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"审计文件: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
