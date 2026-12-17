# -*- coding: utf-8 -*-
"""自动生成 mutmut 变异目标副本（消除双源手工同步的维护负担）。

mutmut 2.x 不支持函数级过滤，而整文件变异会把 record/record_change 等
依赖数据库的函数也变异出来（其变异体在纯单元 runner 下必然"幸存"，
污染变异分数）。因此变异测试只针对 build_changes：本脚本用 AST 从
app/core/audit.py 抽取该函数，写入 scripts/mutation_target_audit.py。

用法（每次改完 build_changes 后重跑，或直接重跑守护测试）：
    python scripts/gen_mutation_target.py
守护测试 test_build_changes_copy_sync.py 会校验副本未漂移。
"""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "app" / "core" / "audit.py"
TARGET = ROOT / "scripts" / "mutation_target_audit.py"
FUNC = "build_changes"

HEADER = '''# -*- coding: utf-8 -*-
"""自动生成（scripts/gen_mutation_target.py）：勿手改。

mutmut 变异对象，内容为 app/core/audit.py::build_changes 的逐字副本。
每次真实实现变更后重跑生成脚本，守护测试会校验一致性。
"""
'''


def extract() -> str:
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == FUNC:
            return ast.get_source_segment(SOURCE.read_text(encoding="utf-8"), node)
    raise SystemExit(f"{SOURCE} 中未找到 {FUNC}")


def main() -> int:
    body = extract()
    TARGET.write_text(HEADER + body + "\n", encoding="utf-8")
    print(f"已生成 {TARGET.relative_to(ROOT)}（{FUNC}，{len(body.splitlines())} 行）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
