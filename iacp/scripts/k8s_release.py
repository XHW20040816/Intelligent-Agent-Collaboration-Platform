"""Kubernetes 发布与回滚：把流水线里的动作固化成可复用脚本。

为什么要把这些步骤从 workflow 里搬出来：部署与回滚如果只存在于 YAML 的
``run:`` 块里，本地和 any CI 都无法复用同一份逻辑，"回滚"就只能靠读代码
推演。抽成脚本后，``deploy-k8s.yml`` 与 kind 上的回归验证跑的是同一份实现，
回滚路径才有真实执行记录，而不是静态断言。

只依赖 kubectl（内置 kustomize），不引入 kubernetes Python 客户端。
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


class ReleaseError(RuntimeError):
    """发布/回滚过程中的不可恢复错误。"""


def kubectl(*args: str, check: bool = True, stdin: str | None = None) -> str:
    """执行 kubectl 并返回 stdout；check=False 时由调用方判断退出码。"""
    proc = subprocess.run(
        ["kubectl", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        input=stdin,
    )
    if check and proc.returncode != 0:
        raise ReleaseError(f"kubectl {' '.join(args)} 失败: {proc.stderr.strip()}")
    return proc.stdout


def snapshot_deployments(namespace: str) -> dict[str, str]:
    """记录发布前的 Deployment → 镜像，作为回滚基线与事后核对依据。

    只记录 Deployment：StatefulSet（中间件）不参与应用发布，回滚它们会把
    有状态数据一起带回去，不是这套发布流程该做的事。
    """
    raw = kubectl(
        "get",
        "deploy",
        "-n",
        namespace,
        "-o",
        "jsonpath={range .items[*]}{.metadata.name}{\"\\t\"}"
        "{.spec.template.spec.containers[0].image}{\"\\n\"}{end}",
        check=False,
    )
    result: dict[str, str] = {}
    for line in raw.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[0].strip():
            result[parts[0].strip()] = parts[1].strip()
    return result


def current_images(namespace: str) -> dict[str, str]:
    """当前各 Deployment 实际运行的镜像（含 rollout undo 之后的结果）。"""
    raw = kubectl(
        "get",
        "deploy",
        "-n",
        namespace,
        "-o",
        "jsonpath={range .items[*]}{.metadata.name}{\"\\t\"}"
        "{.spec.template.spec.containers[0].image}{\"\\n\"}{end}",
    )
    images: dict[str, str] = {}
    for line in raw.splitlines():
        parts = line.split("\t")
        if len(parts) == 2:
            images[parts[0].strip()] = parts[1].strip()
    return images


def wait_rollout(namespace: str, names: list[str] | None, timeout: int) -> None:
    """等待 Deployment 滚动完成；任一失败即抛出。"""
    if not names:
        return
    deadline = time.time() + timeout
    pending = set(names)
    last_error = ""
    while pending and time.time() < deadline:
        for name in list(pending):
            proc = subprocess.run(
                [
                    "kubectl",
                    "rollout",
                    "status",
                    f"deployment/{name}",
                    "-n",
                    namespace,
                    "--timeout=5s",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode == 0:
                pending.discard(name)
            else:
                last_error = proc.stdout.strip() or proc.stderr.strip()
        if pending:
            time.sleep(5)
    if pending:
        raise ReleaseError(
            f"滚动发布未完成: {', '.join(sorted(pending))}（最后状态: {last_error}）"
        )


def deploy(namespace: str, overlay: str, timeout: int = 600) -> dict[str, Any]:
    """发布：记录基线 → 删除不可变 Job → apply → 等迁移 → 等滚动完成。

    Job 必须先删：同名 Job 带新镜像 apply 会被 API Server 拒绝（spec 不可变），
    这是每次发布都要处理的实际问题，不在清单里解决而在这里做。
    """
    baseline = snapshot_deployments(namespace)
    kubectl("delete", "job", "iacp-migrate", "-n", namespace, "--ignore-not-found")
    kubectl("apply", "-k", overlay)
    kubectl(
        "wait",
        "--for=condition=complete",
        "job/iacp-migrate",
        "-n",
        namespace,
        f"--timeout={timeout}s",
    )
    wait_rollout(namespace, list(baseline) or None, timeout)
    return {
        "baseline": baseline,
        "images": current_images(namespace),
        "namespace": namespace,
        "overlay": overlay,
    }


def rollback(namespace: str, baseline: dict[str, str], timeout: int = 300) -> dict[str, Any]:
    """回滚到基线镜像：逐个 Deployment undo，然后核对镜像真的回去了。

    ``rollout undo`` 只是把 ReplicaSet 换回去，失败时不会自己重试，因此必须
    在回滚后重新读取镜像并等待滚动完成——否则"发了回滚命令"会被误当成
    "回滚成功"。
    """
    undone: list[str] = []
    failed: list[str] = []
    drifted = current_images(namespace)
    # 只对镜像真的变过的 Deployment 执行 undo。对没变更的负载 undo 会把上一次
    # 正常发布也一起退掉（历史里有 2 个以上 ReplicaSet 就会中招）。
    targets = [name for name, image in baseline.items() if drifted.get(name) != image]
    for name in targets:
        proc = subprocess.run(
            ["kubectl", "rollout", "undo", f"deployment/{name}", "-n", namespace],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0:
            undone.append(name)
        else:
            # 只有一个版本时 undo 会报 "no rollout history"，属于预期
            failed.append(f"{name}: {proc.stderr.strip()[:120]}")
    wait_rollout(namespace, undone, timeout)
    actual = current_images(namespace)
    mismatched = {
        name: {"expected": image, "actual": actual.get(name)}
        for name, image in baseline.items()
        if actual.get(name) != image
    }
    return {
        "undone": undone,
        "skipped": failed,
        "mismatched": mismatched,
        "images": actual,
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Kubernetes 发布与回滚")
    parser.add_argument("action", choices=["deploy", "rollback", "snapshot"])
    parser.add_argument("--namespace", default="iacp")
    parser.add_argument("--overlay", default="deploy/k8s/overlays/prod")
    parser.add_argument("--baseline", default="", help="回滚基线 JSON 文件")
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--json-out", default="", help="把结果写到该 JSON 文件")
    parser.add_argument(
        "--baseline-out",
        default="",
        help="只把发布前镜像快照写到该文件，供回滚步骤复用",
    )
    args = parser.parse_args(argv[1:])

    if not shutil.which("kubectl"):
        print("未找到 kubectl")
        return 2

    try:
        if args.action == "deploy":
            result: dict[str, Any] = deploy(args.namespace, args.overlay, args.timeout)
        elif args.action == "snapshot":
            result = {"baseline": snapshot_deployments(args.namespace)}
        else:
            if not args.baseline:
                print("回滚需要 --baseline", file=sys.stderr)
                return 2
            baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
            result = rollback(args.namespace, baseline["baseline"], args.timeout)
            if result["mismatched"]:
                print(f"回滚后镜像与基线不一致: {result['mismatched']}", file=sys.stderr)
                return 1
    except ReleaseError as exc:
        print(f"发布失败: {exc}", file=sys.stderr)
        return 1

    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    if args.baseline_out and "baseline" in result:
        snap = Path(args.baseline_out)
        snap.parent.mkdir(parents=True, exist_ok=True)
        snap.write_text(
            json.dumps({"baseline": result["baseline"]}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"回滚基线已写入: {snap}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
