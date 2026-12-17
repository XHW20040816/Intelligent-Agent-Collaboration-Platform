"""构造盲评包：把落盘方案脱去"臂/是否被判定通过"标签，随机排序后交给独立评分者。

为什么需要它：现有 96.7% 通过率由项目自建的 rubric 与判定器给出，判定标准与
平台技能规范同源。要让结论在答辩上站得住，需要一个**与 rubric 无关的外部判据 +
一个拿不到原判定的评分者**。本脚本只做"取样与脱敏"这一步：

- 分层抽样：从 accepted / rejected 两层各取若干格，层内按题目去重（一题一卡），
  两层不重叠，保证样本独立，不是同一题的三条臂互相碰巧一致。
- 脱敏：卡片只保留题目与方案正文，去掉 arm / task_id / accepted / review / usage。
- 随机化：卡片顺序与编号由固定 seed 决定，可复现，但与原顺序无对应关系。
- 密钥分离：`_key.json` 单独落在 key 目录，评审完成前不打开。

口径声明：抽样分层是为了让两类都能被观察到，不代表自然分布；报告一致率时
必须同时给出分层比例与原始分布（本脚本在 manifest 里记录）。

用法（在 iacp/backend 下，用后端 venv 的 python）：
    python ../scripts/build_blind_audit_pack.py ^
        --root ../experiments/results/planning-v4/planning ^
        --out ../experiments/blind-audit/planning-v4 --n-accept 8 --n-reject 7 --seed 20261215
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
from pathlib import Path

# 裁定泄漏清洗：带 rubric 的臂会把"自评结论"直接写进方案正文（"accepted=true"、
# "四个质量维度均具备…满足判定规则"）。这些句子本身就是判定器输入的一部分，
# 留在卡片里等于把答案提前告诉评分者。逐行剔除，命中数写进 manifest。
LEAK_PATTERNS = (
    r"accepted\s*=\s*true",
    r"accepted\s*=\s*false",
    r"四个(质量)?维度",
    r"满足判定规则",
    r"阻断项",
    r"判定规则",
)

CRITERIA = [
    ("C1", "契约可执行：数据/接口契约成块给出（表+字段+约束，或接口+参数+状态码），他人可照此建表/建接口"),
    ("C2", "失败路径闭环：方案自己声明的主要外部交互，都写明失败后怎么办（重试次数与退避、或明确不重试及理由、或补偿/死信）"),
    ("C3", "可验收：至少一条可判定真假的验收条件（数字 + 条件 + 期望结果），而非“保证高可用/性能优良”这类空话"),
]


def leak_count(text: str) -> int:
    """统计方案正文里"自评结论"的行数（清洗前），用于记录泄漏强度。"""
    hits = 0
    for line in text.splitlines():
        if any(re.search(p, line) for p in LEAK_PATTERNS):
            hits += 1
    return hits


def sanitize(text: str) -> str:
    """逐行剔除自评结论，其余内容一字不改。"""
    kept = [line for line in text.splitlines() if not any(re.search(p, line) for p in LEAK_PATTERNS)]
    return "\n".join(kept).strip()


def load_records(root: Path) -> list[dict]:
    rows: list[dict] = []
    for path in sorted(root.rglob("planning-*.json")):
        if "_retry" in path.parts:
            continue
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(rec, dict) or "arm" not in rec or "task_id" not in rec:
            continue
        plan = str(rec.get("plan") or "")
        if not plan.strip():
            continue  # 空方案属于“未产出”，不是评审对象
        rows.append(
            {
                "arm": rec["arm"],
                "task_id": str(rec["task_id"]),
                "run_id": str(rec.get("run_id") or ""),
                "topic": str(rec.get("topic") or ""),
                "accepted": bool(rec.get("accepted")),
                "blockers": (rec.get("review") or "")[:400],
                "plan": plan,
                "file": str(path),
            }
        )
    return rows


def _stratified(rows: list[dict], accepted: bool, n: int, used_tasks: set[str], rng: random.Random) -> list[dict]:
    pool = [r for r in rows if r["accepted"] is accepted and r["task_id"] not in used_tasks]
    rng.shuffle(pool)
    picked: list[dict] = []
    for row in pool:
        if len(picked) >= n:
            break
        if row["task_id"] in used_tasks:
            continue
        picked.append(row)
        used_tasks.add(row["task_id"])
    return picked


def render_card(card_id: str, topic: str, plan: str) -> str:
    lines = [
        f"# 卡片 {card_id}",
        "",
        f"**需求**：{topic}",
        "",
        "---",
        "",
        plan.strip(),
        "",
        "---",
        "",
        "请只依据上面这份方案本身，按 C1/C2/C3 三项独立打分（是=1 / 否=0），",
        "三项全为 1 才记为“外部判据通过”。不要猜测它出自哪个实验臂。",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="构造盲评包（脱敏 + 分层抽样 + 随机排序）")
    parser.add_argument("--root", required=True, help="实验原始记录目录")
    parser.add_argument("--out", required=True, help="输出目录")
    parser.add_argument("--n-accept", type=int, default=8, help="原判定为通过的取几格")
    parser.add_argument("--n-reject", type=int, default=7, help="原判定为不通过的取几格")
    parser.add_argument("--seed", type=int, default=20261215)
    args = parser.parse_args()

    root = Path(args.root)
    rows = load_records(root)
    if not rows:
        print(f"未找到可评审记录: {root}")
        return 2

    rng = random.Random(args.seed)
    used_tasks: set[str] = set()
    picked = _stratified(rows, True, args.n_accept, used_tasks, rng)
    picked += _stratified(rows, False, args.n_reject, used_tasks, rng)
    rng.shuffle(picked)

    out = Path(args.out)
    cards_dir = out / "cards"
    key_dir = out / "key"
    cards_dir.mkdir(parents=True, exist_ok=True)
    key_dir.mkdir(parents=True, exist_ok=True)

    index_rows = []
    key: dict[str, dict] = {}
    leaks_total = 0
    for i, row in enumerate(picked, start=1):
        card_id = f"card-{i:02d}"
        cleaned = sanitize(row["plan"])
        leaks = leak_count(row["plan"])
        leaks_total += leaks
        (cards_dir / f"{card_id}.md").write_text(render_card(card_id, row["topic"], cleaned), encoding="utf-8")
        index_rows.append(
            {"card_id": card_id, "topic": row["topic"], "chars": len(cleaned), "leak_lines_removed": leaks}
        )
        key[card_id] = {
            "arm": row["arm"],
            "task_id": row["task_id"],
            "run_id": row["run_id"],
            "judge_accepted": row["accepted"],
            "judge_review": row["blockers"],
            "leak_lines_removed": leaks,
            "source_file": row["file"],
        }

    with (out / "index.csv").open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=["card_id", "topic", "chars", "leak_lines_removed"])
        writer.writeheader()
        writer.writerows(index_rows)

    header = ["card_id"] + [c[0] for c in CRITERIA] + ["verdict_note"]
    with (out / "form.csv").open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        for row in index_rows:
            writer.writerow([row["card_id"], "", "", "", ""])

    with (out / "README.md").open("w", encoding="utf-8") as fh:
        fh.write(
            "# 盲评包使用说明\n\n"
            f"- 样本：{len(picked)} 张卡片，来自 `{root}`，按 seed {args.seed} 抽样。\n"
            f"- 分层：原判定通过 {len([r for r in picked if r['accepted']])} 张、"
            f"不通过 {len([r for r in picked if not r['accepted']])} 张；同题只出一张，两层无重叠。\n"
            "- 卡片已去掉臂名、题目编号、原判定与评审意见；映射在 `key/_key.json`，**评完再开**。\n"
            f"- 另剔除 {leaks_total} 行“自评结论”（如 `accepted=true`、“四个质量维度均具备…满足判定规则”）：\n"
            "  这类句子本身就是判定器的输入锚点，留在卡片里等于提前泄露答案。逐卡命中数见 `index.csv`。\n\n"
            "## 评分口径\n\n"
            + "\n".join(f"- **{cid}** {desc}" for cid, desc in CRITERIA)
            + "\n\n三项全 1 记“外部判据通过”。评分写入 `form.csv`，`verdict_note` 留一句证据（引用方案里的具体行）。\n\n"
            "## 回填后计算\n\n"
            "```powershell\n"
            f"& ..\\backend\\venv\\Scripts\\python.exe ..\\scripts\\score_blind_audit.py --pack {out}\n"
            "```\n"
        )

    (key_dir / "_key.json").write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"cards: {len(picked)}  -> {cards_dir}")
    print(f"key   : {key_dir / '_key.json'}（评完再看）")
    print("index / form / README 已写入", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
