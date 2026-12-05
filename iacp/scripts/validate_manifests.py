"""Kubernetes 清单静态校验：解析多文档 YAML 并检查必需字段。

用途：CI 在没有集群的情况下尽早发现缩进、重复 key、缺失 apiVersion/kind/
metadata.name 等低级错误。校验不依赖 kubectl，也不会访问网络。
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DIR = ROOT / "deploy" / "k8s"
REQUIRED = ("apiVersion", "kind", "metadata")

# 同一批 YAML 里混着两类东西：要在集群里创建的对象，和"怎么起一个测试集群"
# 的描述文件（kind 的 Cluster 配置，apiVersion=kind.x-k8s.io/*）。后者由 kind
# 自己解析，没有 metadata，拿 workload 的字段要求去卡它只会得到假错误——
# 但也不能静默跳过：跳过数要打印出来，否则"校验通过"会掩盖文件根本没被看。
NON_WORKLOAD_GROUPS = ("kind.x-k8s.io/",)


def is_workload_manifest(doc: dict) -> bool:
    api_version = str(doc.get("apiVersion") or "")
    return not any(api_version.startswith(prefix) for prefix in NON_WORKLOAD_GROUPS)


def validate_file(path: Path) -> tuple[list[str], int]:
    """返回 (错误列表, 被跳过的非 workload 文档数)。"""
    errors: list[str] = []
    skipped = 0
    try:
        docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001 - 汇总所有文件错误
        return [f"{path.name}: YAML 解析失败: {exc}"], 0

    for index, doc in enumerate(docs):
        if doc is None:
            continue
        if not is_workload_manifest(doc):
            skipped += 1
            continue
        kind = doc.get("kind")
        required = REQUIRED if kind != "Kustomization" else ("apiVersion", "kind")
        missing = [key for key in required if key not in doc]
        if missing:
            errors.append(f"{path.name}[doc {index}]: 缺少字段 {missing}")
            continue
        if kind == "Kustomization":
            continue
        name = (doc.get("metadata") or {}).get("name")
        if not name:
            errors.append(f"{path.name}[doc {index}]: metadata.name 为空")
    return errors, skipped


def main(argv: list[str]) -> int:
    target = Path(argv[1]) if len(argv) > 1 else DEFAULT_DIR
    if not target.is_dir():
        print(f"目录不存在: {target}")
        return 2

    # 递归覆盖 base 与 overlays：overlay 里的 kustomization 同样参与校验，
    # 否则多环境改造后新增的 overlay 不会被 CI 发现拼写/缩进问题。
    files = sorted(target.rglob("*.yaml"))
    if not files:
        print(f"未找到 YAML 清单: {target}")
        return 2

    errors: list[str] = []
    skipped = 0
    for path in files:
        file_errors, file_skipped = validate_file(path)
        errors.extend(file_errors)
        skipped += file_skipped

    if errors:
        print("清单校验失败:")
        for err in errors:
            print(f"  - {err}")
        return 1

    suffix = f"，跳过 {skipped} 个非 workload 文档（kind 集群配置）" if skipped else ""
    print(f"OK: {len(files)} 个清单文件通过校验（{target}{suffix}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
