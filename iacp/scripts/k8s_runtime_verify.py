"""集群运行时验证：三类只在"真集群 + 真负载"下才暴露的行为。

静态校验与 Pod 就绪只能证明"对象存在、进程在跑"，证明不了：

1. **回滚能真的把版本换回去**——`rollout undo` 只是换 ReplicaSet，失败时不会
   自动重试，必须发布后重新读镜像并等滚动完成；
2. **HPA 会随负载扩缩**——需要 metrics-server 提供真实 CPU 指标，而本地
   overlay 把 min/max 钉成 1，从未验证过伸缩；
3. **Kafka 消费链路是通的**——单 broker 建不出 `__consumer_offsets` 时，
   Worker 会永远刷 GroupCoordinatorNotAvailableError，但 Pod 仍是 Ready。

三类场景各自输出断言，结果写入 JSON 作为证据。依赖 kubectl 与集群内的
Kafka 命令行工具，不引入额外客户端库。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from k8s_release import (
    ReleaseError,
    rollback,
    snapshot_deployments,
)
from k8s_verify import ClusterError, check, kubectl, kubectl_json

LOADGEN = "k8s-runtime-loadgen"
KAFKA_POD = "kafka-0"
KAFKA_BIN = "/opt/kafka/bin"


# ── 通用 ────────────────────────────────────────────────────────────


def run(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """执行外部命令并捕获输出；不做退出码断言，由调用方判断。"""
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        input=stdin,
    )


def deployment_revision(namespace: str, name: str) -> int:
    """Deployment 的当前修订号，用来证明回滚确实换过 ReplicaSet。"""
    raw = kubectl(
        "get",
        f"deployment/{name}",
        "-n",
        namespace,
        "-o",
        "jsonpath={.metadata.annotations.deployment\\.kubernetes\\.io/revision}",
        check=False,
    ).stdout
    return int(raw.strip()) if raw.strip().isdigit() else 0


def ready_replicas(namespace: str, name: str) -> tuple[int, int]:
    data = kubectl_json("get", f"deployment/{name}", "-n", namespace)
    desired = data["spec"].get("replicas", 1)
    return data.get("status", {}).get("availableReplicas", 0), desired


def bad_pod_reasons(namespace: str, label: str) -> list[str]:
    """列出工作负载里处于拉取失败/崩溃的 Pod，用于"回滚后干净"的断言。"""
    data = kubectl_json("get", "pods", "-n", namespace, "-l", label)
    reasons: list[str] = []
    for pod in data.get("items", []):
        for status in pod.get("status", {}).get("containerStatuses", []) or []:
            waiting = status.get("state", {}).get("waiting", {})
            reason = waiting.get("reason", "")
            if reason in {"ImagePullBackOff", "ErrImagePull", "CrashLoopBackOff"}:
                reasons.append(f"{pod['metadata']['name']}:{reason}")
    return reasons


# ── 场景 1：发布失败 → 回滚 ─────────────────────────────────────────


def scenario_rollback(namespace: str, timeout: int) -> list[dict[str, Any]]:
    """制造一次真实的失败发布，再走与生产相同的回滚路径。

    用不存在的镜像 tag 让新 ReplicaSet 卡在 ImagePullBackOff：老 Pod 不会
    被替换（单副本 maxUnavailable=25% 取整为 0），服务不中断，但发布确实
    失败了——这正是线上最常见、也最需要回滚的那类事故。
    """
    baseline = snapshot_deployments(namespace)
    target = "iacp-api"
    good_image = baseline.get(target)
    if not good_image:
        return [check("rollback_baseline", False, "没有可用的发布基线")]

    bad_image = re.sub(r":[^/:]+$", ":sha-runtime-verify-missing", good_image)
    revision_before = deployment_revision(namespace, target)

    kubectl("set", "image", f"deployment/{target}", f"api={bad_image}", "-n", namespace)
    proc = run(
        [
            "kubectl",
            "rollout",
            "status",
            f"deployment/{target}",
            "-n",
            namespace,
            "--timeout=120s",
        ]
    )
    failed = proc.returncode != 0
    reasons = bad_pod_reasons(namespace, "app=iacp-api")
    checks = [
        check(
            "broken_release_detected",
            failed and bool(reasons),
            f"rollout status 退出码={proc.returncode}，异常 Pod={reasons or '无'}",
        )
    ]

    result = rollback(namespace, baseline, timeout)
    checks.append(
        check(
            "rollback_images_restored",
            not result["mismatched"],
            f"回滚 {len(result['undone'])} 个 Deployment，"
            f"镜像不一致={result['mismatched'] or '无'}",
        )
    )
    available, desired = ready_replicas(namespace, target)
    checks.append(
        check(
            "rollback_pods_ready",
            available >= desired,
            f"{target}={available}/{desired} 可用",
        )
    )
    revision_after = deployment_revision(namespace, target)
    checks.append(
        check(
            "rollback_changed_revision",
            revision_after > revision_before,
            f"revision {revision_before} → {revision_after}",
        )
    )
    return checks


# ── 场景 2：HPA 随负载扩容 ──────────────────────────────────────────


def _ensure_loadgen(namespace: str, replicas: int, target_url: str) -> None:
    """起一个只打 HTTP 的压测工作负载，用完即删。

    用后端镜像而不是 busybox：kind 节点通常拉不到 Docker Hub（无代理），
    而后端镜像本来就已导入节点，省掉一次必然失败的镜像拉取。
    """
    script = (
        "import threading,urllib.request,time\n"
        "def loop():\n"
        "    while True:\n"
        "        try:\n"
        f"            urllib.request.urlopen({target_url!r}, timeout=5).read()\n"
        "        except Exception:\n"
        "            pass\n"
        "for _ in range(16):\n"
        "    threading.Thread(target=loop, daemon=True).start()\n"
        "time.sleep(3600)\n"
    )
    manifest = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": LOADGEN, "namespace": namespace},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": {"app": LOADGEN}},
            "template": {
                "metadata": {"labels": {"app": LOADGEN}},
                "spec": {
                    "containers": [
                        {
                            "name": "load",
                            "image": "iacp-backend:local",
                            "imagePullPolicy": "IfNotPresent",
                            "command": ["python", "-c", script],
                            "resources": {
                                "requests": {"cpu": "50m", "memory": "64Mi"},
                                "limits": {"cpu": "200m", "memory": "256Mi"},
                            },
                        }
                    ]
                },
            },
        },
    }
    kubectl("apply", "-f", "-", stdin=json.dumps(manifest))
    kubectl(
        "wait",
        "--for=condition=available",
        f"deployment/{LOADGEN}",
        "-n",
        namespace,
        "--timeout=120s",
    )


def scenario_hpa(
    namespace: str,
    target: str,
    timeout: int,
    scaledown_window: int | None = None,
) -> list[dict[str, Any]]:
    """把 HPA 从钉死的 1/1 放开，压 CPU 看扩容，撤压看缩容。

    缩容这一段以前没验：只断言"副本涨上去了"，等于只验了 HPA 的一半。
    缩容窗口不是可选项——它决定压测结束后多久才回收副本，是成本与抖动的
    取舍。这里从 HPA 自己的 `spec.behavior.scaleDown` 读出窗口值并断言
    "实际回收时间不早于该窗口"，改清单就等于改验收标准，两边不会漂。
    """
    top = run(["kubectl", "top", "pods", "-n", namespace, "--no-headers"])
    checks = [
        check(
            "metrics_available",
            top.returncode == 0,
            "kubectl top 可用" if top.returncode == 0 else top.stderr.strip()[:200],
        )
    ]
    if top.returncode != 0:
        return checks

    hpa = kubectl_json("get", "hpa", target, "-n", namespace)
    original = {
        "minReplicas": hpa["spec"].get("minReplicas", 1),
        "maxReplicas": hpa["spec"].get("maxReplicas", 1),
    }
    declared_window = (
        (hpa.get("spec", {}).get("behavior") or {}).get("scaleDown") or {}
    ).get("stabilizationWindowSeconds")
    window = int(scaledown_window if scaledown_window is not None else (declared_window or 300))
    original_replicas = kubectl_json("get", f"deployment/{target}", "-n", namespace)[
        "spec"
    ].get("replicas", 1)
    # 本地 overlay 把 HPA 钉成 1/1（单节点没有扩容余量），验证时临时放开
    kubectl(
        "patch",
        "hpa",
        target,
        "-n",
        namespace,
        "--type=merge",
        "-p",
        '{"spec":{"minReplicas":1,"maxReplicas":3}}',
    )
    try:
        # 从 1 个副本起步：上一轮验证可能把副本留在上限，而 HPA 缩容有 5 分钟
        # 稳定窗口，不先归位就会把"上一轮的 3 副本"误读成"这次扩起来了"。
        kubectl("scale", f"deployment/{target}", "-n", namespace, "--replicas=1")
        deadline = time.time() + 180
        baseline = 0
        while time.time() < deadline:
            baseline = kubectl_json("get", "hpa", target, "-n", namespace)
            baseline = baseline.get("status", {}).get("currentReplicas", 0)
            if baseline == 1:
                break
            time.sleep(5)

        _ensure_loadgen(namespace, replicas=6, target_url="http://iacp-api:8000/health")
        deadline = time.time() + timeout
        peak = 0
        peak_util = 0
        observed: dict[str, Any] = {}
        while time.time() < deadline:
            data = kubectl_json("get", "hpa", target, "-n", namespace)
            observed = data.get("status", {})
            current = observed.get("currentReplicas", 0)
            peak = max(peak, current)
            for metric in observed.get("currentMetrics", []) or []:
                utilization = (
                    metric.get("resource", {}).get("current", {}).get("averageUtilization")
                )
                if isinstance(utilization, int):
                    peak_util = max(peak_util, utilization)
            if current >= 2 and peak_util >= 70:
                break
            time.sleep(10)
        conditions = {
            c.get("type"): c.get("status")
            for c in observed.get("conditions", []) or []
        }
        checks.append(
            check(
                "hpa_scale_out",
                peak >= 2 and peak_util >= 70,
                f"起始副本 {baseline}，峰值副本 {peak}，观测到的最高 CPU 利用率 "
                f"{peak_util}%（目标 70%），当前指标={observed.get('currentMetrics')}，"
                f"条件={conditions}",
            )
        )
        checks.append(
            check(
                "hpa_scaling_active",
                conditions.get("ScalingActive") == "True",
                f"ScalingActive={conditions.get('ScalingActive')}",
            )
        )
        checks.append(
            check(
                "hpa_scaledown_window_declared",
                isinstance(declared_window, int) and declared_window > 0,
                f"HPA spec.behavior.scaleDown.stabilizationWindowSeconds="
                f"{declared_window}（本次等待按 {window}s 执行）",
            )
        )

        # ── 缩容：撤压后必须等满稳定窗口才回收，早于窗口就是配置没生效 ──
        run(["kubectl", "delete", "deployment", LOADGEN, "-n", namespace, "--ignore-not-found"])
        started = time.time()
        final = peak
        deadline = started + window + 240  # 窗口 + 至少一轮策略周期
        while time.time() < deadline:
            data = kubectl_json("get", f"deployment/{target}", "-n", namespace)
            final = int(data.get("spec", {}).get("replicas") or 0)
            if final <= 1:
                break
            time.sleep(10)
        elapsed = int(time.time() - started)
        checks.append(
            check(
                "hpa_scale_down",
                final <= 1 and elapsed >= window * 0.8,
                f"{peak} → {final} 副本，撤压后 {elapsed}s 回收（稳定窗口 {window}s，"
                f"理论最早 {window}s，留 20% 采样余量）",
            )
        )
    finally:
        run(["kubectl", "delete", "deployment", LOADGEN, "-n", namespace, "--ignore-not-found"])
        kubectl(
            "patch",
            "hpa",
            target,
            "-n",
            namespace,
            "--type=merge",
            "-p",
            json.dumps({"spec": original}),
        )
        kubectl(
            "scale",
            f"deployment/{target}",
            "-n",
            namespace,
            f"--replicas={original_replicas}",
            check=False,
        )
    return checks


# ── 场景 3：Kafka 积压消费与重平衡 ──────────────────────────────────


def _kafka_exec(
    args: list[str], stdin: str | None = None, pod: str | None = None
) -> subprocess.CompletedProcess[str]:
    """在某个 broker Pod 里执行 Kafka 命令行。

    ``pod`` 可指定：做故障切换时不能借用被删掉的那个 broker 当跳板，
    否则杀 broker 的瞬间命令行工具也跟着消失，断言会变成"连不上"而不是"降级可用"。
    """
    return run(
        [
            "kubectl",
            "exec",
            "-i",
            "-n",
            _NS,
            pod or KAFKA_POD,
            "--",
            f"{KAFKA_BIN}/{args[0]}",
            *args[1:],
        ],
        stdin=stdin,
    )


def _ensure_topic(topic: str) -> subprocess.CompletedProcess[str]:
    # 副本数跟着 broker 数量走：三副本集群上建 RF=1 的主题，等于把后面要验证
    # 的容错能力提前关掉了（写进去只有一份，杀 broker 也看不出差别）。
    replication = min(3, max(1, len(_brokers()))) if _brokers() else 1
    return _kafka_exec(
        [
            "kafka-topics.sh",
            "--bootstrap-server",
            "localhost:9092",
            "--create",
            "--if-not-exists",
            "--topic",
            topic,
            "--partitions",
            "3",
            "--replication-factor",
            str(replication),
        ]
    )


def _produce(
    topic: str,
    count: int,
    prefix: str,
    acks: str | None = None,
    pod: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """灌消息：内容只需是合法信封，消费端解析失败也会提交位点，LAG 照样归零。

    ``acks="all"`` 用于多副本场景：只写 leader（默认 acks=1）时，broker 挂掉
    会丢消息，但生产者照样返回成功，"降级仍可写"就成了假结论。
    """
    lines = []
    for i in range(count):
        envelope = {
            "event_id": f"evt_{prefix}_{i}",
            "event_type": "execution.requested",
            "event_version": 1,
            "aggregate_type": "task",
            "aggregate_id": f"runtime-verify-{prefix}-{i}",
            "partition_key": f"runtime-verify-{i % 3}",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "payload": {"task_id": f"runtime-verify-{prefix}-{i}", "probe": True},
        }
        lines.append(json.dumps(envelope, ensure_ascii=False))
    extra: list[str] = []
    if acks:
        extra = ["--producer-property", f"acks={acks}"]
    return _kafka_exec(
        [
            "kafka-console-producer.sh",
            "--bootstrap-server",
            "localhost:9092",
            "--topic",
            topic,
            *extra,
        ],
        stdin="\n".join(lines) + "\n",
        pod=pod,
    )


def _describe_group(group: str, topic: str) -> tuple[int, list[str], str]:
    """返回指定主题的（总 LAG，成员列表，原始输出）。

    三个坑：
    1. ``--describe`` 只列出**有提交过位点**的分区。全新集群里目标主题一行都
       没有时，按 0 求和会得出"没有积压"的错误结论——此时返回 -1 明确表示
       "未知"，让调用方继续等；
    2. 同一个消费组会同时订阅多个主题（knowledge / notification 共用组名），
       必须按主题过滤，否则别人的位点会污染本主题的 LAG；
    3. 未提交位点的分区 CURRENT-OFFSET 是 ``-``，这时整段 LOG-END-OFFSET 都
       算积压。
    """
    proc = _kafka_exec(
        [
            "kafka-consumer-groups.sh",
            "--bootstrap-server",
            "localhost:9092",
            "--describe",
            "--group",
            group,
        ]
    )
    if proc.returncode != 0:
        return -1, [], proc.stderr.strip()[:300]
    total_lag = 0
    rows = 0
    members: list[str] = []
    for line in proc.stdout.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 6:
            continue
        if cols[1] != topic:
            continue
        rows += 1
        current, log_end, lag = cols[3], cols[4], cols[5]
        try:
            if current == "-":
                total_lag += int(log_end)
            else:
                total_lag += int(lag)
        except (ValueError, IndexError):
            continue
        if len(cols) >= 7 and cols[6] not in {"-", ""}:
            members.append(cols[6])
    if rows == 0:
        return -1, [], proc.stdout
    return total_lag, sorted(set(members)), proc.stdout


def _wait_lag(
    group: str, topic: str, predicate, timeout: int, interval: int = 5
) -> tuple[int, int]:
    """轮询 LAG，直到 predicate(lag) 成立；返回（最后 LAG，峰值 LAG）。"""
    deadline = time.time() + timeout
    last = -1
    peak = 0
    while time.time() < deadline:
        last, _, _ = _describe_group(group, topic)
        peak = max(peak, last)
        if predicate(last):
            break
        time.sleep(interval)
    return last, peak


def _wait_members(group: str, topic: str, timeout: int, interval: int = 5) -> list[str]:
    """等消费组出现成员；组不存在或没有活跃成员时返回空列表。

    组存在但没成员时 `--describe` 只打印一句 "has no active members"，
    行数为零 —— 所以不能拿它当"已入组"的证据。
    """
    deadline = time.time() + timeout
    members: list[str] = []
    while time.time() < deadline:
        _, members, _ = _describe_group(group, topic)
        if any(m.startswith("pro-worker") for m in members):
            break
        time.sleep(interval)
    return members


def _patch_hpa(namespace: str, name: str, min_replicas: int, max_replicas: int) -> None:
    kubectl(
        "patch",
        "hpa",
        name,
        "-n",
        namespace,
        "--type=merge",
        "-p",
        json.dumps(
            {"spec": {"minReplicas": min_replicas, "maxReplicas": max_replicas}}
        ),
        check=False,
    )


def scenario_kafka(namespace: str, topic: str, group: str, timeout: int) -> list[dict[str, Any]]:
    """真实制造积压再消费，然后杀消费 Pod 触发重平衡，再灌一批确认仍能消费。

    关键在"先停消费者再灌"：一边灌一边消费的话 LAG 峰值永远是 0，断言只能
    证明命令跑通了，证明不了消息真的走了 Kafka。
    """
    checks: list[dict[str, Any]] = []
    created = _ensure_topic(topic)
    checks.append(
        check("kafka_topic_ready", created.returncode == 0, created.stdout.strip()[:200])
    )

    # 先等消费者真正入组，再灌种子。`apply -k` 时中间件与 Worker 同时拉起，
    # Worker 可能还在退避重连；组不存在时无法区分"没入组"和"已消费完"，
    # 断言就会退化成测 LAG 是否等于 -1。
    members = _wait_members(group, topic, min(timeout, 240))
    checks.append(
        check(
            "kafka_group_joined",
            any(m.startswith("pro-worker") for m in members),
            f"消费组成员={members or '无'}",
        )
    )
    if not members:
        return checks

    # 种子消息确保这个主题上已经有位点，后面造的积压才有参照
    _produce(topic, 1, "seed")
    lag_seed, _ = _wait_lag(group, topic, lambda v: v == 0, min(timeout, 120))
    checks.append(
        check("kafka_seed_consumed", lag_seed == 0, f"种子消息后 LAG={lag_seed}")
    )
    if lag_seed != 0:
        return checks

    # 停消费者：HPA 会把它拉回来，先钉住 HPA 再缩到 0
    try:
        hpa = kubectl_json("get", "hpa", "pro-worker", "-n", namespace)
    except ClusterError:
        hpa = {}
    original = None
    if hpa.get("spec"):
        original = {
            "minReplicas": hpa["spec"].get("minReplicas", 1),
            "maxReplicas": hpa["spec"].get("maxReplicas", 1),
        }
        _patch_hpa(namespace, "pro-worker", 0, 1)
    try:
        kubectl("scale", "deployment/pro-worker", "-n", namespace, "--replicas=0")
        run(
            [
                "kubectl",
                "wait",
                "--for=delete",
                "pod",
                "-l",
                "app=pro-worker",
                "-n",
                namespace,
                "--timeout=120s",
            ]
        )

        produced = _produce(topic, 300, "backlog")
        checks.append(
            check("kafka_produced", produced.returncode == 0, produced.stderr.strip()[:200])
        )
        backlog, _ = _wait_lag(group, topic, lambda v: v >= 280, 60, interval=3)
        checks.append(
            check(
                "kafka_backlog_formed",
                backlog >= 280,
                f"消费者停机后灌入 300 条，观测 LAG={backlog}",
            )
        )

        kubectl("scale", "deployment/pro-worker", "-n", namespace, "--replicas=1")
        run(
            [
                "kubectl",
                "wait",
                "--for=condition=ready",
                "pod",
                "-l",
                "app=pro-worker",
                "-n",
                namespace,
                "--timeout=180s",
            ]
        )
        drained, _ = _wait_lag(group, topic, lambda v: v == 0, timeout)
        checks.append(
            check(
                "kafka_backlog_drained",
                drained == 0,
                f"消费者恢复后 LAG 归零，最终 LAG={drained}",
            )
        )

        # 重平衡：再杀掉消费 Pod，新 Pod 入组后成员 ID 必然变化
        members_before = _describe_group(group, topic)[1]
        deleted = run(
            [
                "kubectl",
                "delete",
                "pod",
                "-l",
                "app=pro-worker",
                "-n",
                namespace,
                "--wait=false",
            ]
        )
        checks.append(
            check(
                "kafka_consumer_restarted",
                deleted.returncode == 0,
                deleted.stderr.strip()[:200],
            )
        )
        run(
            [
                "kubectl",
                "wait",
                "--for=condition=ready",
                "pod",
                "-l",
                "app=pro-worker",
                "-n",
                namespace,
                "--timeout=180s",
            ]
        )
        deadline = time.time() + 180
        members_after: list[str] = []
        while time.time() < deadline:
            _, members_after, _ = _describe_group(group, topic)
            if members_after and members_after != members_before:
                break
            time.sleep(5)
        checks.append(
            check(
                "kafka_rebalanced",
                bool(members_after) and members_after != members_before,
                f"成员 {members_before} → {members_after}",
            )
        )

        # 重平衡后再灌一批：成员入组不等于能消费，LAG 归零才算
        _produce(topic, 120, "after-rebalance")
        final_lag, _ = _wait_lag(group, topic, lambda v: v == 0, timeout)
        checks.append(
            check(
                "kafka_consumes_after_rebalance",
                final_lag == 0,
                f"重平衡后灌入 120 条，最终 LAG={final_lag}",
            )
        )
    finally:
        kubectl("scale", "deployment/pro-worker", "-n", namespace, "--replicas=1", check=False)
        if original:
            _patch_hpa(
                namespace,
                "pro-worker",
                original["minReplicas"],
                original["maxReplicas"],
            )
    return checks


# ── 场景 4：多副本与 broker 故障切换 ────────────────────────────────


def _brokers() -> list[int]:
    """当前注册到集群的 broker id 列表。"""
    proc = _kafka_exec(
        ["kafka-broker-api-versions.sh", "--bootstrap-server", "localhost:9092"]
    )
    ids = {int(m) for m in re.findall(r"\(id: (\d+)", proc.stdout)}
    return sorted(ids)


def _field(line: str, name: str) -> str:
    match = re.search(rf"{name}: ([^\s\t]+)", line)
    return match.group(1) if match else ""


def _describe_topic(topic: str, pod: str | None = None) -> list[dict[str, Any]]:
    """解析 `kafka-topics --describe`：每个分区一条（leader、副本、ISR）。"""
    proc = _kafka_exec(
        [
            "kafka-topics.sh",
            "--bootstrap-server",
            "localhost:9092",
            "--describe",
            "--topic",
            topic,
        ],
        pod=pod,
    )
    rows: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        if "Partition:" not in line:
            continue
        partition = _field(line, "Partition")
        if not partition.isdigit():
            continue
        replicas = _field(line, "Replicas").split(",")
        isr = _field(line, "Isr").split(",")
        leader = _field(line, "Leader")
        rows.append(
            {
                "partition": int(partition),
                "leader": int(leader) if leader.lstrip("-").isdigit() else -1,
                "replicas": [int(x) for x in replicas if x.lstrip("-").isdigit()],
                "isr": [int(x) for x in isr if x.lstrip("-").isdigit()],
            }
        )
    return sorted(rows, key=lambda r: r["partition"])


def _consume(
    topic: str, count: int, timeout_ms: int = 30000, pod: str | None = None
) -> int:
    """从头读消息，返回读到的条数。"""
    proc = _kafka_exec(
        [
            "kafka-console-consumer.sh",
            "--bootstrap-server",
            "localhost:9092",
            "--topic",
            topic,
            "--from-beginning",
            "--max-messages",
            str(count),
            "--timeout-ms",
            str(timeout_ms),
        ],
        pod=pod,
    )
    return len([line for line in proc.stdout.splitlines() if line.strip()])


def _under_replicated(pod: str | None = None) -> list[str]:
    proc = _kafka_exec(
        [
            "kafka-topics.sh",
            "--bootstrap-server",
            "localhost:9092",
            "--describe",
            "--under-replicated-partitions",
        ],
        pod=pod,
    )
    return [line.strip() for line in proc.stdout.splitlines() if "Partition:" in line]


def scenario_kafka_ha(namespace: str, topic: str, timeout: int) -> list[dict[str, Any]]:
    """杀一个 broker：断言 leader 迁移、降级仍可读写、恢复后 ISR 归位。

    这个场景证明的是"三副本真的在同步"，而不是"清单里写了 replicas: 3"：
    副本没同步时 ISR 会一直小于 3，杀 broker 后分区直接不可用；副本同步了但
    NetworkPolicy 没放行 9093，三个 broker 会一起选不出 leader，Pod 却都是 Ready。
    """
    checks: list[dict[str, Any]] = []
    brokers = _brokers()
    checks.append(
        check("kafka_three_brokers", len(brokers) == 3, f"已注册 broker id={brokers}")
    )
    if len(brokers) != 3:
        return checks

    # 每次从干净主题开始：残留消息会让"读回多少条"这个断言失去意义
    _kafka_exec(
        ["kafka-topics.sh", "--bootstrap-server", "localhost:9092", "--delete", "--topic", topic]
    )
    deadline = time.time() + 60
    while time.time() < deadline and _describe_topic(topic):
        time.sleep(3)
    created = _kafka_exec(
        [
            "kafka-topics.sh",
            "--bootstrap-server",
            "localhost:9092",
            "--create",
            "--topic",
            topic,
            "--partitions",
            "3",
            "--replication-factor",
            "3",
        ]
    )
    checks.append(
        check(
            "kafka_topic_rf3_created",
            created.returncode == 0,
            (created.stdout or created.stderr).strip()[:200],
        )
    )

    deadline = time.time() + timeout
    rows: list[dict[str, Any]] = []
    while time.time() < deadline:
        rows = _describe_topic(topic)
        if rows and all(len(r["isr"]) == 3 for r in rows):
            break
        time.sleep(5)
    checks.append(
        check(
            "kafka_isr_full",
            bool(rows) and all(len(r["isr"]) == 3 for r in rows),
            "; ".join(
                f"p{r['partition']} leader={r['leader']} replicas={r['replicas']} isr={r['isr']}"
                for r in rows
            )
            or "主题没有分区信息",
        )
    )
    if not rows or not all(len(r["isr"]) == 3 for r in rows):
        return checks

    # 挑一个真的在带分区的 broker：删掉 leader 才能观察到选主
    victim = rows[0]["leader"]
    led_before = {r["partition"] for r in rows if r["leader"] == victim}
    checks.append(
        check(
            "kafka_victim_has_leadership",
            bool(led_before),
            f"选中 broker {victim}，它负责分区 {sorted(led_before)}",
        )
    )
    if not led_before:
        return checks

    # 后续所有命令行都从"不会被删的 broker"上跑：借被删的那个当跳板时，
    # exec 会随着 Pod 消失而失败，看起来像"集群不可用"，其实是测量方式错了。
    runner = next((f"kafka-{b}" for b in brokers if b != victim), f"kafka-{victim}")

    deleted = run(["kubectl", "delete", "pod", f"kafka-{victim}", "-n", namespace])
    checks.append(
        check(
            "kafka_broker_killed",
            deleted.returncode == 0,
            f"删除 kafka-{victim}: {(deleted.stdout or deleted.stderr).strip()[:160]}",
        )
    )

    deadline = time.time() + timeout
    after: list[dict[str, Any]] = []
    while time.time() < deadline:
        after = _describe_topic(topic, pod=runner)
        by_partition = {r["partition"]: r for r in after}
        if all(
            by_partition.get(p) and by_partition[p]["leader"] != victim for p in led_before
        ):
            break
        time.sleep(5)
    by_partition = {r["partition"]: r for r in after}
    migrated = {
        p: by_partition[p]["leader"] for p in led_before if p in by_partition
    }
    checks.append(
        check(
            "kafka_leader_failover",
            bool(migrated) and all(v != victim for v in migrated.values()),
            f"broker {victim} 挂掉后，原分区 {sorted(led_before)} 的新 leader={migrated}",
        )
    )

    # acks=all + min.insync.replicas=2：只剩 2 个副本时写入仍然成功，如果副本
    # 压根没同步（ISR<2），这一步会失败——这正是"三副本形同虚设"的表现。
    produced = _produce(topic, 120, "ha", acks="all", pod=runner)
    checks.append(
        check(
            "kafka_writes_with_broker_down",
            produced.returncode == 0,
            f"acks=all 写入 120 条: {(produced.stdout or produced.stderr).strip()[:160] or '成功'}",
        )
    )
    got = _consume(topic, 120, timeout_ms=60000, pod=runner)
    checks.append(
        check(
            "kafka_reads_with_broker_down",
            got >= 120,
            f"降级期间从最早位点读回 {got}/120 条",
        )
    )

    recovered = run(
        [
            "kubectl",
            "wait",
            "--for=condition=ready",
            f"pod/kafka-{victim}",
            "-n",
            namespace,
            f"--timeout={timeout}s",
        ]
    )
    checks.append(
        check(
            "kafka_broker_recovered",
            recovered.returncode == 0,
            f"kafka-{victim} 重新 Ready: {(recovered.stdout or recovered.stderr).strip()[:160]}",
        )
    )

    deadline = time.time() + timeout
    restored: list[dict[str, Any]] = []
    while time.time() < deadline:
        restored = _describe_topic(topic, pod=runner)
        if restored and all(len(r["isr"]) == 3 for r in restored):
            break
        time.sleep(5)
    checks.append(
        check(
            "kafka_isr_restored",
            bool(restored) and all(len(r["isr"]) == 3 for r in restored),
            "; ".join(f"p{r['partition']} isr={r['isr']}" for r in restored)
            or "主题没有分区信息",
        )
    )
    under = _under_replicated(pod=runner)
    checks.append(
        check(
            "kafka_no_under_replicated",
            not under,
            f"欠副本分区 {len(under)} 个" + (f": {under[:3]}" if under else ""),
        )
    )
    return checks


_NS = "iacp"


def scenario_orchestrator(namespace: str, timeout: int) -> list[dict[str, Any]]:
    """在真集群里跑一次完整派发：建用户→建意图→建 pro 任务→派单→回写。

    此前「调用链是否真实」的所有证据都停在 Agent 入口：直接 POST /task 或
    在容器里调 _maybe_crewai_document。数据库里 intents/messages 都是空的，
    编排器本身从没派过单。这个场景补的就是它。

    与别的场景不同，这里把探针脚本经 stdin 塞进 API Pod 执行：探针需要 import
    后端自己的 JWT/DB 模块才能按平台规则签令牌，这些东西不该复制到验证脚本里。
    """
    root = Path(__file__).resolve().parent
    fixture = root.parent / "deploy" / "k8s" / "test" / "mock-llm.yaml"
    probe = root / "orchestrator_e2e_probe.py"
    checks: list[dict[str, Any]] = []

    applied = run(["kubectl", "apply", "-f", str(fixture)])
    checks.append(
        check(
            "orchestrator.fixture_applied",
            applied.returncode == 0,
            (applied.stdout or applied.stderr).strip()[:200],
        )
    )
    if applied.returncode != 0:
        return checks

    ready = run(
        [
            "kubectl", "rollout", "status", "deployment/mock-llm",
            "-n", namespace, "--timeout=120s",
        ]
    )
    checks.append(
        check(
            "orchestrator.fixture_ready",
            ready.returncode == 0,
            (ready.stdout or ready.stderr).strip()[-160:],
        )
    )
    if ready.returncode != 0:
        return checks

    pod = kubectl(
        "get", "pod", "-n", namespace, "-l", "app=iacp-api",
        "-o", "jsonpath={.items[0].metadata.name}",
    ).stdout.strip()
    checks.append(check("orchestrator.api_pod_found", bool(pod), pod or "未找到 API Pod"))
    if not pod:
        return checks

    executed = run(
        [
            "kubectl", "exec", "-i", "-n", namespace, pod, "--",
            "env", f"PROBE_WAIT_SECONDS={timeout}",
            f"PROBE_AGENT_WAIT_SECONDS={max(180, timeout // 2)}", "python", "-",
        ],
        stdin=probe.read_text(encoding="utf-8"),
    )
    output = executed.stdout
    try:
        payload = json.loads(output[output.index("{") :])
    except (ValueError, json.JSONDecodeError) as exc:
        checks.append(
            check(
                "orchestrator.probe_report",
                False,
                f"解析探针输出失败: {exc}; rc={executed.returncode} "
                f"stderr={(executed.stderr or '')[-200:]}",
            )
        )
        return checks

    for item in payload.get("checks", []):
        checks.append(
            check(
                f"orchestrator.{item['name']}",
                item.get("ok", False),
                str(item.get("detail", ""))[:500],
            )
        )
    checks.append(
        check(
            "orchestrator.probe_exit",
            executed.returncode == 0 and bool(payload.get("ok")),
            f"rc={executed.returncode} ok={payload.get('ok')} "
            f"passed={payload.get('passed')}/{payload.get('total')}",
        )
    )
    # 证据里要能回链到具体任务/消息，光看 PASS 无法复查。
    checks.append(
        check(
            "orchestrator.state",
            True,
            json.dumps(payload.get("state", {}), ensure_ascii=False)[:800],
        )
    )
    return checks


def main(argv: list[str]) -> int:
    global _NS
    parser = argparse.ArgumentParser(description="集群运行时验证")
    parser.add_argument(
        "scenario",
        choices=["rollback", "hpa", "kafka", "kafka-ha", "orchestrator", "all"],
    )
    parser.add_argument("--namespace", default="iacp")
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--hpa-target", default="iacp-api")
    parser.add_argument(
        "--hpa-scaledown-window",
        type=int,
        default=None,
        help="缩容等待窗口（秒）；默认读 HPA spec.behavior.scaleDown，仅排障时可缩短",
    )
    parser.add_argument("--kafka-topic", default="iacp.execution.requested")
    parser.add_argument("--kafka-group", default="iacp-pro")
    parser.add_argument("--kafka-ha-topic", default="iacp.ha.check")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv[1:])
    _NS = args.namespace

    checks: list[dict[str, Any]] = []
    try:
        if args.scenario in {"rollback", "all"}:
            checks.extend(scenario_rollback(args.namespace, args.timeout))
        if args.scenario in {"hpa", "all"}:
            checks.extend(
                scenario_hpa(
                    args.namespace,
                    args.hpa_target,
                    args.timeout,
                    scaledown_window=args.hpa_scaledown_window,
                )
            )
        if args.scenario in {"kafka", "all"}:
            checks.extend(
                scenario_kafka(
                    args.namespace, args.kafka_topic, args.kafka_group, args.timeout
                )
            )
        if args.scenario in {"kafka-ha", "all"}:
            checks.extend(
                scenario_kafka_ha(args.namespace, args.kafka_ha_topic, args.timeout)
            )
        if args.scenario in {"orchestrator", "all"}:
            checks.extend(scenario_orchestrator(args.namespace, args.timeout))
    except (ClusterError, ReleaseError) as exc:
        print(f"验证中断: {exc}")
        return 2

    failed = [c for c in checks if not c["ok"]]
    for item in checks:
        mark = "PASS" if item["ok"] else "FAIL"
        print(f"[{mark}] {item['name']}: {item['detail']}")

    evidence = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "namespace": args.namespace,
        "scenario": args.scenario,
        "passed": len(checks) - len(failed),
        "failed": len(failed),
        "checks": checks,
    }
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"证据已写入: {out}")

    if failed:
        print(f"\n{len(failed)} 项断言失败")
        return 1
    print(f"\n全部 {len(checks)} 项断言通过")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
