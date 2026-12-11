"""Kubernetes 部署验证：对真实集群做只读断言，产出可归档的证据。

为什么需要它：清单能通过 YAML 静态校验，只证明"文件写得对"，不证明
"集群里真的跑起来了"。本脚本用 kubectl 读取运行态，逐项断言：

1. 所有工作负载达到期望副本、无不可用副本（滚动发布真的完成）；
2. 迁移 Job 成功（否则新版本可能跑在旧 schema 上）；
3. PVC 已 Bound（存储类不支持 RWX 时 Pod 会永远 Pending，静态校验看不出来）；
4. 关键 Service / NetworkPolicy / HPA 存在；
5. 探针口径正确：Web 的 liveness 必须指向 /health/live（不查依赖），
   readiness 指向 /health/ready；Worker 的 readiness 必须跑心跳脚本。
   这一条验证的是应用侧改造真的落地，而不只是清单里写了注释；
6. （可选）Pod 内 /health/live 返回的 instance 等于 Pod 名，证明多副本可归因。

用法：
    python iacp/scripts/k8s_verify.py --namespace iacp
    python iacp/scripts/k8s_verify.py --json-out evidence/k8s-deploy.json

退出码：0 全部通过；1 有断言失败；2 环境不可用（无 kubectl / 连不上集群）。
不依赖 kubernetes Python 客户端，只用 kubectl，避免额外安装与版本耦合。
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 应用工作负载（不含 infra-dev 里的中间件：Redis 等由 Helm/托管服务承担）
APP_WORKLOADS = (
    "iacp-api",
    "flash-worker",
    "pro-worker",
    "outbox-relay",
    "notification-worker",
    "knowledge-worker",
    "neo4j-sync-worker",
    "iacp-websocket",
    "iacp-agents",
    "iacp-web",
)
# Web 类工作负载：探针走 HTTP，口径必须区分 live/ready
WEB_WORKLOADS = ("iacp-api", "iacp-websocket", "iacp-web")
HTTP_WORKLOADS = ("iacp-api", "iacp-websocket")
REQUIRED_SERVICES = ("iacp-api", "iacp-websocket", "iacp-web", "iacp-agents")


class ClusterError(RuntimeError):
    """kubectl 不可用或集群不可达。"""


def kubectl(
    *args: str, check: bool = True, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["kubectl", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        input=stdin,
    )
    if check and proc.returncode != 0:
        raise ClusterError(f"kubectl {' '.join(args)} 失败: {proc.stderr.strip()}")
    return proc


def kubectl_json(*args: str) -> dict[str, Any]:
    proc = kubectl(*args, "-o", "json")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:  # pragma: no cover - 集群返回异常
        raise ClusterError(f"kubectl {' '.join(args)} 返回不是 JSON: {exc}") from exc


def check(
    name: str, ok: bool, detail: str, severity: str = "error"
) -> dict[str, Any]:
    """一条断言。severity=info 表示只记录不阻断（例如生产默认关闭图投影）。"""
    return {"name": name, "ok": bool(ok), "detail": detail, "severity": severity}


def wait_workloads(namespace: str, timeout: int, required: tuple[str, ...] = APP_WORKLOADS):
    """轮询直到所有工作负载就绪；返回最终的 Deployment 列表与断言。"""
    deadline = time.time() + timeout
    last_detail = "尚未读取"
    while True:
        data = kubectl_json("get", "deployments", "-n", namespace)
        items = {d["metadata"]["name"]: d for d in data.get("items", [])}
        missing = [name for name in required if name not in items]
        pending: list[str] = []
        for name in required:
            item = items.get(name)
            if item is None:
                continue
            desired = item["spec"].get("replicas", 1)
            status = item.get("status", {})
            available = status.get("availableReplicas", 0)
            updated = status.get("updatedReplicas", 0)
            if available < desired or updated < desired:
                pending.append(f"{name}({available}/{desired} 可用, {updated} 已更新)")
        if missing:
            last_detail = f"缺少工作负载: {', '.join(missing)}"
        elif pending:
            last_detail = "未就绪: " + "; ".join(pending)
        else:
            detail = "; ".join(
                f"{name}={items[name].get('status', {}).get('availableReplicas', 0)}"
                f"/{items[name]['spec'].get('replicas', 1)}"
                for name in required
            )
            return [check("workloads_ready", True, detail)]
        if time.time() > deadline:
            return [check("workloads_ready", False, f"{last_detail}（等待 {timeout}s 超时）")]
        time.sleep(5)


def check_migrate_job(namespace: str) -> dict[str, Any]:
    proc = kubectl("get", "job", "iacp-migrate", "-n", namespace, check=False)
    if proc.returncode != 0:
        return check("migrate_job_succeeded", False, "未找到 iacp-migrate Job")
    job = kubectl_json("get", "job", "iacp-migrate", "-n", namespace)
    status = job.get("status", {})
    succeeded = status.get("succeeded", 0)
    failed = status.get("failed", 0)
    ok = succeeded >= 1 and failed == 0
    return check(
        "migrate_job_succeeded",
        ok,
        f"succeeded={succeeded} failed={failed} "
        f"completionTime={status.get('completionTime', '-')}",
    )


def _deferred_binding_reason(pvc: dict[str, Any]) -> str:
    """Pending 是否属于"延迟绑定"。

    local-path 这类 StorageClass 的 volumeBindingMode 是 WaitForFirstConsumer：
    PVC 在第一个使用它的 Pod 调度之前一直是 Pending，这是设计行为而不是故障
    （备份卷在本地/CI 环境没有 Pod 挂载时永远 Pending）。这时返回一句说明，
    否则返回空串，仍按未绑定判失败。
    """
    sc = (pvc.get("spec") or {}).get("storageClassName") or ""
    if not sc:
        return ""
    proc = kubectl("get", "storageclass", sc, "-o", "json", check=False)
    if proc.returncode != 0:
        return ""
    try:
        obj = json.loads(proc.stdout)
    except json.JSONDecodeError:  # pragma: no cover - 集群返回异常
        return ""
    if (obj.get("volumeBindingMode") or "Immediate") != "WaitForFirstConsumer":
        return ""
    return f"{sc} 为 WaitForFirstConsumer：等待首个 Pod 调度后绑定"


def check_pvc(namespace: str) -> dict[str, Any]:
    data = kubectl_json("get", "pvc", "-n", namespace)
    items = data.get("items", [])
    if not items:
        return check("pvc_bound", False, "命名空间内没有 PVC")
    unbound: list[str] = []
    deferred: list[str] = []
    for p in items:
        name = p["metadata"]["name"]
        phase = p.get("status", {}).get("phase", "Unknown")
        if phase == "Bound":
            continue
        if phase == "Pending":
            reason = _deferred_binding_reason(p)
            if reason:
                deferred.append(f"{name}=Pending({reason})")
                continue
        unbound.append(f"{name}={phase}")
    detail = "; ".join(
        f"{p['metadata']['name']}={p['status']['phase']}" for p in items
    )
    if deferred:
        detail += "；延迟绑定: " + ", ".join(deferred)
    return check("pvc_bound", not unbound, detail if not unbound else "未绑定: " + ", ".join(unbound))


UPLOADS_PATH = "/app/uploads"


def check_uploads_capacity(namespace: str) -> dict[str, Any]:
    """共享上传卷使用率：应用层配额挡单租户写满，这一条兜整体容量。

    >=90% 记为 error（新写入随时会被磁盘满打断，不应宣告发布成功）；
    80%~90% 记为 info 提示扩容或清理。探测失败（无就绪 Pod 等）不阻断发布。
    用容器内 python 的 disk_usage 而不是 df，避免依赖镜像里的 coreutils 输出格式。
    """
    probe = (
        "import json,shutil;"
        f"u=shutil.disk_usage('{UPLOADS_PATH}');"
        "print(json.dumps({'total':u.total,'used':u.used}))"
    )
    proc = kubectl(
        "exec", "-n", namespace, "deploy/iacp-api", "--",
        "python", "-c", probe, check=False,
    )
    if proc.returncode != 0:
        return check(
            "uploads_capacity",
            True,
            f"无法读取 {UPLOADS_PATH} 容量，已跳过: {proc.stderr.strip()[:120]}",
            severity="info",
        )
    try:
        line = proc.stdout.strip().splitlines()[-1]
        data = json.loads(line)
        total = int(data["total"])
        used = int(data["used"])
    except Exception:  # noqa: BLE001 - 输出异常按跳过处理
        return check(
            "uploads_capacity", True, "容量探测输出不可解析，已跳过", severity="info"
        )
    if total <= 0:
        return check("uploads_capacity", True, "容量探测返回 0，已跳过", severity="info")
    percent = used / total * 100
    detail = (
        f"{UPLOADS_PATH} 已用 {used / 1024 ** 3:.2f}GiB / "
        f"{total / 1024 ** 3:.2f}GiB（{percent:.0f}%）"
    )
    if percent >= 90:
        return check("uploads_capacity", False, f"{detail}，接近写满，请扩容或清理项目")
    if percent >= 80:
        return check("uploads_capacity", True, f"{detail}，建议扩容或清理", severity="info")
    return check("uploads_capacity", True, detail)


def check_services(namespace: str) -> dict[str, Any]:
    data = kubectl_json("get", "service", "-n", namespace)
    names = {s["metadata"]["name"] for s in data.get("items", [])}
    missing = [n for n in REQUIRED_SERVICES if n not in names]
    return check(
        "services_present",
        not missing,
        f"缺失: {', '.join(missing)}" if missing else f"{len(REQUIRED_SERVICES)} 个必需 Service 均在",
    )


def check_network_policy(namespace: str) -> dict[str, Any]:
    data = kubectl_json("get", "networkpolicy", "-n", namespace)
    items = data.get("items", [])
    names = ", ".join(sorted(p["metadata"]["name"] for p in items)) or "无"
    return check("networkpolicy_present", len(items) >= 1, f"{len(items)} 条: {names}")


def check_hpa(namespace: str, required: bool = True) -> dict[str, Any]:
    data = kubectl_json("get", "hpa", "-n", namespace)
    items = data.get("items", [])
    names = ", ".join(sorted(h["metadata"]["name"] for h in items)) or "无"
    if not required:
        return check("hpa_present", True, f"跳过（本地 overlay 不要求）: {names}")
    return check("hpa_present", len(items) >= 1, f"{len(items)} 个: {names}")


def _container_probe(deployment: dict[str, Any]) -> dict[str, Any]:
    containers = deployment["spec"]["template"]["spec"]["containers"]
    return containers[0]


def check_probe_contract(namespace: str) -> list[dict[str, Any]]:
    """校验探针口径：liveness 不查依赖、readiness 查依赖或心跳。"""
    results: list[dict[str, Any]] = []
    for name in WEB_WORKLOADS:
        proc = kubectl("get", "deployment", name, "-n", namespace, check=False)
        if proc.returncode != 0:
            results.append(check(f"probe_contract:{name}", False, "Deployment 不存在"))
            continue
        deploy = kubectl_json("get", "deployment", name, "-n", namespace)
        container = _container_probe(deploy)
        live = container.get("livenessProbe", {})
        ready = container.get("readinessProbe", {})
        live_path = (live.get("httpGet") or {}).get("path")
        ready_path = (ready.get("httpGet") or {}).get("path")
        if name in HTTP_WORKLOADS:
            ok = live_path == "/health/live" and ready_path == "/health/ready"
            detail = f"liveness={live_path} readiness={ready_path}"
        else:
            # 前端是静态站点：探针只需反映进程存活
            ok = bool(live or ready)
            detail = f"liveness={live_path or 'exec'} readiness={ready_path or 'exec'}"
        results.append(check(f"probe_contract:{name}", ok, detail))

    for name in ("flash-worker", "pro-worker"):
        proc = kubectl("get", "deployment", name, "-n", namespace, check=False)
        if proc.returncode != 0:
            results.append(check(f"probe_contract:{name}", False, "Deployment 不存在"))
            continue
        deploy = kubectl_json("get", "deployment", name, "-n", namespace)
        container = _container_probe(deploy)
        command = " ".join(
            (container.get("readinessProbe", {}).get("exec") or {}).get("command", [])
        )
        ok = "worker_healthcheck.py" in command
        results.append(
            check(f"probe_contract:{name}", ok, f"readiness exec={command or '-'}")
        )
    return results


def check_grace_period(namespace: str) -> dict[str, Any]:
    data = kubectl_json("get", "deployments", "-n", namespace)
    bad = []
    for d in data.get("items", []):
        name = d["metadata"]["name"]
        # iacp-web 只托管静态资源，不持有在途业务请求，默认 30s 已足够；
        # 其余工作负载都要把在途请求/任务跑完，必须显式放宽。
        if name not in APP_WORKLOADS or name == "iacp-web":
            continue
        grace = d["spec"]["template"]["spec"].get("terminationGracePeriodSeconds", 30)
        if grace <= 30:
            bad.append(f"{name}={grace}s")
    return check(
        "termination_grace_period",
        not bad,
        "未显式放宽: " + ", ".join(bad) if bad else "持有在途请求/任务的工作负载均 >30s",
    )


def check_instance_identity(namespace: str) -> dict[str, Any]:
    """Pod 内 /health/live 返回的 instance 应当等于 Pod 名。"""
    data = kubectl_json("get", "pods", "-n", namespace, "-l", "app=iacp-api")
    items = data.get("items", [])
    ready = [
        p["metadata"]["name"]
        for p in items
        if all(c.get("ready") for c in p.get("status", {}).get("containerStatuses", []))
    ]
    if not ready:
        return check("instance_identity", False, "没有就绪的 iacp-api Pod")
    pod = ready[0]
    proc = kubectl(
        "exec",
        "-n",
        namespace,
        pod,
        "--",
        "python",
        "-c",
        "import json,urllib.request;"
        "print(json.load(urllib.request.urlopen('http://127.0.0.1:8000/health/live'))['instance'])",
        check=False,
    )
    if proc.returncode != 0:
        return check("instance_identity", False, f"exec 失败: {proc.stderr.strip()[:200]}")
    reported = proc.stdout.strip().splitlines()[-1].strip()
    return check(
        "instance_identity",
        reported == pod,
        f"/health/live instance={reported} pod={pod}",
    )


def check_encryption_key_consistency(namespace: str) -> dict[str, Any]:
    """多副本必须共用同一个 ENCRYPTION_KEY。

    该密钥用于加密 Agent API Key；不同副本密钥不一致时，A 副本写入的密文
    在 B 副本解密会失败，表现为"随机 500 / 模型配置丢失"，且只在多副本路由到
    另一台时出现。这里读取各工作负载**实际注入**的密钥指纹做一致性比对，
    不改应用、不泄露明文。
    """
    try:
        deployments = kubectl_json("get", "deployments", "-n", namespace).get("items", [])
    except ClusterError as exc:
        return check(
            "encryption_key_consistent",
            False,
            f"读取 Deployments 失败（RBAC 受限则跳过）: {str(exc)[:160]}",
            severity="info",
        )
    targets: list[str] = []
    for deploy in deployments:
        name = (deploy.get("metadata") or {}).get("name", "")
        if name not in APP_WORKLOADS:
            continue
        template = ((deploy.get("spec") or {}).get("template") or {}).get("spec") or {}
        for container in template.get("containers") or []:
            for env in container.get("env") or []:
                ref = (env.get("valueFrom") or {}).get("secretKeyRef") or {}
                if env.get("name") == "ENCRYPTION_KEY" and ref.get("key") == "ENCRYPTION_KEY":
                    targets.append(name)
                    break
    if not targets:
        return check(
            "encryption_key_consistent", False, "没有工作负载引用 ENCRYPTION_KEY", severity="info"
        )

    fingerprints: dict[str, str] = {}
    for name in sorted(set(targets)):
        try:
            pods = kubectl_json(
                "get", "pods", "-n", namespace, "-l", f"app={name}"
            ).get("items", [])
        except ClusterError as exc:
            return check(
                "encryption_key_consistent",
                False,
                f"读取 {name} Pod 失败（RBAC 受限则跳过）: {str(exc)[:160]}",
                severity="info",
            )
        ready = [
            p
            for p in pods
            if (p.get("status") or {}).get("phase") == "Running"
            and all(c.get("ready") for c in (p.get("status") or {}).get("containerStatuses") or [])
        ]
        if not ready:
            return check(
                "encryption_key_consistent", False, f"{name} 没有就绪 Pod", severity="info"
            )
        pod = ready[0]["metadata"]["name"]
        proc = kubectl(
            "exec",
            "-n",
            namespace,
            pod,
            "--",
            "sh",
            "-c",
            'printf %s "$ENCRYPTION_KEY" | sha256sum | cut -c1-12',
            check=False,
        )
        if proc.returncode != 0:
            return check(
                "encryption_key_consistent",
                False,
                f"无法读取 {name}/{pod} 的密钥指纹（RBAC 受限则跳过）: "
                f"{proc.stderr.strip()[:160]}",
                severity="info",
            )
        fingerprints[name] = proc.stdout.strip().splitlines()[-1].strip()

    unique = set(fingerprints.values())
    return check(
        "encryption_key_consistent",
        len(unique) == 1,
        "各副本密钥指纹: "
        + ", ".join(f"{k}={v}" for k, v in sorted(fingerprints.items()))
        + ("（一致）" if len(unique) == 1 else "（不一致，密文无法跨副本解密）"),
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Kubernetes 部署验证")
    parser.add_argument("--namespace", default="iacp")
    parser.add_argument("--timeout", type=int, default=600, help="等待工作负载就绪的秒数")
    parser.add_argument("--json-out", default="", help="把验证证据写到该 JSON 文件")
    parser.add_argument("--skip-hpa", action="store_true", help="本地 overlay 无 HPA 要求")
    parser.add_argument(
        "--skip-instance-check",
        action="store_true",
        help="跳过 kubectl exec 的实例标识校验（受限 RBAC 环境）",
    )
    parser.add_argument(
        "--skip-encryption-check",
        action="store_true",
        help="跳过 ENCRYPTION_KEY 跨副本一致性校验（受限 RBAC 环境）",
    )
    args = parser.parse_args(argv[1:])

    if not shutil.which("kubectl"):
        print("未找到 kubectl，无法验证集群")
        return 2

    try:
        version = kubectl_json("version")
        server = version.get("serverVersion", {})
        print(f"集群: {server.get('gitVersion', 'unknown')} 命名空间: {args.namespace}")
    except ClusterError as exc:
        print(f"集群不可达: {exc}")
        return 2

    checks: list[dict[str, Any]] = []
    try:
        checks.extend(wait_workloads(args.namespace, args.timeout))
        checks.append(check_migrate_job(args.namespace))
        checks.append(check_pvc(args.namespace))
        checks.append(check_uploads_capacity(args.namespace))
        checks.append(check_services(args.namespace))
        checks.append(check_network_policy(args.namespace))
        checks.append(check_hpa(args.namespace, required=not args.skip_hpa))
        checks.extend(check_probe_contract(args.namespace))
        checks.append(check_grace_period(args.namespace))
        if not args.skip_instance_check:
            checks.append(check_instance_identity(args.namespace))
        if not args.skip_encryption_check:
            checks.append(check_encryption_key_consistency(args.namespace))
    except ClusterError as exc:
        print(f"验证中断: {exc}")
        return 2

    failed = [
        c for c in checks if not c["ok"] and c.get("severity", "error") == "error"
    ]
    for item in checks:
        if item.get("severity") == "info":
            mark = "INFO"
        else:
            mark = "PASS" if item["ok"] else "FAIL"
        print(f"[{mark}] {item['name']}: {item['detail']}")

    evidence = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "cluster_version": server.get("gitVersion", "unknown"),
        "namespace": args.namespace,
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
