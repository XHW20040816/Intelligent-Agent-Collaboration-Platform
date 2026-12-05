"""凭据到手前的一次性体检：把"云端集群和本地 kind 不一样"的地方先问清楚。

远端演练（k8s_remote_release.py）暴露过一个模式：环境差异不会以"环境错"
的形式报出来，而是伪装成业务错——镜像拉不到写成"等 postgres 超时"，
`set image` 用错容器名写成"回滚成功"。云端集群的差异只会更多：没有默认
StorageClass、镜像仓库要凭据、节点容量不够、NetworkPolicy 插件不生效、
Neo4j 托管地址还是占位符。

本脚本在 apply 之前跑一遍，把这类问题变成一条条具名断言，而不是 10 分钟后
一句超时。只读，不改集群（渲染清单用 `kubectl create --dry-run=client`）。

用法：
    python iacp/scripts/k8s_cluster_preflight.py --overlay deploy/k8s/overlays/prod \
        --namespace iacp --json-out ../k8s-evidence/cluster-preflight.json

退出码：0 全部通过（允许 warn）；1 有 fail；2 环境不可用（无 kubectl / 连不上集群）。
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from k8s_verify import ClusterError, check, kubectl_json

# 应用启动必需、只能由部署方提供的 Secret 键（其余有默认值）
# AGENT_* 由 API/Worker 引用；BOOTSTRAP_ADMIN_TOKEN 是生产空库首管入口。
# NEO4J_PASSWORD 只在图开启时要求（见下方条件检查），关闭态不阻塞发布。
REQUIRED_SECRET_KEYS = (
    "JWT_SECRET_KEY",
    "ENCRYPTION_KEY",
    "POSTGRES_PASSWORD",
    "BOOTSTRAP_ADMIN_TOKEN",
    "AGENT_TOKEN",
    "AGENT_TASK_TOKEN",
)
PLACEHOLDER_PATTERNS = ("REPLACE_WITH", "registry.example.com", "example.com")


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )


def render(overlay: str) -> str:
    """用 kustomize 渲染目标 overlay；失败即"清单本身不可发布"。"""
    errors: list[str] = []
    for cmd in (["kustomize", "build", overlay], ["kubectl", "kustomize", overlay]):
        try:
            proc = _run(cmd)
        except FileNotFoundError:
            errors.append(f"{cmd[0]} 未安装")
            continue
        if proc.returncode == 0:
            return proc.stdout
        errors.append(proc.stderr.strip()[:200])
    raise ClusterError(f"kustomize 渲染失败: {overlay}（{' / '.join(errors)}）")


def objects(manifest: str) -> list[dict[str, Any]]:
    """把渲染结果转成对象列表（dry-run，不落集群）。"""
    proc = subprocess.run(
        ["kubectl", "create", "--dry-run=client", "-f", "-", "-o", "json"],
        input=manifest,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise ClusterError(f"清单无法解析: {proc.stderr.strip()[:300]}")
    # 多文档输入时 kubectl 会连续输出多个 JSON 对象（不是一个 List），
    # json.loads 会报 "Extra data"——按流式逐段解码。
    text = proc.stdout
    decoder = json.JSONDecoder()
    result: list[dict[str, Any]] = []
    index = 0
    while index < len(text):
        while index < len(text) and text[index] in " \r\n\t":
            index += 1
        if index >= len(text):
            break
        obj, index = decoder.raw_decode(text, index)
        if obj.get("kind") == "List":
            result.extend(obj.get("items") or [])
        else:
            result.append(obj)
    return result


def _cpu_milli(value: str) -> int:
    if not value:
        return 0
    if value.endswith("m"):
        return int(float(value[:-1]))
    return int(float(value) * 1000)


def _mem_mib(value: str) -> int:
    if not value:
        return 0
    units = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024, "Ti": 1024 * 1024}
    for suffix, factor in units.items():
        if value.endswith(suffix):
            return int(float(value[: -len(suffix)]) * factor)
    return int(int(value) / (1024 * 1024))


def _pod_template(obj: dict) -> dict | None:
    kind = obj.get("kind")
    if kind in ("Deployment", "StatefulSet", "DaemonSet", "Job"):
        return (obj.get("spec") or {}).get("template") or {}
    return None


def _is_cluster_local(host: str) -> bool:
    """bootstrap 地址是否只可能来自集群内部。

    `kafka:9092` 与 `kafka-0.kafka-headless.iacp.svc.cluster.local:9092` 都算；
    `kafka.example.com:9092` 不算。用于区分"自建集群内 Kafka（没有公网面）"
    与"托管 Kafka（必须 TLS）"——前者把流量关在集群网络里，后者跨公网。
    """
    host = host.strip().lower()
    if "://" in host:
        host = host.split("://", 1)[1]
    if ":" in host:
        host = host.rsplit(":", 1)[0]
    if not host:
        return False
    return "." not in host or host.endswith(".svc") or host.endswith(".svc.cluster.local")


def _workload_requests(objs: list[dict]) -> tuple[int, int]:
    """渲染清单里所有 Pod 的 requests 总量（cpu 毫核 / 内存 MiB）。"""
    cpu = mem = 0
    for obj in objs:
        template = _pod_template(obj)
        if not template:
            continue
        replicas = (obj.get("spec") or {}).get("replicas", 1) or 1
        if obj.get("kind") == "DaemonSet":
            replicas = 1
        for container in (template.get("spec") or {}).get("containers", []) or []:
            requests = (container.get("resources") or {}).get("requests") or {}
            cpu += _cpu_milli(requests.get("cpu", "")) * replicas
            mem += _mem_mib(requests.get("memory", "")) * replicas
    return cpu, mem


def _capacity() -> tuple[int, int, list[str]]:
    nodes = kubectl_json("get", "nodes")
    cpu = mem = 0
    names: list[str] = []
    for node in nodes.get("items", []):
        spec = node.get("spec") or {}
        if spec.get("unschedulable"):
            continue
        status = node.get("status") or {}
        conditions = {c.get("type"): c.get("status") for c in status.get("conditions", [])}
        if conditions.get("Ready") != "True":
            continue
        allocatable = status.get("allocatable") or {}
        cpu += _cpu_milli(allocatable.get("cpu", ""))
        mem += _mem_mib(allocatable.get("memory", ""))
        names.append((node.get("metadata") or {}).get("name", "?"))
    return cpu, mem, names


def scenario(overlay: str, namespace: str) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    version = kubectl_json("version")
    server = (version.get("serverVersion") or {}).get("gitVersion", "?")
    checks.append(check("api_reachable", True, f"API Server {server}"))

    nodes = kubectl_json("get", "nodes")
    providers = sorted(
        {
            label.split("/")[0]
            for node in nodes.get("items", [])
            for label in ((node.get("metadata") or {}).get("labels") or {})
            if label.split("/")[0] in ("eks", "gke", "aks", "k3s", "minikube")
            or label.startswith("kind.x-k8s.io/")
        }
    )
    # 平台标记只用于说明"这次跑在哪"，不做门禁：自建集群可能什么标签都没有，
    # 真正该门禁的是"有没有可调度节点"。
    checks.append(
        check(
            "cluster_identified",
            len(nodes.get("items", [])) > 0,
            f"节点数 {len(nodes.get('items', []))}，平台标记 {providers or '未识别（自建/未打标签）'}",
        )
    )

    manifest = render(overlay)
    # CRD 不存在时 kubectl dry-run 会以"清单无法解析: no matches for kind"收场，
    # 看起来像 YAML 写错，实际是集群没装 cert-manager。先单独判一次，把
    # 原因和替代方案直接写进报错。
    try:
        kinds = {doc.get("kind") for doc in yaml.safe_load_all(manifest) if doc}
    except yaml.YAMLError:
        kinds = set()
    if {"Certificate", "Issuer", "ClusterIssuer"} & kinds:
        try:
            kubectl_json("get", "crd", "certificates.cert-manager.io")
        except ClusterError as exc:
            raise ClusterError(
                "清单包含 cert-manager 资源（Certificate/Issuer），但集群里没有 "
                "certificates.cert-manager.io CRD：先安装 cert-manager，或改用 "
                "overlays/prod 并手工创建 iacp-tls Secret"
            ) from exc
    objs = objects(manifest)

    # 1. 占位符：把"忘了改就上线"变成硬失败
    #    镜像名、环境变量、ConfigMap/Secret 里的占位符会让服务起不来或连错地方；
    #    Ingress 的 host 属于域名问题，单独判（本地 overlay 用 example.com 是正常的）。
    placeholders: list[str] = []
    for obj in objs:
        text = json.dumps(obj, ensure_ascii=False)
        for pattern in PLACEHOLDER_PATTERNS:
            # 本地 overlay 的 Ingress 用 iacp.example.com 是刻意保留的演示域名，
            # 但 REPLACE_WITH 是真正的未替换值，Ingress 也要拦住。
            if obj.get("kind") == "Ingress" and pattern == "example.com":
                continue
            if pattern in text:
                name = (obj.get("metadata") or {}).get("name", "?")
                placeholders.append(f"{obj.get('kind')}/{name}:{pattern}")
    checks.append(
        check(
            "no_placeholders",
            not placeholders,
            "清单里没有未替换的占位符"
            if not placeholders
            else f"未替换的占位符 {len(placeholders)} 处: {placeholders[:4]}",
        )
    )

    ingress_hosts = sorted(
        {
            host
            for obj in objs
            if obj.get("kind") == "Ingress"
            for rule in (((obj.get("spec") or {}).get("rules")) or [])
            if (host := rule.get("host"))
        }
    )
    prod_overlay = "prod" in overlay
    domain_ready = bool(ingress_hosts) and "example.com" not in " ".join(ingress_hosts)
    checks.append(
        check(
            "ingress_domain",
            domain_ready or not prod_overlay,
            f"Ingress host={ingress_hosts or '未声明'}"
            + ("" if prod_overlay else "（非 prod overlay，允许占位域名）"),
        )
    )

    # 生产 Ingress 必须挂 TLS Secret，否则 Secure Cookie 在 HTTP 下无法登录。
    # 例外：清单里声明了 cert-manager Certificate 时，Secret 在 apply 之后才会
    # 由控制器签发，预检阶段不存在是正常的——但要显式区分"待签发"与"根本没配"，
    # 否则要么误拦首次发布，要么把漏配证书放过去。
    tls_secrets = sorted(
        {
            tls.get("secretName")
            for obj in objs
            if obj.get("kind") == "Ingress"
            for tls in (((obj.get("spec") or {}).get("tls")) or [])
            if tls.get("secretName")
        }
    )
    cert_secrets = {
        (obj.get("spec") or {}).get("secretName")
        for obj in objs
        if obj.get("kind") == "Certificate"
    } - {None, ""}
    missing_tls: list[str] = []
    pending_tls: list[str] = []
    for secret_name in tls_secrets:
        try:
            kubectl_json("get", "secret", secret_name, "-n", namespace)
        except ClusterError:
            if secret_name in cert_secrets:
                pending_tls.append(secret_name)
            else:
                missing_tls.append(secret_name)
    checks.append(
        check(
            "ingress_tls_secret",
            not missing_tls if tls_secrets else not prod_overlay,
            (
                f"TLS Secret={tls_secrets}，缺 {missing_tls or '无'}"
                + (
                    f"；{pending_tls} 由 cert-manager Certificate 签发，apply 后生成"
                    if pending_tls
                    else ""
                )
                if tls_secrets
                else "Ingress 未声明 spec.tls"
            )
            + ("" if prod_overlay else "（非 prod overlay，不强制 TLS）"),
            severity="error" if prod_overlay else "info",
        )
    )

    # 2. 容量：requests 超过可分配量时，Pod 会一直 Pending，报错却像"镜像问题"
    need_cpu, need_mem = _workload_requests(objs)
    have_cpu, have_mem, node_names = _capacity()
    checks.append(
        check(
            "capacity_sufficient",
            have_cpu >= need_cpu and have_mem >= need_mem,
            f"可调度节点 {len(node_names)} 个，可分配 {have_cpu/1000:.1f} 核 / "
            f"{have_mem//1024} GiB；清单 requests 合计 {need_cpu/1000:.1f} 核 / "
            f"{need_mem//1024} GiB",
        )
    )
    # 单节点装不下任何一个副本时，多副本只会变成多份 Pending
    biggest = 0
    for obj in objs:
        template = _pod_template(obj)
        if not template:
            continue
        pod_cpu = sum(
            _cpu_milli(((c.get("resources") or {}).get("requests") or {}).get("cpu", ""))
            for c in (template.get("spec") or {}).get("containers", []) or []
        )
        biggest = max(biggest, pod_cpu)
    per_node = max((_cpu_milli((n.get("status") or {}).get("allocatable", {}).get("cpu", ""))
                    for n in nodes.get("items", [])), default=0)
    checks.append(
        check(
            "single_pod_fits_node",
            per_node >= biggest,
            f"最大单 Pod requests {biggest}m，单节点最大可分配 {per_node}m",
        )
    )

    # 3. 存储：没有默认 StorageClass，PVC 会永远 Pending
    scs = kubectl_json("get", "storageclass").get("items", [])
    default_sc = [
        (sc.get("metadata") or {}).get("name")
        for sc in scs
        if ((sc.get("metadata") or {}).get("annotations") or {}).get(
            "storageclass.kubernetes.io/is-default-class"
        )
        == "true"
    ]
    pvc_modes = sorted(
        {
            mode
            for obj in objs
            if obj.get("kind") == "PersistentVolumeClaim"
            for mode in (obj.get("spec") or {}).get("accessModes", [])
        }
    )
    checks.append(
        check(
            "default_storage_class",
            bool(default_sc),
            f"默认 StorageClass={default_sc or '无'}，清单声明的访问模式={pvc_modes or '无 PVC'}",
        )
    )
    rwx = [m for m in pvc_modes if m == "ReadWriteMany"]
    if rwx:
        # StorageClass 对象本身不声明 accessModes，只能按 provisioner 判断。
        # 以前用 "ReadWriteMany" in sc_json 判定，会把合法的 EFS/CephFS 判失败。
        rwx_provisioners = (
            "efs.csi.aws.com",
            "file.csi.azure.com",
            "filestore.csi.storage.gke.io",
            "nas.csi.alibabacloud.com",
            "cephfs",
            "nfs",
        )
        default_objs = [
            sc for sc in scs if (sc.get("metadata") or {}).get("name") in default_sc
        ]
        rwx_ok = any(
            any(key in ((sc.get("provisioner") or "") + json.dumps(sc, ensure_ascii=False))
                for key in rwx_provisioners)
            for sc in default_objs
        )
        checks.append(
            check(
                "rwx_supported",
                rwx_ok,
                f"清单声明 ReadWriteMany；默认 StorageClass provisioner="
                f"{[sc.get('provisioner') for sc in default_objs] or '无'}；"
                "云端需为 NAS/EFS/Filestore/CephFS 等文件存储",
            )
        )
        # prod 必须显式写 storageClassName：依赖默认 SC 时，一个 RWO 云盘
        # 默认类会让共享卷永远 Pending，且现象伪装成"API 起不来"。
        uploads = [
            obj
            for obj in objs
            if obj.get("kind") == "PersistentVolumeClaim"
            and "ReadWriteMany" in ((obj.get("spec") or {}).get("accessModes") or [])
        ]
        missing_sc = [
            (obj.get("metadata") or {}).get("name", "?")
            for obj in uploads
            if not (obj.get("spec") or {}).get("storageClassName")
        ]
        checks.append(
            check(
                "pvc_storage_class_explicit",
                not missing_sc or not prod_overlay,
                f"RWX PVC {[(obj.get('metadata') or {}).get('name') for obj in uploads]} "
                f"未显式 storageClassName: {missing_sc or '无'}"
                + ("" if prod_overlay else "（非 prod overlay，允许用默认存储类）"),
            )
        )

    # 显式声明的存储类必须真的存在（PVC 与 StatefulSet 的 volumeClaimTemplates）。
    # 名字写错时 kubectl apply 不会报错，PVC 只是永远 Pending：
    # 现象是 Pod 卡在 ContainerCreating / "等 postgres 超时"，而不是
    # "storageclass not found"——把这一步提前成具名断言。
    declared_sc: set[str] = set()
    for obj in objs:
        kind = obj.get("kind")
        if kind == "PersistentVolumeClaim":
            sc = (obj.get("spec") or {}).get("storageClassName")
            if sc:
                declared_sc.add(str(sc))
        elif kind == "StatefulSet":
            for template in (obj.get("spec") or {}).get("volumeClaimTemplates") or []:
                sc = (template.get("spec") or {}).get("storageClassName")
                if sc:
                    declared_sc.add(str(sc))
    if declared_sc:
        existing_sc = {
            (sc.get("metadata") or {}).get("name")
            for sc in scs
        }
        missing_sc = sorted(declared_sc - existing_sc)
        checks.append(
            check(
                "storage_class_exists",
                not missing_sc,
                f"清单显式声明的存储类 {sorted(declared_sc)}，集群里不存在 {missing_sc or '无'}"
                "（BLOCK_STORAGE_CLASS 需 RWO 块存储，RWX_STORAGE_CLASS 需支持 ReadWriteMany）",
            )
        )

    # 4. 镜像凭据：私有仓库没 Secret 就是全员 ImagePullBackOff
    pull_secrets = sorted(
        {
            secret.get("name")
            for obj in objs
            for template in [_pod_template(obj)]
            if template
            for secret in ((template.get("spec") or {}).get("imagePullSecrets") or [])
            if secret.get("name")
        }
    )
    if pull_secrets:
        existing = {
            (item.get("metadata") or {}).get("name")
            for item in kubectl_json("get", "secrets", "-n", namespace).get("items", [])
        }
        missing = [s for s in pull_secrets if s not in existing]
        checks.append(
            check(
                "image_pull_secret",
                not missing,
                f"清单引用 {pull_secrets}，命名空间里缺失 {missing or '无'}",
            )
        )

    # 5. 应用 Secret：只检查键是否存在，不读值
    #
    # 有的部署形态把连接串整体放进 Secret：集群内自建 Redis 带密码时，
    # 连接串与密码必须同源（分两处写，改密码只改一处就会认证失败）。
    # 这种形态下 ConfigMap 里刻意没有 REDIS_URL（避免明文密码），
    # 必须按"是否从 Secret 注入"来判断，否则 redis_auth 会把合规部署判成失败。
    secret_env_keys = {
        ((env.get("valueFrom") or {}).get("secretKeyRef") or {}).get("key")
        for obj in objs
        for container in (
            ((_pod_template(obj) or {}).get("spec") or {}).get("containers") or []
        )
        for env in (container.get("env") or [])
    }
    redis_injected = "REDIS_URL" in secret_env_keys
    # 连接串里带密码只是"客户端会发密码"，服务端必须真的开启密码：
    # 自建 redis 容器的启动参数里没有 requirepass 时，任何连接都能直连。
    redis_pod = next(
        (
            obj
            for obj in objs
            if obj.get("kind") == "StatefulSet"
            and (obj.get("metadata") or {}).get("name") == "redis"
        ),
        None,
    )
    redis_requirepass = bool(redis_pod) and "requirepass" in json.dumps(
        redis_pod, ensure_ascii=False
    )
    try:
        secret_data = (
            kubectl_json("get", "secret", "iacp-secrets", "-n", namespace).get("data") or {}
        )
    except ClusterError:
        secret_data = {}
    keys = set(secret_data)
    required_secret_keys = list(REQUIRED_SECRET_KEYS)
    if redis_injected:
        required_secret_keys.append("REDIS_URL")
    missing_keys = [k for k in required_secret_keys if k not in keys]
    # 键存在但值为空同样致命：例如 IACP_SECRETS_ENV 里写了
    # "BOOTSTRAP_ADMIN_TOKEN="，apply 不会报错，应用启动时才 fail-fast
    # （或 Agent 注册永远 503），表现为 CrashLoop 而不是配置错误。
    empty_keys: list[str] = []
    for key in required_secret_keys:
        if key not in secret_data:
            continue
        try:
            value = base64.b64decode(secret_data[key]).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 无法解码按空处理
            value = ""
        if not value.strip():
            empty_keys.append(key)
    checks.append(
        check(
            "app_secret_keys",
            not missing_keys and not empty_keys,
            f"iacp-secrets 有 {len(keys)} 个键，缺 {missing_keys or '无'}，"
            f"空值 {empty_keys or '无'}"
            + (
                ""
                if not missing_keys and not empty_keys
                else "（kubectl create secret generic iacp-secrets -n "
                f"{namespace} --from-env-file=./IACP_SECRETS_ENV）"
            ),
        )
    )
    config_data: dict[str, Any] = {}
    for obj in objs:
        if (
            obj.get("kind") == "ConfigMap"
            and (obj.get("metadata") or {}).get("name") == "iacp-config"
        ):
            config_data = obj.get("data") or {}
            break
    redis_url = str(config_data.get("REDIS_URL") or "")
    redis_has_auth = "@" in urlparse(redis_url).netloc if redis_url else False
    kafka_protocol = str(config_data.get("KAFKA_SECURITY_PROTOCOL") or "").upper()
    redis_ok = redis_has_auth or (redis_injected and redis_requirepass)
    if redis_has_auth:
        redis_detail = "REDIS_URL 含认证信息"
    elif redis_injected and redis_requirepass:
        redis_detail = "REDIS_URL 由 iacp-secrets 注入，集群内 redis 启动参数含 requirepass"
    else:
        redis_detail = "REDIS_URL 未配置认证（生产应使用带 ACL/密码的托管 Redis）"
    checks.append(
        check(
            "redis_auth",
            redis_ok or not prod_overlay,
            redis_detail,
            severity="error" if prod_overlay else "info",
        )
    )
    # Kafka 的加密要求分两种形态：
    #   * 托管 Kafka：流量跨公网/跨 VPC，必须 TLS（SSL/SASL_SSL）；
    #   * 集群内自建：bootstrap 只有 Service 名与 *.svc 地址，9092 不对外暴露，
    #     数据面靠 NetworkPolicy 收敛。后端 bus.py 不支持自定义 CA，自签证书
    #     只会得到 CERTIFICATE_VERIFY_FAILED，因此允许 SASL_PLAINTEXT
    #     （有账号密码鉴权、链路不加密），并在 detail 里写明代价。
    kafka_hosts = [
        host.strip().split(":", 1)[0]
        for host in str(config_data.get("KAFKA_BOOTSTRAP_SERVERS") or "").split(",")
        if host.strip()
    ]
    kafka_internal = bool(kafka_hosts) and all(_is_cluster_local(h) for h in kafka_hosts)
    kafka_plain_internal = kafka_internal and kafka_protocol in (
        "PLAINTEXT",
        "SASL_PLAINTEXT",
    )
    kafka_detail = (
        f"KAFKA_SECURITY_PROTOCOL={kafka_protocol or '未设置'}，bootstrap={kafka_hosts or '未配置'}"
    )
    if "SSL" in kafka_protocol:
        pass
    elif kafka_plain_internal:
        kafka_detail += "（集群内自建：有 SASL 鉴权但链路不加密，数据面仅集群内可达）"
    else:
        kafka_detail += "（托管 Kafka 应使用 SSL/SASL_SSL；只有集群内地址才允许明文协议）"
    checks.append(
        check(
            "kafka_tls",
            ("SSL" in kafka_protocol) or kafka_plain_internal or not prod_overlay,
            kafka_detail,
            severity="error" if prod_overlay else "info",
        )
    )

    # 启用 SASL 却没给账号密码，Kafka 客户端会在启动后反复重连，表象是"消息不发"。
    sasl_enabled = "SASL" in kafka_protocol
    sasl_missing = [
        k for k in ("KAFKA_SASL_USERNAME", "KAFKA_SASL_PASSWORD") if k not in keys
    ]
    checks.append(
        check(
            "kafka_sasl",
            (not sasl_enabled) or not sasl_missing,
            (
                "Kafka 未启用 SASL"
                if not sasl_enabled
                else "Kafka SASL 凭据已配置"
                if not sasl_missing
                else f"KAFKA_SECURITY_PROTOCOL={kafka_protocol} 但 iacp-secrets 缺 {sasl_missing}"
            ),
            severity="error" if sasl_enabled and prod_overlay else "info",
        )
    )

    # NEO4J_PASSWORD 只在图开启时必需：prod 默认关闭图，不应该被它卡住。
    neo4j_enabled = any(
        obj.get("kind") == "ConfigMap"
        and (obj.get("metadata") or {}).get("name") == "iacp-config"
        and ((obj.get("data") or {}).get("NEO4J_ENABLED") == "true")
        for obj in objs
    )
    checks.append(
        check(
            "neo4j_secret",
            (not neo4j_enabled) or ("NEO4J_PASSWORD" in keys),
            (
                "图已开启，NEO4J_PASSWORD 已配置"
                if neo4j_enabled and "NEO4J_PASSWORD" in keys
                else "图已关闭，不要求 NEO4J_PASSWORD"
                if not neo4j_enabled
                else "图已开启但 iacp-secrets 缺 NEO4J_PASSWORD"
            ),
            severity="error" if neo4j_enabled else "info",
        )
    )

    # 6. Neo4j 形态：声明托管却指向集群内 Service 是最容易漏的一种
    configmap = next(
        (o for o in objs if o.get("kind") == "ConfigMap"
         and (o.get("metadata") or {}).get("name") == "iacp-config"),
        None,
    )
    data = (configmap or {}).get("data") or {}
    enabled = str(data.get("NEO4J_ENABLED", "false")).lower() == "true"
    managed = str(data.get("NEO4J_MANAGED", "false")).lower() == "true"
    uri = str(data.get("NEO4J_URI", ""))
    host = re.sub(r"^\w+\+?\w*://", "", uri).split(":")[0].split("/")[0]
    has_infra = any(
        o.get("kind") == "StatefulSet"
        and (o.get("metadata") or {}).get("name") == "neo4j"
        for o in objs
    )
    if not enabled:
        # 关闭态是受支持的部署形态：只读图投影不参与主链路，
        # 因此降为 info，不计入阻断项。
        checks.append(
            check(
                "neo4j_mode_consistent",
                True,
                "NEO4J_ENABLED=false，图投影关闭（主链路不依赖）",
                severity="info",
            )
        )
    else:
        if managed:
            secure = uri.startswith(("neo4j+s://", "neo4j+ssc://", "bolt+s://"))
            neo_ok = secure and host != "neo4j"
            neo_detail = (
                f"托管模式 uri={uri} host={host} 加密={secure}；"
                "托管地址必须带 +s（TLS），且不能指向集群内 Service"
            )
        else:
            neo_ok = has_infra and host == "neo4j"
            neo_detail = (
                f"自管模式 uri={uri} 集群内有 neo4j StatefulSet={has_infra}；"
                "社区版单副本，丢失后靠 scripts/neo4j_rebuild.py 重建"
            )
        checks.append(check("neo4j_mode_consistent", neo_ok, neo_detail))

    # 7. 残留的失败迁移 Job 会让 apply 直接拒绝（Job 不可变）
    try:
        job = kubectl_json("get", "job", "iacp-migrate", "-n", namespace)
        failed = any(
            c.get("type") == "Failed" and c.get("status") == "True"
            for c in ((job.get("status") or {}).get("conditions") or [])
        )
        checks.append(
            check(
                "migrate_job_not_stuck",
                not failed,
                "无残留 Job"
                if not failed
                else "iacp-migrate 处于 Failed：Job 不可变，apply 会被拒绝，"
                f"先 kubectl delete job iacp-migrate -n {namespace}",
            )
        )
    except ClusterError:
        checks.append(check("migrate_job_not_stuck", True, "命名空间内暂无迁移 Job"))

    # 8. 集群 DNS：CoreDNS 不健康时所有 Service 名解析都会超时
    try:
        coredns = kubectl_json("get", "deploy", "coredns", "-n", "kube-system")
        ready = (coredns.get("status") or {}).get("readyReplicas", 0)
        want = (coredns.get("spec") or {}).get("replicas", 1)
        checks.append(
            check("cluster_dns", ready >= want, f"CoreDNS ready {ready}/{want}")
        )
    except ClusterError:
        checks.append(check("cluster_dns", True, "未发现 coredns Deployment（跳过）"))

    return checks


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="发布前集群体检")
    parser.add_argument("--overlay", default="deploy/k8s/overlays/prod")
    parser.add_argument("--namespace", default="iacp")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv[1:])

    checks: list[dict[str, Any]] = []
    try:
        checks = scenario(args.overlay, args.namespace)
    except ClusterError as exc:
        print(f"[preflight] 环境不可用: {exc}", file=sys.stderr)
        return 2

    failed = [
        c for c in checks if not c["ok"] and c.get("severity", "error") == "error"
    ]
    for item in checks:
        if item.get("severity") == "info":
            mark = "INFO"
        else:
            mark = "PASS" if item["ok"] else "FAIL"
        print(f"[{mark}] {item['name']} | {item['detail']}")
    print(f"\n{len(checks) - len(failed)}/{len(checks)} 通过（info 不阻断）")

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(
                {
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "overlay": args.overlay,
                    "namespace": args.namespace,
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
