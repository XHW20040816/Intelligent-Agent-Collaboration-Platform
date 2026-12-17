# -*- coding: utf-8 -*-
"""
IACP 系统运行日志统计分析脚本
=================================
数据来源：iacp/backend/logs/ 下的真实运行日志（loguru 格式）
仅统计真实记录，不生成任何模拟数据。

输出：
  - analysis/output/summary.txt        文字统计报告
  - analysis/output/*.csv              各维度明细表
  - analysis/output/log_analysis.png   多维可视化图表
"""

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from collections import Counter

import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# ---- 中文字体（Windows 自带）----
plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False

# ---- 路径 ----
BASE = Path(__file__).resolve().parent
LOG_DIR = BASE.parent / "logs"
OUT_DIR = BASE / "output"
OUT_DIR.mkdir(exist_ok=True)
PYTEST_XML = OUT_DIR / "pytest_report.xml"

# loguru 行格式：时间 | 级别 | 模块:函数:行号 - 消息
LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+)\s+\|\s+"
    r"(?P<level>\w+)\s+\|\s+"
    r"(?P<module>[\w.]+):(?P<func>\w+):(?P<line>\d+)\s+-\s+"
    r"(?P<msg>.*)$"
)
TAG_RE = re.compile(r"^\[(?P<tag>\w+)\]")
AGENT_RE = re.compile(r"(?P<agent>Code|Test|Review|Doc)Agent")
STATUS_RE = re.compile(r"→\s*(?P<status>\w+)")
IOA_RE = re.compile(r"\b(REQUEST|REJECT|INFORM|RESPONSE)\b")


def parse_logs() -> pd.DataFrame:
    """解析 logs 目录下所有日志，返回结构化 DataFrame（仅真实记录）。"""
    rows = []
    for log_file in sorted(LOG_DIR.glob("*.log")):
        text = log_file.read_text(encoding="utf-8", errors="ignore")
        for raw in text.splitlines():
            m = LINE_RE.match(raw)
            if not m:
                continue  # 跳过堆栈续行 / 空行
            d = m.groupdict()
            msg = d["msg"]

            tag_m = TAG_RE.match(msg)
            agent_m = AGENT_RE.search(msg)
            status_m = STATUS_RE.search(msg)
            ioa_m = IOA_RE.search(msg) if (tag_m and tag_m.group("tag") == "MsgLog") else None

            rows.append({
                "ts": pd.to_datetime(d["ts"]),
                "level": d["level"],
                "module": d["module"],
                "func": d["func"],
                "tag": tag_m.group("tag") if tag_m else "其他",
                "agent": agent_m.group("agent") + "Agent" if agent_m else None,
                "status": status_m.group("status") if status_m else None,
                "ioa": ioa_m.group(1) if ioa_m else None,
                "msg": msg,
                "source": log_file.name,
            })

    if not rows:
        print("未在日志中解析到任何有效记录。")
        sys.exit(1)

    df = pd.DataFrame(rows)
    df["hour"] = df["ts"].dt.strftime("%m-%d %H:00")
    df["date"] = df["ts"].dt.strftime("%Y-%m-%d")
    return df


def fail_reasons(df: pd.DataFrame) -> Counter:
    """从自愈告警中提取主 Agent 失败原因分布（真实数据）。"""
    c = Counter()
    for msg in df.loc[df["msg"].str.contains("主 Agent", na=False), "msg"]:
        if "404 Not Found" in msg:
            c["404 Not Found"] += 1
        elif "All connection attempts failed" in msg:
            c["连接失败"] += 1
        elif "agent rejected" in msg:
            c["Agent 拒绝(REJECT)"] += 1
        elif "断路器 OPEN" in msg:
            c["断路器 OPEN 跳过"] += 1
        else:
            c["其他"] += 1
    # 断路器 OPEN 单独统计（不在“主 Agent 失败”句式里）
    open_cnt = int(df["msg"].str.contains("断路器 OPEN", na=False).sum())
    if open_cnt:
        c["断路器 OPEN 跳过"] += open_cnt
    return c


def write_report(df: pd.DataFrame, reasons: Counter):
    lines = []
    add = lines.append
    add("=" * 56)
    add("        IACP 系统运行日志统计分析报告")
    add("=" * 56)
    add(f"数据来源目录 : {LOG_DIR}")
    add(f"有效日志文件 : {', '.join(sorted(df['source'].unique()))}")
    add(f"解析记录总数 : {len(df)} 条")
    add(f"时间跨度     : {df['ts'].min()}  ~  {df['ts'].max()}")
    add("")
    add("【1】日志级别分布")
    for k, v in df["level"].value_counts().items():
        add(f"    {k:<9}: {v:>4} 条  ({v/len(df)*100:.1f}%)")
    add("")
    add("【2】核心模块活跃度")
    for k, v in df["module"].value_counts().items():
        add(f"    {k:<32}: {v:>4} 条")
    add("")
    add("【3】事件标签分布")
    for k, v in df["tag"].value_counts().items():
        add(f"    {k:<14}: {v:>4} 条")
    add("")
    add("【4】四类智能体活动次数")
    for k, v in df["agent"].value_counts().items():
        add(f"    {k:<14}: {v:>4} 次")
    add("")
    add("【5】IoA 协议消息类型")
    for k, v in df["ioa"].value_counts().items():
        add(f"    {k:<10}: {v:>4} 条")
    add("")
    add("【6】主 Agent 失败 / 自愈触发原因分布")
    for k, v in reasons.most_common():
        add(f"    {k:<18}: {v:>4} 次")
    add("")
    sub_done = int(df["msg"].str.contains("completed", na=False).sum())
    fallback = int(df["func"].eq("_llm_fallback").sum())
    add("【7】自愈与兜底关键指标")
    add(f"    降级至 LLM 兜底次数      : {int(df['msg'].str.contains('降级至 LLM', na=False).sum())} 次")
    add(f"    LLM 兜底实际调用(_llm_fallback): {fallback} 次")
    add(f"    子任务最终 completed 数  : {sub_done} 个")
    err = int(df['level'].eq('ERROR').sum())
    warn = int(df['level'].eq('WARNING').sum())
    add(f"    告警(WARNING)/错误(ERROR): {warn} / {err}")
    add("=" * 56)

    report = "\n".join(lines)
    (OUT_DIR / "summary.txt").write_text(report, encoding="utf-8")
    print(report)


def export_csv(df: pd.DataFrame, reasons: Counter):
    df["level"].value_counts().rename_axis("level").to_frame("count").to_csv(OUT_DIR / "by_level.csv", encoding="utf-8-sig")
    df["module"].value_counts().rename_axis("module").to_frame("count").to_csv(OUT_DIR / "by_module.csv", encoding="utf-8-sig")
    df["tag"].value_counts().rename_axis("tag").to_frame("count").to_csv(OUT_DIR / "by_tag.csv", encoding="utf-8-sig")
    df["agent"].value_counts().rename_axis("agent").to_frame("count").to_csv(OUT_DIR / "by_agent.csv", encoding="utf-8-sig")
    pd.Series(dict(reasons)).rename_axis("reason").to_frame("count").to_csv(OUT_DIR / "fail_reasons.csv", encoding="utf-8-sig")


def plot(df: pd.DataFrame, reasons: Counter):
    fig, axes = plt.subplots(2, 3, figsize=(18, 10))
    fig.suptitle("IACP 多智能体系统运行日志统计分析（真实运行数据）", fontsize=18, fontweight="bold")

    colors = ["#6366F1", "#22D3EE", "#34D399", "#FBBF24", "#FB7185", "#A78BFA"]

    # 1 日志级别（饼图）
    lv = df["level"].value_counts()
    axes[0, 0].pie(lv.values, labels=lv.index, autopct="%1.1f%%", colors=colors, startangle=90)
    axes[0, 0].set_title("日志级别分布")

    # 2 事件标签（条形）
    tag = df["tag"].value_counts()
    axes[0, 1].barh(tag.index[::-1], tag.values[::-1], color="#6366F1")
    axes[0, 1].set_title("事件标签分布")
    for i, v in enumerate(tag.values[::-1]):
        axes[0, 1].text(v, i, f" {v}", va="center", fontsize=9)

    # 3 四类智能体活动（条形）
    ag = df["agent"].value_counts()
    axes[0, 2].bar(ag.index, ag.values, color=colors)
    axes[0, 2].set_title("四类智能体活动次数")
    for i, v in enumerate(ag.values):
        axes[0, 2].text(i, v, str(v), ha="center", va="bottom", fontsize=9)

    # 4 主 Agent 失败 / 自愈原因（条形）
    rs = pd.Series(dict(reasons)).sort_values()
    axes[1, 0].barh(rs.index, rs.values, color="#FB7185")
    axes[1, 0].set_title("主 Agent 失败 / 自愈触发原因")
    for i, v in enumerate(rs.values):
        axes[1, 0].text(v, i, f" {v}", va="center", fontsize=9)

    # 5 IoA 协议消息类型（条形）
    ioa = df["ioa"].value_counts()
    if len(ioa):
        axes[1, 1].bar(ioa.index, ioa.values, color="#22D3EE")
        for i, v in enumerate(ioa.values):
            axes[1, 1].text(i, v, str(v), ha="center", va="bottom", fontsize=9)
    axes[1, 1].set_title("IoA 协议消息类型")

    # 6 按小时活动趋势（折线）
    hourly = df.groupby("hour").size()
    axes[1, 2].plot(range(len(hourly)), hourly.values, marker="o", color="#34D399")
    axes[1, 2].set_xticks(range(len(hourly)))
    axes[1, 2].set_xticklabels(hourly.index, rotation=45, ha="right", fontsize=7)
    axes[1, 2].set_title("系统活动按小时趋势")
    axes[1, 2].set_ylabel("日志条数")

    plt.tight_layout(rect=[0, 0, 1, 0.96])
    out = OUT_DIR / "log_analysis.png"
    fig.savefig(out, dpi=130, bbox_inches="tight")
    print(f"\n图表已保存: {out}")


def parse_pytest():
    """解析 pytest 生成的 JUnit XML，返回真实单元测试统计（不存在则返回 None）。"""
    if not PYTEST_XML.exists():
        return None
    root = ET.parse(PYTEST_XML).getroot()
    suite = root.find("testsuite") if root.tag == "testsuites" else root
    s = {
        "tests": int(suite.get("tests", 0)),
        "failures": int(suite.get("failures", 0)),
        "errors": int(suite.get("errors", 0)),
        "skipped": int(suite.get("skipped", 0)),
        "time": float(suite.get("time", 0)),
    }
    s["passed"] = s["tests"] - s["failures"] - s["errors"] - s["skipped"]

    by_file, failed_cases = {}, []
    for tc in suite.findall("testcase"):
        parts = tc.get("classname", "").split(".")
        file = next((p for p in parts if p.startswith("test_")), parts[-1] if parts else "其他")
        rec = by_file.setdefault(file, {"passed": 0, "failed": 0, "skipped": 0})
        fe = tc.find("failure") if tc.find("failure") is not None else tc.find("error")
        if fe is not None:
            rec["failed"] += 1
            msg = (fe.get("message") or "").strip().splitlines()
            failed_cases.append((tc.get("name", ""), msg[0] if msg else ""))
        elif tc.find("skipped") is not None:
            rec["skipped"] += 1
        else:
            rec["passed"] += 1
    return {"summary": s, "by_file": by_file, "failed_cases": failed_cases}


def write_pytest_report(pt):
    """将 pytest 真实统计追加写入 summary.txt 并导出 CSV。"""
    if not pt:
        print("\n未找到 pytest_report.xml，跳过单元测试统计。")
        return
    s = pt["summary"]
    execu = s["passed"] + s["failures"] + s["errors"]
    rate = (s["passed"] / execu * 100) if execu else 0
    lines = [
        "", "=" * 56,
        "        IACP 后端核心引擎单元测试（pytest）真实结果",
        "=" * 56,
        f"用例总数 : {s['tests']}  (通过 {s['passed']} / 失败 {s['failures']} / 错误 {s['errors']} / 跳过 {s['skipped']})",
        f"可执行用例通过率 : {s['passed']}/{execu} = {rate:.1f}%  (耗时 {s['time']:.2f}s)",
        "", "【按测试文件】",
    ]
    for f, r in pt["by_file"].items():
        lines.append(f"    {f:<22}: 通过 {r['passed']} / 失败 {r['failed']} / 跳过 {r['skipped']}")
    if pt["failed_cases"]:
        lines += ["", "【失败用例（真实记录，反映实现与预期设计的差异）】"]
        for name, msg in pt["failed_cases"]:
            lines.append(f"    - {name}: {msg}")
    lines.append("=" * 56)
    report = "\n".join(lines)
    with open(OUT_DIR / "summary.txt", "a", encoding="utf-8") as fp:
        fp.write("\n" + report)
    pd.DataFrame([{"file": f, **r} for f, r in pt["by_file"].items()]).to_csv(
        OUT_DIR / "pytest_by_file.csv", index=False, encoding="utf-8-sig")
    print(report)


def plot_pytest(pt):
    """绘制单元测试真实结果图（unit_test_analysis.png）。"""
    if not pt:
        return
    s = pt["summary"]
    fig, axes = plt.subplots(1, 2, figsize=(14, 6))
    fig.suptitle("IACP 后端核心引擎单元测试真实结果（pytest）", fontsize=16, fontweight="bold")

    labels = ["通过", "失败", "跳过"]
    vals = [s["passed"], s["failures"] + s["errors"], s["skipped"]]
    colors = ["#34D399", "#FB7185", "#FBBF24"]
    keep = [(l, v, c) for l, v, c in zip(labels, vals, colors) if v > 0]
    axes[0].pie([v for _, v, _ in keep], labels=[f"{l} {v}" for l, v, _ in keep],
                autopct="%1.1f%%", colors=[c for _, _, c in keep], startangle=90)
    axes[0].set_title(f"总体用例结果分布（共 {s['tests']} 项）")

    files = list(pt["by_file"].keys())
    passed = [pt["by_file"][f]["passed"] for f in files]
    failed = [pt["by_file"][f]["failed"] for f in files]
    skipped = [pt["by_file"][f]["skipped"] for f in files]
    x = range(len(files))
    axes[1].bar(x, passed, color="#34D399", label="通过")
    axes[1].bar(x, failed, bottom=passed, color="#FB7185", label="失败")
    axes[1].bar(x, skipped, bottom=[p + f for p, f in zip(passed, failed)], color="#FBBF24", label="跳过")
    axes[1].set_xticks(list(x))
    axes[1].set_xticklabels(files, rotation=15, ha="right", fontsize=9)
    axes[1].set_title("各测试文件用例结果")
    axes[1].legend()

    plt.tight_layout(rect=[0, 0, 1, 0.95])
    out = OUT_DIR / "unit_test_analysis.png"
    fig.savefig(out, dpi=130, bbox_inches="tight")
    print(f"图表已保存: {out}")


def main():
    df = parse_logs()
    reasons = fail_reasons(df)
    write_report(df, reasons)
    export_csv(df, reasons)
    plot(df, reasons)
    pt = parse_pytest()
    write_pytest_report(pt)
    plot_pytest(pt)


if __name__ == "__main__":
    main()
