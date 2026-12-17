#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sync_drill_meta.py — ③④ 演练报告元数据一致性校验/同步器（IACP）

用途
----
跨机房灾备恢复演练（③ drill-cross-region.json）与跨机房生产网络渗透
（④ pentest-cross-region.json）是两类互不替代的验证，但它们必须作为
**同一批次** 落盘。本脚本在跑完演练后（或 pre-commit 里）做四件事：

  1. 结构校验  两份报告的 schema_version / tier / category / result 合法
  2. 双向咬合  links.complements 互相指向对方，same_batch_field 一致
  3. 批次对齐  executed_at（允许 --skew 秒级容差）、git_commit 一致
  4. 真实ness  ③ 的 alembic_head 与 `alembic current` 比对（可取到时）；
               占位符（<...>）与 0 值 RTO 视为未回填 -> 报错

任一项不过即 exit 1，可直接在 CI / .githooks 里挡提交。
加 --stamp 可把缺失的 executed_at / git_commit / links 补齐写回（只补不覆盖，
除非 --force）。

用法（仓库根目录执行；默认路径按脚本所在位置解析，可在任意 cwd 运行）
----
    python iacp/scripts/sync_drill_meta.py                     # 只校验
    python iacp/scripts/sync_drill_meta.py --stamp             # 补元数据后校验
    python iacp/scripts/sync_drill_meta.py --results-dir iacp/experiments/results
    python iacp/scripts/sync_drill_meta.py --alembic-current f2a3b4c5d6e0
    python iacp/scripts/sync_drill_meta.py --allow-placeholder  # 本地草稿放行

退出码
----
    0  全部通过（或 --stamp 成功写回）
    1  校验失败
    2  文件缺失 / 环境异常
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = 1
# 本脚本位于 iacp/scripts/，仓库内所有路径都以 iacp 为锚点解析，
# 因此在仓库根目录、iacp/ 或任意 cwd 下执行都不会落到错误目录。
IACP_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RESULTS_DIR = IACP_ROOT / "experiments" / "results"
DEFAULT_BACKEND_DIR = IACP_ROOT / "backend"
DRILL_NAME = "drill-cross-region.json"      # ③ 数据面
PENTEST_NAME = "pentest-cross-region.json"  # ④ 攻击面

# ③ 必须回填的数值字段（占位符或缺失即判未回填）
DRILL_REQUIRED_NUM = (
    "rto_e2e_s",
    "phases.dump_s",
    "phases.transfer_s",
    "phases.restore_s",
    "phases.verify_s",
)
# ③ 一致性块必须为"干净"值
DRILL_CONSISTENCY = (
    ("consistency.row_diff_total", 0),
    ("consistency.audit_chain", "valid"),
    ("consistency.alembic_version_match", True),
)

PLACEHOLDER_RE = re.compile(r"^<.*>$")


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
class Report:
    """薄封装：记住路径，支持 dget 点号取值 + 脏标记写回。"""

    def __init__(self, path: Path):
        self.path = path
        self.data: Dict[str, Any] = {}
        self.dirty = False

    def load(self) -> None:
        # 文件缺失 / JSON 坏掉属于"环境异常"，按文件头约定的退出码 2 退出；
        # 消息写 stderr，避免和正常校验输出混在 stdout 里被当成 PASS 报告。
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError as _exc:
            sys.stderr.write(f"[FATAL] 报告缺失：{self.path}（先跑对应演练脚本）\n")
            raise SystemExit(2) from _exc
        except json.JSONDecodeError as e:
            sys.stderr.write(f"[FATAL] JSON 解析失败：{self.path}: {e}\n")
            raise SystemExit(2) from e

    def dget(self, dotted: str, default: Any = "_MISSING_") -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                if default != "_MISSING_":
                    return default
                raise KeyError(dotted)
            cur = cur[part]
        return cur

    def dset_default(self, dotted: str, value: Any) -> bool:
        """仅在缺失时写入，返回是否写了。"""
        parts = dotted.split(".")
        cur = self.data
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        if parts[-1] in cur:
            return False
        cur[parts[-1]] = value
        self.dirty = True
        return True

    def save(self) -> None:
        if self.dirty:
            self.path.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )


def is_placeholder(v: Any) -> bool:
    return isinstance(v, str) and bool(PLACEHOLDER_RE.match(v.strip()))


def git_commit() -> Optional[str]:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        return out.stdout.strip() or None
    except Exception:
        return None


def parse_ts(s: str) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def alembic_current(backend_dir: Optional[Path]) -> Optional[str]:
    """尝试读 `alembic current`；取不到返回 None（不判失败，只告警）。"""
    if backend_dir is None:
        return None
    for cand in (backend_dir, backend_dir / "iacp" / "backend"):
        if not (cand / "alembic.ini").exists():
            continue
        try:
            r = subprocess.run(
                [sys.executable, "-m", "alembic", "current"],
                cwd=str(cand), capture_output=True, text=True, timeout=30,
            )
            heads = re.findall(r"\b[0-9a-f]{8,12}\b", r.stdout + r.stderr)
            if heads:
                return heads[-1]
        except Exception:
            return None
    return None


# --------------------------------------------------------------------------- #
# 校验项
# --------------------------------------------------------------------------- #
def check_structure(r: Report, expect_tier: str, expect_cat: str,
                    allow_placeholder: bool, errs: List[str],
                    warns: List[str]) -> None:
    if r.dget("schema_version", None) != SCHEMA_VERSION:
        errs.append(f"{r.path.name}: schema_version 应为 {SCHEMA_VERSION}")
    if r.dget("tier", None) != expect_tier:
        errs.append(f"{r.path.name}: tier 应为 {expect_tier}，实际 {r.dget('tier', None)}")
    if r.dget("category", None) != expect_cat:
        errs.append(f"{r.path.name}: category 应为 {expect_cat}")
    res = r.dget("result", None)
    if res not in ("PASS", "PASS WITH FINDINGS", "FAIL"):
        errs.append(f"{r.path.name}: result 非法（{res}）")
    exe = r.dget("executed_at", None)
    if not exe:
        errs.append(f"{r.path.name}: executed_at 缺失")
    elif parse_ts(exe) is None:
        errs.append(f"{r.path.name}: executed_at 非 ISO8601（{exe}）")
    # 顶层占位符扫描
    if not allow_placeholder:
        for key in ("topology.source.region", "topology.standby.region",
                    "topology.source.endpoint", "topology.standby.endpoint",
                    "scope.authorization"):
            v = r.dget(key, None)
            if is_placeholder(v):
                errs.append(f"{r.path.name}: {key} 仍是占位符 {v}")
        b = r.dget("boundaries", [])
        if not isinstance(b, list) or len(b) < 2:
            warns.append(f"{r.path.name}: boundaries 应互相点名对方档位（当前 {len(b) if isinstance(b, list) else 0} 条）")


def check_drill_values(d: Report, allow_placeholder: bool,
                       alembic_override: Optional[str],
                       backend: Optional[Path],
                       errs: List[str], warns: List[str]) -> None:
    for key in DRILL_REQUIRED_NUM:
        v = d.dget(key, None)
        if v is None:
            errs.append(f"③ {key} 缺失（RTO 未回填）")
        elif is_placeholder(v):
            if not allow_placeholder:
                errs.append(f"③ {key} 仍是占位符")
        elif not isinstance(v, (int, float)) or v <= 0:
            errs.append(f"③ {key} 必须为正数，实际 {v}")
    if d.dget("rto_includes_transfer", None) is not True:
        errs.append("③ rto_includes_transfer 必须为 true（端到端 RTO 含跨机房传输）")
    for key, want in DRILL_CONSISTENCY:
        got = d.dget(key, None)
        if got != want:
            errs.append(f"③ {key} 应为 {want!r}，实际 {got!r}")
    # phases 求和 vs rto_e2e_s 粗校
    try:
        parts = [d.dget(f"phases.{p}", 0) or 0 for p in
                 ("dump_s", "transfer_s", "create_db_s", "restore_s",
                  "verify_s", "switchover_s", "switchback_s")]
        e2e = d.dget("rto_e2e_s", None)
        if isinstance(e2e, (int, float)) and sum(parts) > 0:
            if e2e < max(parts):
                errs.append(f"③ rto_e2e_s({e2e}) 小于最长单阶段耗时({max(parts)})")
            elif sum(parts) > e2e * 1.5:
                warns.append(f"③ phases 求和 {sum(parts):.2f}s 明显大于 rto_e2e_s {e2e}s，确认是否存在并行阶段")
    except TypeError:
        warns.append("③ phases 含非数值，跳过求和校验")
    # alembic head
    head = d.dget("alembic_head", None)
    actual = alembic_override or alembic_current(backend)
    if actual and head and not is_placeholder(head):
        if head != actual and not actual.startswith(str(head)) and not str(head).startswith(actual):
            errs.append(f"③ alembic_head ={head} 与 `alembic current`={actual} 不一致")
    elif actual and (not head or is_placeholder(head)):
        errs.append(f"③ alembic_head 未回填，实际库为 {actual}")
    elif not actual:
        warns.append("未能取到 `alembic current`，跳过迁移版本实测比对")


def check_pentest_values(p: Report, errs: List[str], warns: List[str]) -> None:
    findings = p.dget("findings", None)
    if not isinstance(findings, list) or not findings:
        errs.append("④ findings 为空（渗透未产出逐项证据）")
        return
    s = p.dget("summary", {}) or {}
    n = len(findings)
    npass = sum(1 for f in findings if f.get("result") == "PASS")
    nfail = sum(1 for f in findings if f.get("result") == "FAIL")
    nother = n - npass - nfail
    if s.get("total") not in (None, n):
        errs.append(f"④ summary.total={s.get('total')} 与 findings 实际 {n} 条不符")
    if s.get("pass") not in (None, npass):
        errs.append(f"④ summary.pass={s.get('pass')} 与实际 PASS {npass} 不符")
    if s.get("fail") not in (None, nfail):
        errs.append(f"④ summary.fail={s.get('fail')} 与实际 FAIL {nfail} 不符")
    # result 与 FAIL 数自洽
    res = p.dget("result", None)
    if nfail > 0 and res == "PASS":
        errs.append("④ 存在 FAIL 项但 result=PASS，应改 PASS WITH FINDINGS / FAIL")
    if nfail == 0 and res == "FAIL":
        errs.append("④ 无 FAIL 项却标 FAIL")
    # 证据不得为空/占位
    for f in findings:
        fid = f.get("id", "?")
        if not f.get("evidence") or is_placeholder(f.get("evidence")):
            errs.append(f"④ {fid} evidence 缺失或是占位符")
        if f.get("result") not in ("PASS", "FAIL", "N/A"):
            errs.append(f"④ {fid} result 非法（{f.get('result')}）")
    if nfail > 0:
        open_ = p.dget("open_issues", [])
        if not isinstance(open_, list) or not open_:
            errs.append("④ 有 FAIL 项但 open_issues 为空，需登记编号与整改")
    # ROE 必须非破坏
    roe = p.dget("scope.rules_of_engagement", "")
    if "no_dos" not in str(roe) or "no_write_destructive" not in str(roe):
        warns.append("④ rules_of_engagement 应显式声明 no_write_destructive / no_dos")
    auth = p.dget("scope.authorization", None)
    if not auth:
        errs.append("④ scope.authorization 缺失（渗透须有授权窗口）")
    elif is_placeholder(auth):
        errs.append("④ scope.authorization 仍是占位符")
    if nother:
        warns.append(f"④ 有 {nother} 条非 PASS/FAIL 状态，确认是否为 N/A 豁免项")


def check_cross_links(d: Report, p: Report, skew: float,
                      errs: List[str], warns: List[str]) -> None:
    # 双向 complements
    d_back = d.dget("links.complements", None)
    p_back = p.dget("links.complements", None)
    if d_back != PENTEST_NAME:
        errs.append(f"③ links.complements = {d_back!r}，应指向 {PENTEST_NAME}")
    if p_back != DRILL_NAME:
        errs.append(f"④ links.complements = {p_back!r}，应指向 {DRILL_NAME}")
    # same_batch_field
    df = d.dget("links.same_batch_field", None)
    pf = p.dget("links.same_batch_field", None)
    if df != pf:
        errs.append(f"同批次字段不一致：③ {df!r} vs ④ {pf!r}")
    else:
        field = df or "executed_at"
        # 字段在报告里缺失时给默认值：这里要的是"报一条 FAIL"，
        # 而不是让 KeyError 直接终止校验（缺字段本身就是待修的问题）。
        a, b = d.dget(field, None), p.dget(field, None)
        if not a or not b:
            errs.append(f"同批次字段 {field} 有一侧缺失")
        else:
            ta, tb = parse_ts(a), parse_ts(b)
            if ta and tb:
                gap = abs((ta - tb).total_seconds())
                if gap > skew:
                    errs.append(f"批次不同步：③ {a} vs ④ {b}，相差 {gap:.0f}s > 容差 {skew}s")
            elif a != b:
                errs.append(f"同批次字段 {field} 不等：③ {a} vs ④ {b}")
    # git_commit
    gc_d, gc_p = d.dget("git_commit", None), p.dget("git_commit", None)
    if gc_d and gc_p and gc_d != gc_p:
        errs.append(f"git_commit 不一致：③ {gc_d[:12]} vs ④ {gc_p[:12]}")
    elif not gc_d or not gc_p:
        warns.append("git_commit 有一侧未回填，无法确认同一代码基线")
    # boundaries 互相点名
    db = " ".join(str(x) for x in d.dget("boundaries", []))
    pb = " ".join(str(x) for x in p.dget("boundaries", []))
    if "pentest" not in db and "渗透" not in db:
        warns.append("③ boundaries 未点名 ④ 渗透，存在被单独当‘灾备达标’的风险")
    if "drill" not in pb and "灾备" not in pb and "恢复" not in pb:
        warns.append("④ boundaries 未点名 ③ 灾备，存在被单独当‘安全达标’的风险")
    # ② 档降级声明
    sup = d.dget("links.supersedes", [])
    if "drill-vm-wsl2.json" not in [str(x) for x in (sup or [])]:
        warns.append("③ links.supersedes 未声明 drill-vm-wsl2.json（②档应降级为可重建性证据）")


# --------------------------------------------------------------------------- #
# stamp：只补不覆盖
# --------------------------------------------------------------------------- #
def stamp(d: Report, p: Report, commit: Optional[str], force: bool) -> List[str]:
    done: List[str] = []
    now = dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")
    for r, name in ((d, DRILL_NAME), (p, PENTEST_NAME)):
        if r.dset_default("executed_at", now) or force:
            done.append(f"{name}: executed_at={now}")
        if commit and (r.dset_default("git_commit", commit) or force):
            done.append(f"{name}: git_commit={commit[:12]}")
        links = r.data.setdefault("links", {})
        if "complements" not in links or force:
            links["complements"] = PENTEST_NAME if name == DRILL_NAME else DRILL_NAME
            r.dirty = True
            done.append(f"{name}: links.complements={links['complements']}")
        if "same_batch_field" not in links or force:
            links["same_batch_field"] = "executed_at"
            r.dirty = True
            done.append(f"{name}: links.same_batch_field=executed_at")
    if force and commit:
        for r in (d, p):
            r.data["git_commit"] = commit
            r.dirty = True
    # 批次对齐：以 ③ 为准把 ④ 拉齐（仅当容差内可对齐语义，这里直接取 ③）
    d_ts, p_ts = d.dget("executed_at", None), p.dget("executed_at", None)
    if d_ts and p_ts and d_ts != p_ts:
        if force:
            p.data["executed_at"] = d_ts
            p.dirty = True
            done.append(f"{PENTEST_NAME}: executed_at 对齐为 ③ 的批次")
    return done


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(
        description="校验/同步 ③灾备演练 与 ④跨机房渗透 报告元数据",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR,
                    help="报告目录（默认 iacp/experiments/results；相对路径按 cwd 解析）")
    ap.add_argument("--stamp", action="store_true",
                    help="补齐 executed_at/git_commit/links 后校验（只补不覆盖）")
    ap.add_argument("--force", action="store_true",
                    help="配合 --stamp，强制覆盖 executed_at/git_commit/links")
    ap.add_argument("--skew", type=float, default=60.0,
                    help="两报告 executed_at 允许的最大秒差")
    ap.add_argument("--alembic-current", type=str, default=None,
                    help="手动指定 alembic head，跳过 `alembic current` 探测")
    ap.add_argument("--backend-dir", type=Path, default=DEFAULT_BACKEND_DIR,
                    help="iacp/backend 路径，用于探测 alembic current")
    ap.add_argument("--allow-placeholder", action="store_true",
                    help="允许 <...> 占位符（本地草稿用，CI 不要开）")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    args = ap.parse_args()

    root = Path.cwd()
    if args.results_dir.is_absolute():
        results = args.results_dir
    else:
        # 相对路径先按 cwd 解析；不存在则退回 iacp/ 锚点，避免从 iacp/ 里执行时
        # 落到 iacp/iacp/experiments/results 这种错误目录。
        results = root / args.results_dir
        if not results.is_dir():
            alt = IACP_ROOT / args.results_dir
            if alt.is_dir():
                results = alt
    d = Report(results / DRILL_NAME)
    p = Report(results / PENTEST_NAME)
    d.load()
    p.load()

    errs: List[str] = []
    warns: List[str] = []

    if args.stamp:
        for line in stamp(d, p, git_commit(), args.force):
            warns.append(f"stamp: {line}")
        d.save()
        p.save()

    check_structure(d, "3", "disaster_recovery", args.allow_placeholder, errs, warns)
    check_structure(p, "4", "security_penetration", args.allow_placeholder, errs, warns)
    check_drill_values(d, args.allow_placeholder, args.alembic_current,
                       args.backend_dir, errs, warns)
    check_pentest_values(p, errs, warns)
    check_cross_links(d, p, args.skew, errs, warns)

    # 缺文件级别的兜底：目录里得能看见对方
    if not (results / PENTEST_NAME).exists():
        errs.append("④ 报告不存在，③ 不可单独作为‘灾备+安全已达标’证据")
    if not (results / DRILL_NAME).exists():
        errs.append("③ 报告不存在，④ 不可单独作为佐证")

    ok = not errs
    if args.json:
        print(json.dumps({
            "ok": ok,
            "errors": errs,
            "warnings": warns,
            "drill": str(d.path),
            "pentest": str(p.path),
        }, ensure_ascii=False, indent=2))
    else:
        print("=" * 62)
        print(" IACP ③④ 演练报告元数据同步校验")
        print("=" * 62)
        for w in warns:
            print(f"  [WARN] {w}")
        for e in errs:
            print(f"  [FAIL] {e}")
        print("-" * 62)
        if ok:
            print(f"  PASS  ③ {d.path.name}  ↔  ④ {p.path.name}  批次/双向链接/口径一致")
            if warns:
                print(f"        （{len(warns)} 条告警，不阻断）")
        else:
            print(f"  FAILED  {len(errs)} 项不通过，拒绝作为同批次证据落盘")
        print("=" * 62)

    # 校验过程可能把 dget 默认值写进 data？不会；但 stamp 已存过
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
