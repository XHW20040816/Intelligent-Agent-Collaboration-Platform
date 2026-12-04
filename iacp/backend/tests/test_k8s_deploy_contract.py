"""Kubernetes 部署契约测试。

清单能通过 YAML 解析不等于能部署：这批测试盯住"改坏不会立刻报错、
上线才炸"的几处契约——探针口径、镜像可替换、overlay 差异边界、
流水线必需步骤。全部是静态断言，不需要集群，能在 CI 的主测试里跑。

真实集群上的运行态验证由 ``iacp/scripts/k8s_verify.py`` 与 CI 的
``k8s-cluster`` job 负责，两者互补：这里防"改错"，那里证"跑得起来"。
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

DEPLOY = Path("../deploy/k8s")
BASE = DEPLOY / "base"
OVERLAYS = DEPLOY / "overlays"
WORKFLOWS = Path("../../.github/workflows")


def load_docs(path: Path) -> list[dict]:
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


def find_doc(path: Path, kind: str, name: str | None = None) -> dict:
    for doc in load_docs(path):
        if doc.get("kind") != kind:
            continue
        if name is None or doc.get("metadata", {}).get("name") == name:
            return doc
    raise AssertionError(f"{path.name} 中缺少 {kind}/{name or '*'}")


def container_of(doc: dict) -> dict:
    return doc["spec"]["template"]["spec"]["containers"][0]


# ─── 探针口径 ────────────────────────────────────────────────────────


@pytest.mark.parametrize("filename", ["api.yaml", "websocket.yaml"])
def test_http_workload_liveness_does_not_check_dependencies(filename: str):
    """liveness 必须指向 /health/live：查依赖会让数据库抖动变成全体重启。"""
    container = container_of(find_doc(BASE / filename, "Deployment"))
    live = container["livenessProbe"]["httpGet"]["path"]
    ready = container["readinessProbe"]["httpGet"]["path"]
    assert live == "/health/live"
    assert ready == "/health/ready"


def test_api_has_startup_probe_and_graceful_termination():
    """慢启动不该被 liveness 杀掉；滚动发布要有排水时间。"""
    deployment = find_doc(BASE / "api.yaml", "Deployment")
    pod_spec = deployment["spec"]["template"]["spec"]
    assert pod_spec["terminationGracePeriodSeconds"] >= 30
    assert container_of(deployment)["startupProbe"]["httpGet"]["path"] == "/health/live"
    pre_stop = container_of(deployment)["lifecycle"]["preStop"]["exec"]["command"]
    assert "sleep" in " ".join(pre_stop)


def test_workers_readiness_uses_heartbeat_script():
    """`kill -0 1` 只能证明 PID 存活；事件循环卡死时心跳才会停。"""
    for doc in load_docs(BASE / "workers.yaml"):
        if doc.get("kind") != "Deployment":
            continue
        container = container_of(doc)
        command = " ".join(container["readinessProbe"]["exec"]["command"])
        assert "worker_healthcheck.py" in command, doc["metadata"]["name"]
        assert doc["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] >= 60


def test_api_injects_pod_name_for_instance_identity():
    """多副本滚动期间，日志要能归因到具体 Pod。"""
    deployment = find_doc(BASE / "api.yaml", "Deployment")
    env = {item["name"]: item for item in container_of(deployment)["env"]}
    assert env["POD_NAME"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.name"


# ─── 镜像可替换 ──────────────────────────────────────────────────────


def test_base_declares_image_transformer_entries():
    """没有 images 条目，流水线就无法用 kustomize edit set image 注入 sha tag。"""
    kustomization = find_doc(BASE / "kustomization.yaml", "Kustomization")
    names = {item["name"] for item in kustomization.get("images", [])}
    assert {"iacp-backend", "iacp-agents", "iacp-web"} <= names


def test_prod_overlay_uses_registry_and_pull_secret():
    kustomization = find_doc(OVERLAYS / "prod" / "kustomization.yaml", "Kustomization")
    images = {item["name"]: item for item in kustomization["images"]}
    assert images["iacp-backend"]["newName"].startswith("registry.")
    # 私有仓库必须注入 imagePullSecrets，否则 Pod 卡在 ImagePullBackOff
    patch = kustomization["patches"][0]["patch"]
    assert "imagePullSecrets" in patch and "regcred" in patch


def test_local_overlay_adapts_to_kind_constraints():
    """kind 默认 StorageClass 只支持 RWO，且没有 metrics-server。"""
    kustomization = find_doc(OVERLAYS / "local" / "kustomization.yaml", "Kustomization")
    resources = " ".join(kustomization["resources"])
    assert "infra-dev" in resources, "本地需要集群内中间件"
    patches = " ".join(str(item.get("patch", "")) for item in kustomization["patches"])
    assert "ReadWriteOnce" in patches
    assert "maxReplicas" in patches


def test_prod_overlay_never_bundles_demo_infrastructure():
    kustomization = find_doc(OVERLAYS / "prod" / "kustomization.yaml", "Kustomization")
    assert "infra-dev" not in " ".join(kustomization["resources"])


# ─── 流水线 ─────────────────────────────────────────────────────────


def test_images_workflow_pushes_immutable_tags():
    workflow = yaml.safe_load((WORKFLOWS / "images.yml").read_text(encoding="utf-8"))
    assert "packages" in workflow["permissions"]
    job = workflow["jobs"]["build"]
    step_names = " ".join(step.get("name", "") for step in job["steps"])
    assert "推送" in step_names
    build_step = next(s for s in job["steps"] if s.get("uses", "").startswith("docker/build-push"))
    assert "sha" in build_step["with"]["tags"]


def test_deploy_workflow_verifies_and_rolls_back():
    workflow = yaml.safe_load((WORKFLOWS / "deploy-k8s.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["deploy"]["steps"]
    text = "\n".join(str(step.get("run", "")) for step in steps)
    assert "kustomize edit set image" in text, "必须注入不可变 tag"
    # apply/等迁移/回滚都在 scripts/k8s_release.py 里，workflow 只负责调用：
    # 这样 kind 上的回滚回归与生产发布跑的是同一份实现。
    assert "k8s_release.py deploy" in text
    assert "k8s_release.py rollback" in text
    assert "k8s_verify.py" in text, "发布后必须在集群内验证"
    assert any(step.get("if") == "failure()" for step in steps), "失败要有回滚"


def test_ci_runs_real_cluster_job():
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    job = ci["jobs"].get("k8s-cluster")
    assert job is not None, "CI 缺少 kind 真实集群 job"
    text = " ".join(
        str(step.get("run", "")) + str(step.get("uses", "")) for step in job["steps"]
    )
    assert "kind-action" in text
    assert "kind load docker-image" in text
    assert "k8s_verify.py" in text


# ─── 真集群才会暴露的配置矛盾 ─────────────────────────────────────
# 以下四组都来自 kind 实跑时的失败，静态 YAML 校验（validate_manifests.py）
# 看不出来：它们单看每个字段都合法，组合起来才崩。


def test_api_memory_budget_can_hold_declared_workers():
    """worker 数 × 单 worker 常驻内存必须落在 limits 之内，否则 OOMKilled(137)。

    实测单 worker（torch + chromadb）约 1.3Gi；2Gi 上限配 4 worker 必崩，
    而且日志只停在 "Started parent process"，只能靠 lastState 的 OOMKilled 定位。
    """
    config = find_doc(BASE / "configmap.yaml", "ConfigMap", "iacp-config")
    workers = int(config["data"]["WEB_CONCURRENCY"])
    for filename in ("api.yaml", "websocket.yaml"):
        limits = find_doc(BASE / filename, "Deployment")["spec"]["template"]["spec"][
            "containers"
        ][0]["resources"]["limits"]
        memory_gi = int(limits["memory"].rstrip("Gi"))
        assert workers * 1.5 <= memory_gi, (
            f"{filename}: {workers} worker 至少需要 {workers * 1.5}Gi，当前 limits={limits['memory']}"
        )


def test_agents_neutralises_inherited_web_concurrency():
    """configMap 的 WEB_CONCURRENCY 会经 envFrom 灌进 agents。

    agents 内部用 `uvicorn.run(app_object)`，uvicorn 读到 WEB_CONCURRENCY>1 就要求
    app 是 import string，直接 SystemExit(1)，5 个 Agent 全部起不来。
    """
    deployment = find_doc(BASE / "agents.yaml", "Deployment")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["envFrom"], "预期仍通过 envFrom 继承 configMap"
    env = {item["name"]: item.get("value") for item in container["env"]}
    assert env.get("WEB_CONCURRENCY") == "1", "agents 必须显式把 WEB_CONCURRENCY 覆盖成 1"


def test_demo_neo4j_avoids_service_link_env_pollution():
    """neo4j 官方镜像把所有 NEO4J_ 前缀变量当配置项。

    kubelet 会为同名 Service 注入 NEO4J_PORT_7687_TCP_PORT，加上 NEO4J_PASSWORD，
    strict validation 直接判非法 setting 退出，因此必须关掉 Service 变量注入、
    并且只用 NEO4J_AUTH 传凭据。
    """
    sts = find_doc(BASE / "infra-dev" / "manifests.yaml", "StatefulSet", "neo4j")
    pod_spec = sts["spec"]["template"]["spec"]
    assert pod_spec.get("enableServiceLinks") is False
    env_names = {item["name"] for item in pod_spec["containers"][0]["env"]}
    assert "NEO4J_AUTH" in env_names
    assert not {"NEO4J_PASSWORD", "NEO4J_USER"} & env_names, (
        "这两个变量会被 neo4j 当成配置项，凭据只经 NEO4J_AUTH 传"
    )


def test_web_runs_unprivileged_on_high_port():
    """非 root 容器绑不了 80，也没有 CAP_CHOWN 去改 nginx 临时目录属主。"""
    deployment = find_doc(BASE / "frontend.yaml", "Deployment")
    pod_security = deployment["spec"]["template"]["spec"]["securityContext"]
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert pod_security.get("runAsNonRoot") is True
    assert container["ports"][0]["containerPort"] == 8080
    caps = container["securityContext"]["capabilities"]
    assert caps["drop"] == ["ALL"]
    assert "NET_BIND_SERVICE" not in caps.get("add", []), (
        "已改非特权端口，不应再放行绑特权端口的能力"
    )
    service = find_doc(BASE / "frontend.yaml", "Service", "iacp-web")
    assert service["spec"]["ports"][0]["targetPort"] == 8080


def test_single_broker_kafka_lowers_internal_topic_replication():
    """单 broker 必须把内部主题副本因子降到 1。

    Kafka 的 offsets.topic.replication.factor 默认是 3，单节点建不出
    __consumer_offsets，消费组永远拿不到 coordinator；表现是 Worker 日志刷
    GroupCoordinatorNotAvailableError、消息一条都不消费，而 Pod 依然 1/1 Ready、
    就绪探针照常通过——只有真灌消息才看得出来。
    """
    sts = find_doc(BASE / "infra-dev" / "manifests.yaml", "StatefulSet", "kafka")
    replicas = sts["spec"]["replicas"]
    env = {item["name"]: item.get("value") for item in container_of(sts)["env"]}
    if replicas == 1:
        assert env.get("KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR") == "1"
        assert env.get("KAFKA_TRANSACTION_STATE_LOG_REPLICATION_FACTOR") == "1"
        assert env.get("KAFKA_TRANSACTION_STATE_LOG_MIN_ISR") == "1"


def test_release_logic_is_shared_by_workflow_and_runtime_check():
    """部署/回滚必须走同一份脚本。

    如果发布逻辑只写在 workflow 的 run: 块里，本地与 kind 上的回滚验证就无法
    复用同一实现，"回滚跑通过"只是一句口头结论。
    """
    deploy_wf = (WORKFLOWS / "deploy-k8s.yml").read_text(encoding="utf-8")
    assert "scripts/k8s_release.py deploy" in deploy_wf
    assert "scripts/k8s_release.py rollback" in deploy_wf
    runtime_wf = (WORKFLOWS / "k8s-runtime.yml").read_text(encoding="utf-8")
    assert "k8s_runtime_verify.py all" in runtime_wf
    assert "k8s_release.py deploy" in runtime_wf
