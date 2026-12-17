"""只补"缺格"，不动已有效格。

为什么单独写：`run_experiments.py` 每个分片进程各自生成一个 `run_id`，同一题的各臂
共享所在分片的 `run_id`，配对是按 (run_id, task_id) 做的。所以补跑一个格时，
必须把它写回**该题所在分片的 run_id 与目录**，否则它会自成一个 run_id、与其它臂
配不上对，等于白跑。这个脚本只做三件事：

1. 扫已有记录，找出某臂里"没有有效记录"的题（error 视同缺）；
2. 用**完全相同的臂实现**（直接调用 run_planning_experiment，不复制逻辑）在临时
   目录补跑这些题；
3. 按该题兄弟记录所在的 run_id / 目录 / 命名规则落回原位。

基础设施失败（402/429/5xx）会重新尝试；质量性拒稿（accepted=false 但无 error）
不会被当作缺格——那是真实结果，不能重抽。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
BACKEND = SCRIPTS.parent / "backend"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(BACKEND))

from run_experiments import _build_role_models, _make_strict, _resolve_model_cfg  # noqa: E402


def scan(root: Path) -> tuple[dict[str, set[str]], dict[str, tuple[str, Path]]]:
    """返回 (每臂已有效题集合, 每题 → (run_id, 所在目录))。"""
    valid: dict[str, set[str]] = {}
    home: dict[str, tuple[str, Path]] = {}
    for path in sorted(root.rglob("planning-*.json")):
        if "_retry" in path.parts:
            continue
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        arm, task_id = rec.get("arm"), rec.get("task_id")
        if not arm or not task_id:
            continue
        if rec.get("error"):
            continue
        valid.setdefault(arm, set()).add(task_id)
        home.setdefault(task_id, (str(rec.get("run_id")), path.parent))
    return valid, home


async def retry_arm(
    root: Path,
    arm: str,
    missing: list[dict],
    home: dict[str, tuple[str, Path]],
    max_rounds: int,
    strict_model: str,
    clone_from: str,
    model_mix: bool,
    judge_model: str = "",
) -> int:
    from harness.planning import run_planning_experiment

    cfg = await _resolve_model_cfg(strict_model, "db", clone_from)
    if cfg is None:
        print(f"[{arm}] 找不到模型配置 {strict_model}", file=sys.stderr)
        return 2
    call_model = _make_strict(cfg)
    role_models = await _build_role_models("db", clone_from) if model_mix else None
    if model_mix and not role_models:
        print(f"[{arm}] 混合臂需要 role_models，但组装失败", file=sys.stderr)
        return 2
    # 判定器与主轮保持一致：换基座时不换裁判，补格才不会把两个口径混进同一个均值
    judge_call = None
    if judge_model:
        judge_cfg = await _resolve_model_cfg(judge_model, "db", clone_from)
        if judge_cfg is None:
            print(f"[{arm}] 找不到判定模型 {judge_model}", file=sys.stderr)
            return 2
        judge_call = _make_strict(judge_cfg)
        print(f"[{arm}] 判定器 = {judge_cfg.model}（与主轮一致）")

    tmp = root / "_retry" / arm
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True, exist_ok=True)

    summary = await run_planning_experiment(
        call_model,
        tmp,
        tasks=missing,
        max_rounds=max_rounds,
        arms=[arm],
        role_models=role_models,
        judge_call=judge_call,
    )
    print(f"[{arm}] 补跑完成: passed={summary['arms'][arm]['passed']}/{len(missing)} "
          f"failed={summary['arms'][arm]['failed']}")

    moved = 0
    for path in sorted(tmp.glob("planning-*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        task_id = rec.get("task_id")
        if rec.get("arm") != arm or not task_id:
            continue
        if rec.get("error"):
            # 仍然失败：照实落盘（error 会被聚合排除），不覆盖任何已有有效格
            print(f"[{arm}] {task_id} 仍失败: {str(rec.get('error'))[:120]}", file=sys.stderr)
        run_id, home_dir = home.get(task_id, (rec["run_id"], root))
        rec["run_id"] = run_id
        rec["retried"] = True
        out = home_dir / f"{run_id}-{task_id}-{arm}.json"
        if out.exists():
            old = json.loads(out.read_text(encoding="utf-8"))
            if not old.get("error"):
                print(f"[{arm}] {task_id} 已有有效记录，跳过覆盖", file=sys.stderr)
                continue
        out.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        moved += 1
    for junk in tmp.glob("planning-*-summary.json"):
        junk.unlink()
    print(f"[{arm}] 写回 {moved} 格")
    return 0


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--arm", required=True)
    ap.add_argument("--max-rounds", type=int, default=3)
    ap.add_argument("--strict-model", default="deepseek-v4-pro")
    ap.add_argument("--clone-from", default="")
    ap.add_argument("--model-mix", action="store_true")
    ap.add_argument(
        "--judge-model",
        default="",
        help="判定器模型；补格必须与主轮一致（换基座时尤其要传），否则两轮口径混在一起",
    )
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    valid, home = scan(root)
    have = valid.get(args.arm, set())
    from harness.planning import load_datasets

    tasks = load_datasets()["planning_tasks"]
    missing = [t for t in tasks if t["task_id"] not in have]
    print(f"arm={args.arm} 已有={len(have)} 缺={len(missing)}")
    if not missing or args.dry:
        return 0
    return await retry_arm(
        root,
        args.arm,
        missing,
        home,
        args.max_rounds,
        args.strict_model,
        args.clone_from,
        args.model_mix,
        args.judge_model,
    )


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
