"""节点级扩容：验的是 autoscaler 依赖的那条调度契约，而不是 autoscaler 本身。

kind 没有 cluster-autoscaler，云上的节点池扩缩也只能在云上跑。但 cluster
autoscaler 做到底只有一件事：**让"调度器眼里的可调度容量"从不够变成够**。
所以可以把它拆成两半分别验：

  1. 容量不足时，Pod 必须明确停在 Pending 并给出 `Insufficient cpu`，
     而不是被调度到一个装不下的节点上、或者卡在 ContainerCreating 里；
  2. 容量出现后（这里用 uncordon 一个真实 worker 来等价"新节点 Join"），
     Pending 的 Pod 必须在有限时间内落到新节点上，且副本分散。

没验的是云厂商那半：节点组伸缩组、配额、镜像预热、Join 时延。这部分只能在
真实云账号里跑，代码里能做的准备是让这段脚本成为发布流水线的固定一步。

用法：
    python iacp/scripts/k8s_node_scale.py --json-out ../k8s-evidence/node-scale.json

要求集群至少有 2 个可调度的 worker 节点（kind 多节点集群即可）。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from k8s_verify import ClusterError, check, kubectl, kubectl_json

NS = "node-scale-check"
DEPLOY = "capacity-probe"
# 用节点自带的 pause 镜像，而不是 alpine：这一项验的是"调度器眼里有没有容量"，
# 跟镜像无关；而 alpine 要先 docker pull（Docker Hub 匿名拉取有速率限制，CI 上
# 直接 401/429 挂掉过一次），再 kind load（多架构索引 save 也可能失败）。
# pause 由 kind 节点预置，registry.k8s.io/pause 在 crictl images 里能看到，
# 于是"镜像拿不到"这个变量被彻底移除，Pending 只可能来自容量。
IMAGE = "registry.k8s.io/pause:3.10"

# worker 从"能 get 到"到"Ready 可调度"通常 10~60s（CNI 起得慢就更久）。
# 这是等待上限，不是断言阈值：等到了就立刻往下走。
READY_WAIT = 180


def _cpu_milli(value: str) -> int:
    if not value:
        return 0
    if value.endswith("m"):
        return int(float(value[:-1]))
    return int(float(value) * 1000)


def _apply(manifest: str) -> None:
    proc = subprocess.run(
        ["kubectl", "apply", "-f", "-"],
        input=manifest,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise ClusterError(f"apply 失败: {proc.stderr.strip()[:300]}")


def _workers() -> list[dict[str, Any]]:
    nodes = kubectl_json("get", "nodes").get("items", [])
    result = []
    for node in nodes:
        labels = (node.get("metadata") or {}).get("labels") or {}
        if "node-role.kubernetes.io/control-plane" in labels:
            continue
        conditions = {
            c.get("type"): c.get("status")
            for c in ((node.get("status") or {}).get("conditions") or [])
        }
        if conditions.get("Ready") != "True":
            continue
        result.append(node)
    return result


def _pods() -> list[dict[str, Any]]:
    return kubectl_json("get", "pods", "-n", NS).get("items", [])


def _pending_reason(pod: dict[str, Any]) -> str:
    for condition in ((pod.get("status") or {}).get("conditions") or []):
        if condition.get("type") == "PodScheduled" and condition.get("status") == "False":
            return f"{condition.get('reason')}: {condition.get('message')}"
    return ""


def _node_states() -> list[str]:
    """打印每个节点的 Ready 状态，用于"为什么 worker 是 0 个"这种读数。"""
    states = []
    for node in kubectl_json("get", "nodes").get("items", []):
        conditions = {
            c.get("type"): c.get("status")
            for c in ((node.get("status") or {}).get("conditions") or [])
        }
        states.append(f"{node['metadata']['name']}:Ready={conditions.get('Ready')}")
    return states


def scenario(timeout: int) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    # kind 建完集群 kubectl 立刻就能 get nodes，但 kubelet 此时往往还没 Ready
    # （CNI 还在起）。本地手跑时我先等过这一步，CI 上没有——于是"可调度 worker
    # 0 个"，判定本身没错，是问得太早。这里显式等，并把等待时间写进读数，
    # 否则下次看到的还是"0 个"这种看不出原因的结论。
    ready_deadline = time.time() + min(READY_WAIT, timeout)
    started = time.time()
    workers = _workers()
    while len(workers) < 2 and time.time() < ready_deadline:
        time.sleep(5)
        workers = _workers()
    waited = int(time.time() - started)
    checks.append(
        check(
            "worker_nodes",
            len(workers) >= 2,
            f"可调度 worker {len(workers)} 个: "
            f"{[n['metadata']['name'] for n in workers]}"
            f"（等待 {waited}s）"
            + ("" if len(workers) >= 2 else f"；节点状态 {_node_states()}"),
        )
    )
    if len(workers) < 2:
        return checks

    kubectl("create", "namespace", NS, check=False)
    victim = workers[-1]["metadata"]["name"]
    keeper = workers[0]["metadata"]["name"]
    allocatable = _cpu_milli(
        ((workers[0].get("status") or {}).get("allocatable") or {}).get("cpu", "")
    )
    # 每个 Pod 吃掉单节点 60% 的 CPU：一个节点只放得下一个，第二个必然 Pending，
    # 腾出一个节点后正好各占一个——这就是"加节点 → 调度恢复"的最小复现。
    request = max(100, int(allocatable * 0.6) // 100 * 100)

    manifest = f"""
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {DEPLOY}
  namespace: {NS}
spec:
  replicas: 2
  selector:
    matchLabels: {{app: {DEPLOY}}}
  template:
    metadata:
      labels: {{app: {DEPLOY}}}
    spec:
      terminationGracePeriodSeconds: 0
      containers:
        - name: hold
          image: {IMAGE}
          imagePullPolicy: IfNotPresent
          # 不覆盖 command：pause 镜像的入口就是"永久阻塞"，正好当占位容器；
          # 给它 sleep/3600 反而会因镜像里没有这个二进制而 CrashLoop。
          resources:
            requests:
              cpu: "{request}m"
              memory: "32Mi"
"""

    try:
        kubectl("cordon", victim)
        _apply(manifest)

        # 阶段一：一个节点装不下两个副本 → 一个 Running、一个 Pending(Insufficient cpu)
        deadline = time.time() + timeout
        running = pending = 0
        reason = ""
        while time.time() < deadline:
            pods = _pods()
            running = sum(1 for p in pods if p.get("status", {}).get("phase") == "Running")
            pending_pods = [p for p in pods if p.get("status", {}).get("phase") == "Pending"]
            pending = len(pending_pods)
            reason = _pending_reason(pending_pods[0]) if pending_pods else ""
            if running >= 1 and pending >= 1 and "Insufficient" in reason:
                break
            time.sleep(5)

        checks.append(
            check(
                "capacity_bottleneck",
                running == 1 and pending == 1 and "Insufficient" in reason,
                f"单节点可分配 {allocatable}m，每 Pod 请求 {request}m："
                f"Running={running} Pending={pending}；Pending 原因={reason or '未出现'}",
            )
        )

        # 阶段二：容量出现（等价于 autoscaler 补节点）→ Pending 必须被接住
        started = time.time()
        kubectl("uncordon", victim)
        deadline = time.time() + timeout
        while time.time() < deadline:
            pods = _pods()
            live = [
                p
                for p in pods
                if (p.get("status") or {}).get("phase") in ("Running", "Pending")
            ]
            if len(live) == 2 and all(
                (p.get("status") or {}).get("phase") == "Running" for p in live
            ):
                break
            time.sleep(5)
        elapsed = int(time.time() - started)

        pods = _pods()
        all_running = len(pods) == 2 and all(
            (p.get("status") or {}).get("phase") == "Running" for p in pods
        )
        nodes_used = {(p.get("spec") or {}).get("nodeName") for p in pods}
        checks.append(
            check(
                "reschedule_after_capacity",
                all_running and elapsed <= timeout,
                f"放开 {victim} 后 {elapsed}s 内 {len(pods)} 个副本全部 Running"
                f"（上限 {timeout}s）",
            )
        )
        checks.append(
            check(
                "spread_across_nodes",
                len(nodes_used) == 2,
                f"副本落在节点 {sorted(n for n in nodes_used if n)}"
                f"（应各占一个：单节点装不下两个）",
            )
        )
        checks.append(
            check(
                "no_pod_on_control_plane",
                all((p.get("spec") or {}).get("nodeName") != "" for p in pods)
                and all(
                    (p.get("spec") or {}).get("nodeName") in (keeper, victim) for p in pods
                ),
                f"两个副本只落在 worker 上（{keeper} / {victim}）",
            )
        )
    finally:
        kubectl("delete", "deployment", DEPLOY, "-n", NS, "--ignore-not-found", check=False)
        kubectl("delete", "namespace", NS, "--ignore-not-found", check=False)
        kubectl("uncordon", victim, check=False)
    return checks


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="节点级扩容：容量不足 → 补节点 → 调度恢复")
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv[1:])

    try:
        checks = scenario(args.timeout)
    except ClusterError as exc:
        print(f"[node-scale] 环境不可用: {exc}", file=sys.stderr)
        return 2

    failed = [c for c in checks if not c["ok"]]
    for item in checks:
        print(("[PASS] " if item["ok"] else "[FAIL] ") + item["name"] + " | " + item["detail"])
    print(f"\n{len(checks) - len(failed)}/{len(checks)} 通过")

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(
                {
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "passed": len(checks) - len(failed),
                    "total": len(checks),
                    "ok": not failed,
                    "checks": checks,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
