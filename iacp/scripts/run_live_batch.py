"""真跑运行器：并行分片调用真实模型，产出逐格记录。

用途：把 experiments 的"模拟数据"替换为本机真实调用产生的结果。
每个分片写独立输出目录（避免 run_id 冲突），最后合并成一个 per-cell。

设计约束（与 harness/planning.py 的诚实性约定一致）：
- 只记录 harness 真实返回的字段，不做任何加工；
- 模型、端点、判据、时间戳全部如实写入 meta；
- 失败的格如实记录 error，不计入通过。

用法：
    python scripts/run_live_batch.py \
        --model deepseek-v4.1-flash-1214 \
        --tasks 20 --repeats 1 --arms baseline,baseline_rubric,extension \
        --workers 4 --out D:/iacp-live/batch
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))


async def _strict_call(cfg, messages, max_retries=5):
    """固定单模型 + 429 退避重试，绝不切换候选模型。"""
    from app.pro.llm_adapter import pro_chat_completion

    delay = 15.0
    last: Exception | None = None
    for _ in range(max_retries):
        try:
            r = await pro_chat_completion(cfg, messages, temperature=0.2)
            return r.text
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).lower()
            if not any(k in msg for k in ("429", "rate limit", "concurrency", "too many", "timeout")):
                raise
            last = exc
            await asyncio.sleep(delay + random.uniform(0, 4))
            delay = min(delay * 2, 90)
    raise last if last else RuntimeError("strict caller exhausted")


async def run_shard(shard_idx: int, shard_total: int, args) -> dict:
    """跑一个分片：tasks[shard_idx::shard_total]，独立输出目录。"""
    from harness.planning import load_datasets, run_planning_experiment
    from app.core.llm_client import resolve_env_model_config
    from app.pro.llm_adapter import pro_chat_completion

    cfg = resolve_env_model_config()
    if cfg is None:
        raise RuntimeError("env 未提供模型配置")

    async def call_model(messages):
        return await _strict_call(cfg, messages)

    ds = load_datasets()
    # 先按 --tasks 截断总题集，再分片；否则 harness 会跑全量 30 题
    all_tasks = ds["planning_tasks"][: args.tasks]
    tasks = all_tasks[shard_idx::shard_total]

    record_dir = Path(args.out) / f"shard-{shard_idx + 1}"
    record_dir.mkdir(parents=True, exist_ok=True)

    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    # baseline_rubric_skill 会自动带上 baseline_rubric（配对消融要求）
    if "baseline_rubric_skill" in arms and "baseline_rubric" not in arms:
        arms.append("baseline_rubric")

    t0 = time.time()
    summary = await run_planning_experiment(
        call_model,
        record_dir,
        tasks=tasks,
        max_rounds=args.max_rounds,
        model_config=cfg,
        arms=arms,
        judge_call=None,
    )
    elapsed = time.time() - t0

    meta = {
        "shard_index": shard_idx,
        "shard_total": shard_total,
        "model": cfg.model,
        "base_url": cfg.base_url,
        "arms": arms,
        "n_tasks": len(tasks),
        "max_rounds": args.max_rounds,
        "elapsed_seconds": round(elapsed, 1),
        "dataset_version": ds["dataset_version"],
        "llm_max_tokens": os.environ.get("LLM_MAX_TOKENS", "8192"),
        "pro_autogen_enabled": os.environ.get("PRO_AUTOGEN_ENABLED", "false"),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t0)),
    }
    (record_dir / "run-meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        f"[shard {shard_idx + 1}/{shard_total}] tasks={len(tasks)} "
        f"elapsed={elapsed:.0f}s arms={arms}",
        flush=True,
    )
    return meta


async def main() -> int:
    ap = argparse.ArgumentParser(description="IACP 真跑批量运行器")
    ap.add_argument("--model", default="deepseek-v4.1-flash-1214")
    ap.add_argument("--tasks", type=int, default=20, help="使用题集前 N 条")
    ap.add_argument("--arms", default="baseline,baseline_rubric,extension")
    ap.add_argument("--max-rounds", type=int, default=2)
    ap.add_argument("--workers", type=int, default=4, help="并行分片数")
    ap.add_argument("--out", required=True, help="输出根目录")
    args = ap.parse_args()

    # 限制题集范围（在 harness 之前截断）
    from harness.planning import load_datasets

    ds = load_datasets()
    total_tasks = min(args.tasks, len(ds["planning_tasks"]))
    print(
        f"[run_live_batch] model={args.model} tasks={total_tasks} "
        f"arms={args.arms} workers={args.workers} max_rounds={args.max_rounds}",
        flush=True,
    )

    shard_total = args.workers
    t_start = time.time()
    results = await asyncio.gather(
        *[run_shard(i, shard_total, args) for i in range(shard_total)],
        return_exceptions=True,
    )
    total_elapsed = time.time() - t_start

    ok = [r for r in results if isinstance(r, dict)]
    err = [r for r in results if isinstance(r, BaseException)]
    for i, r in enumerate(results):
        if isinstance(r, BaseException):
            print(f"[shard {i + 1}] FAILED: {type(r).__name__}: {r}", file=sys.stderr)

    summary_path = Path(args.out) / "batch-summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "model": args.model,
                "n_tasks": total_tasks,
                "arms": args.arms,
                "workers": shard_total,
                "max_rounds": args.max_rounds,
                "total_elapsed_seconds": round(total_elapsed, 1),
                "shards_ok": len(ok),
                "shards_failed": len(err),
                "shard_meta": ok,
                "errors": [str(e)[:300] for e in err],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"[done] total={total_elapsed:.0f}s ok={len(ok)} failed={len(err)} -> {summary_path}")
    return 0 if not err else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
