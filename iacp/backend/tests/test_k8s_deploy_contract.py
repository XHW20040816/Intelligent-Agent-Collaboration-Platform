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
    patches = " ".join(str(item.get("patch", "")) for item in kustomization["patches"])
    assert "imagePullSecrets" in patches and "regcred" in patches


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


def test_kafka_replication_matches_broker_count():
    """副本因子必须与 broker 数量一致，不能"写了 3 副本实际只有 1 份"。

    两种错法都会让容错能力名存实亡，而且 Pod 都是 1/1 Ready：
    - 单 broker 却用默认 RF=3：建不出 __consumer_offsets，消费组永远拿不到
      coordinator（日志刷 GroupCoordinatorNotAvailableError，一条消息都不消费）；
    - 多 broker 却把 RF 钉成 1：杀一个 broker 分区就不可用，"三副本"只是清单里
      的一个数字。
    """
    sts = find_doc(BASE / "infra-dev" / "manifests.yaml", "StatefulSet", "kafka")
    replicas = sts["spec"]["replicas"]
    env = {item["name"]: item.get("value") for item in container_of(sts)["env"]}
    if replicas == 1:
        assert env.get("KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR") == "1"
        assert env.get("KAFKA_TRANSACTION_STATE_LOG_REPLICATION_FACTOR") == "1"
        assert env.get("KAFKA_TRANSACTION_STATE_LOG_MIN_ISR") == "1"
    else:
        assert replicas >= 3, "多副本至少要 3 个 broker，才能挂掉一个仍有多数派"
        assert env.get("KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR") == str(replicas)
        assert env.get("KAFKA_TRANSACTION_STATE_LOG_REPLICATION_FACTOR") == str(replicas)
        assert env.get("KAFKA_MIN_INSYNC_REPLICAS") == "2"
        # 少一个 broker 仍要能写：min ISR 必须小于副本数
        assert int(env.get("KAFKA_MIN_INSYNC_REPLICAS", "0")) < replicas


def test_kafka_brokers_can_reach_each_other():
    """broker 互访的两条前提：每 Pod 的稳定 DNS、以及放行 broker→broker 的策略。

    这两个都是单副本时完全看不出来的坑，改成三副本后表现为三个 broker 一起
    选不出 leader（"socket connection setup timeout"、"unable to register with
    the controller quorum"），而端口探测是通的，很容易误判成资源不足。
    """
    sts = find_doc(BASE / "infra-dev" / "manifests.yaml", "StatefulSet", "kafka")
    assert sts["spec"]["serviceName"] == "kafka-headless"

    headless = find_doc(BASE / "infra-dev" / "manifests.yaml", "Service", "kafka-headless")
    assert headless["spec"]["clusterIP"] == "None", "每个 broker 需要自己的 DNS 名字"
    assert headless["spec"].get("publishNotReadyAddresses") is True, (
        "启动中的副本也要能被解析，否则选主会互相等死"
    )

    container = container_of(sts)
    script = "\n".join(container.get("args") or [])
    assert "KAFKA_NODE_ID" in script and "KAFKA_ADVERTISED_LISTENERS" in script, (
        "node.id 与 advertised.listeners 必须逐 Pod 不同，靠 Pod 序号现算"
    )

    policies = list(
        yaml.safe_load_all((BASE / "networkpolicy.yaml").read_text(encoding="utf-8"))
    )
    intra = [
        doc
        for doc in policies
        if doc
        and doc["metadata"]["name"] == "iacp-kafka-intra"
        and doc["spec"]["podSelector"]["matchLabels"].get("app") == "kafka"
    ]
    assert intra, "缺少 broker 互通策略：数据面策略的 from 里没有 kafka，互访会被拒"
    ports = {p["port"] for p in intra[0]["spec"]["ingress"][0]["ports"]}
    assert {9092, 9093} <= ports, "副本拉取(9092)与 KRaft 选主(9093)都要放行"


def test_remote_release_script_uses_same_credentials_as_workflow():
    """凭据契约必须一致：脚本读的环境变量名与流水线注入的一致。

    否则"本地演练通过"只是演练了另一条路径，与真实发布无关。
    """
    deploy_wf = (WORKFLOWS / "deploy-k8s.yml").read_text(encoding="utf-8")
    assert "secrets.KUBE_CONFIG_B64" in deploy_wf
    script = (DEPLOY.parent.parent / "scripts" / "k8s_remote_release.py").read_text(
        encoding="utf-8"
    )
    assert "KUBE_CONFIG_B64" in script
    assert "KUBE_CONFIG" in script, "要兼容原始 kubeconfig 文本这个备选凭据"
    remote_wf = (WORKFLOWS / "k8s-runtime.yml").read_text(encoding="utf-8")
    assert "k8s_remote_release.py" in remote_wf, "远端发布演练要能在流水线里重跑"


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


def _release_module():
    """加载 scripts/k8s_release.py（脚本目录不是包，按路径导入）。"""
    import importlib.util
    import sys

    path = DEPLOY.parent.parent / "scripts" / "k8s_release.py"
    spec = importlib.util.spec_from_file_location("iacp_k8s_release", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["iacp_k8s_release"] = module
    spec.loader.exec_module(module)
    return module


def test_runtime_workflow_runs_pro_tests_with_real_dependencies():
    """主测试作业装的是 requirements.lock，AutoGen/CrewAI 不在里面。

    于是 ``importorskip`` 会把相关用例静默跳过，CI 全绿但一行都没跑。
    k8s-runtime 的镜像是用 INSTALL_PRO_EXTRAS=1 构建的，必须在那里把
    这些用例真跑一遍，否则"AutoGen 已实现"仍然停留在 import 层面。
    """
    runtime_wf = (WORKFLOWS / "k8s-runtime.yml").read_text(encoding="utf-8")
    assert "-k autogen" in runtime_wf, "要在带真依赖的镜像里跑 AutoGen 回归"
    assert "/app/tests/conftest.py" in runtime_wf


def test_image_preflight_runs_before_deploy_in_remote_drill():
    """远端演练必须先确认镜像可用，再发布。

    没有这一步时，离线节点上镜像拉不下来不会立刻报错：每个 Pod 卡在
    ImagePullBackOff，最后以"等待 postgres 就绪超时 600s"收场——
    错误信息指向数据库，真实原因是 registry 不可达，
    证据文件里留下的是误导性归因。
    """
    script = (DEPLOY.parent.parent / "scripts" / "k8s_remote_release.py").read_text(
        encoding="utf-8"
    )
    assert "preflight = preflight_images(" in script, "预检要真的被调用，不能只 import"
    assert script.index("preflight = preflight_images(") < script.index(
        "deploy(args.namespace"
    ), "镜像预检必须在 deploy 之前调用"
    assert "images_available" in script, "预检结果要作为一条断言进证据"


def test_image_preflight_normalizes_registry_prefix():
    """docker.io/library/x 与 x 视为同一镜像，否则每次都会误判"缺镜像"重载一遍。"""
    release = _release_module()
    assert release._normalize_ref("docker.io/library/redis:7-alpine") == "redis:7-alpine"
    assert release._normalize_ref("redis:7-alpine") == "redis:7-alpine"
    assert release._normalize_ref("docker.io/library/iacp-backend:local") == "iacp-backend:local"
    assert release._normalize_ref("ghcr.io/acme/app:sha-1") == "ghcr.io/acme/app:sha-1"


def test_kind_node_name_derived_from_context_only_for_kind():
    """只有 kind 上下文才推导节点名：真实集群上不该去 docker exec 一个不存在的容器。"""
    release = _release_module()
    assert release.kind_node_for_context("kind-iacp-remote") == "iacp-remote-control-plane"
    assert release.kind_node_for_context("kind-iacp") == "iacp-control-plane"
    assert release.kind_node_for_context("gke_prod_asia") == ""
    assert release.kind_node_for_context("") == ""


def test_required_images_come_from_rendered_manifest():
    """镜像清单必须取自 kustomize 渲染结果，而不是仓库里的字符串扫描。

    overlay 会改写 tag、patch 会塞进 sidecar——只有渲染后的 image 字段
    才是这一次发布真正会被拉取的集合。
    """
    release = _release_module()
    source = (DEPLOY.parent.parent / "scripts" / "k8s_release.py").read_text(encoding="utf-8")
    assert "kustomize" in source
    assert "startswith(\"image:\")" in source
    assert release.required_images.__doc__ and "渲染结果" in release.required_images.__doc__


def test_bad_release_uses_actual_container_name():
    """坏版本演练必须按容器名改镜像，不能拿 Deployment 名顶替。

    ``kubectl set image`` 的格式是 ``容器名=镜像``；容器名（api / websocket）
    与 Deployment 名（iacp-api / iacp-websocket）并不相同。写错的结果是
    "改镜像"这一步就报错退出，坏版本从未发出，而两条回滚断言仍然在
    一套没坏的系统上通过——演练全绿但回滚路径根本没跑。
    """
    script = (DEPLOY.parent.parent / "scripts" / "k8s_remote_release.py").read_text(
        encoding="utf-8"
    )
    assert 'jsonpath={.spec.template.spec.containers[0].name}' in script
    assert "f\"{container}={repo}:{BAD_TAG}\"" in script, "镜像要按容器名替换"
    assert 'rollback_exercised' in script, "坏版本没生效时要显式判失败，不能静默放行回滚断言"


# ─── 弹性：缩容窗口与节点容量 ──────────────────────────────────────────


def test_hpa_declares_scale_down_window():
    """缩容窗口必须在清单里显式声明，并且验证脚本读的是同一个值。

    吃默认值 300s 的问题是没人对它负责：改大改小都不会有人发现，而它决定了
    压测结束后多久回收副本（成本）与流量抖动时会不会反复横跳（稳定性）。
    "验证脚本自己写死一个 300"同样不行——清单改了、验证不跟着改，两边就漂了。
    """
    docs = [d for d in load_docs(BASE / "hpa.yaml") if d.get("kind") == "HorizontalPodAutoscaler"]
    assert docs, "hpa.yaml 里没有 HPA"
    for doc in docs:
        behavior = doc["spec"].get("behavior") or {}
        scale_down = behavior.get("scaleDown") or {}
        assert scale_down.get("stabilizationWindowSeconds", 0) >= 60, (
            f"HPA/{doc['metadata']['name']} 未声明缩容稳定窗口"
        )
        assert (behavior.get("scaleUp") or {}).get("stabilizationWindowSeconds") == 0, (
            "扩容应当立即生效：积压上来时等一个稳定窗口只会让人排队"
        )

    verify = (DEPLOY.parent.parent / "scripts" / "k8s_runtime_verify.py").read_text(encoding="utf-8")
    assert "stabilizationWindowSeconds" in verify, "验证脚本必须从 HPA 读取窗口，而不是写死"
    assert "hpa_scale_down" in verify, "只有扩容断言等于只验了一半"


def test_cluster_preflight_runs_before_deploy():
    """云端差异必须在 apply 之前判掉，而不是 10 分钟后报"等 postgres 超时"。"""
    deploy_wf = (WORKFLOWS / "deploy-k8s.yml").read_text(encoding="utf-8")
    assert "k8s_cluster_preflight.py" in deploy_wf
    assert deploy_wf.index("k8s_cluster_preflight.py") < deploy_wf.index(
        "k8s_release.py deploy"
    ), "体检必须在发布之前"
    runtime_wf = (WORKFLOWS / "k8s-runtime.yml").read_text(encoding="utf-8")
    assert "k8s_cluster_preflight.py" in runtime_wf, (
        "体检脚本必须有一处真跑过（kind 上），否则它只是没执行过的 YAML 旁边的一段代码"
    )
    remote = (DEPLOY.parent.parent / "scripts" / "k8s_remote_release.py").read_text(encoding="utf-8")
    assert "cluster_preflight" in remote, "凭据驱动的演练也必须走同一份体检"


def test_neo4j_managed_mode_is_expressed_in_prod():
    """托管 Neo4j 是生产形态：声明了托管，地址就不能还指向集群内 Service。"""
    cm = find_doc(OVERLAYS / "prod" / "kustomization.yaml", "Kustomization")
    patch_text = yaml.dump(cm, allow_unicode=True)
    assert "NEO4J_MANAGED" in patch_text and "NEO4J_URI" in patch_text, (
        "prod overlay 必须覆盖 Neo4j 形态：社区版没有因果集群，生产只能托管"
    )
    assert any("NEO4J_MANAGED" in str(doc) for doc in load_docs(BASE / "configmap.yaml"))


def test_neo4j_rebuild_uses_runtime_writer():
    """重建不能另写一套 Cypher：重建路径与运行路径一分叉，重建就等于造假。"""
    source = (DEPLOY.parent.parent / "scripts" / "neo4j_rebuild.py").read_text(encoding="utf-8")
    assert "sync_ontology_event" in source
    assert "MERGE (" not in source, "重建脚本不应自带 MERGE 语句"


def test_node_scale_job_uses_multinode_kind():
    """节点级扩容要真多节点：单节点集群里没有"补一个节点"这回事。"""
    runtime_wf = (WORKFLOWS / "k8s-runtime.yml").read_text(encoding="utf-8")
    assert "node-scale" in runtime_wf
    assert "k8s_node_scale.py" in runtime_wf
    kind_config = yaml.safe_load((DEPLOY / "test" / "kind-multinode.yaml").read_text(encoding="utf-8"))
    workers = [n for n in kind_config["nodes"] if n.get("role") == "worker"]
    assert len(workers) >= 2, "至少两个 worker 才能验证容量不足与扩容后分散"
    script = (DEPLOY.parent.parent / "scripts" / "k8s_node_scale.py").read_text(encoding="utf-8")
    assert "Insufficient" in script, "必须断言 Pending 的原因是容量不足，而不是别的"


def _validator_module():
    """加载 scripts/validate_manifests.py（脚本目录不是包，按路径导入）。"""
    import importlib.util
    import sys

    path = DEPLOY.parent.parent / "scripts" / "validate_manifests.py"
    spec = importlib.util.spec_from_file_location("iacp_validate_manifests", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["iacp_validate_manifests"] = module
    spec.loader.exec_module(module)
    return module


def test_manifest_validator_skips_kind_cluster_config_but_still_reports_errors(tmp_path):
    """kind 集群编排文件不是 workload，但"跳过"不能变成放行的后门。

    实际翻车过一次：新增 test/kind-multinode.yaml（apiVersion=kind.x-k8s.io，
    由 kind 自己解析、没有 metadata）后，静态校验在 CI 里报
    "缺少字段 ['metadata']" —— 一个真清单都没错，却把 main 打成红的。
    修法是按 apiVersion 分组放行，同时保留对真错误的断言；否则下次有人把
    真清单写坏，也可能被"跳过"吞掉。
    """
    validator = _validator_module()

    kind_cfg = tmp_path / "kind-multinode.yaml"
    kind_cfg.write_text(
        "apiVersion: kind.x-k8s.io/v1alpha4\nkind: Cluster\nnodes:/n  - role: worker\n",
        encoding="utf-8",
    )
    errors, skipped = validator.validate_file(kind_cfg)
    assert errors == [], f"kind 集群配置被误判成 workload: {errors}"
    assert skipped == 1

    broken = tmp_path / "broken.yaml"
    broken.write_text("apiVersion: v1\nkind: ConfigMap\n", encoding="utf-8")
    errors, skipped = validator.validate_file(broken)
    assert errors and "metadata" in errors[0], "缺 metadata 的真清单必须报错"
    assert skipped == 0


def test_manifest_validator_passes_on_repo_tree():
    """CI 的静态校验步骤必须在这里也过一遍。

    deploy-config 与主测试分开跑时，清单树被改坏只会红那个作业、主测试仍绿；
    放在这里，PR 阶段就能发现。
    """
    validator = _validator_module()
    assert validator.main(["validate_manifests.py", str(DEPLOY)]) == 0


# ─── Agent 侧 Pro 依赖：装了才谈得上跑 ────────────────────────────


def test_agents_image_installs_pro_extras_by_default():
    """Agent 镜像默认装 Pro 依赖，与 backend 镜像相反。

    缺 crewai 时 Doc Agent 的 CrewAI 入口只在 import 那行失败、静默返回 None，
    外部看到的是"文档照常生成"，整条四阶段流水线一次都没跑。所以这里断言的是
    "默认值必须是 1"，而不是"支持这个 build-arg"。
    """
    dockerfile = (Path(__file__).resolve().parents[2] / "agents" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "ARG INSTALL_PRO_EXTRAS=1" in dockerfile, "Agent 镜像必须默认安装 Pro 依赖"
    assert "requirements-pro.txt" in dockerfile
    assert "requirements-base-constraints.txt" in dockerfile, (
        "Pro 依赖会抬升基础包版本，必须带约束安装"
    )
    # 装依赖必须在拷代码之前，否则任何代码改动都会让这层缓存失效（重装 5 分钟）
    assert dockerfile.index("requirements-pro.txt") < dockerfile.index("COPY agents ./agents")


def test_orchestrator_does_not_disable_crewai_in_proxy_mode():
    """代理模式不再把 CrewAI 关掉：令牌足以让 Agent 构造 LLM。"""
    source = "\n".join(
        p.read_text(encoding="utf-8")
        for p in sorted(
            (Path(__file__).resolve().parents[1] / "app" / "core" / "execution_engine").glob("*.py")
        )
    )
    assert '["pro_crewai_enabled"] = False' not in source, (
        "代理模式下写死 pro_crewai_enabled=False，等于把 CrewAI 分支整段关掉"
    )
    assert '["pro_crewai_enabled"] = settings.pro_crewai_enabled' in source


def test_agents_deployment_does_not_override_crewai_flag():
    """Agent 工作负载通过 envFrom 拿到 PRO_CREWAI_ENABLED；不能在这里再次压成 false。"""
    agents = find_doc(BASE / "agents.yaml", "Deployment", "iacp-agents")
    container = container_of(agents)
    overrides = {item.get("name"): item.get("value") for item in container.get("env") or []}
    assert overrides.get("PRO_CREWAI_ENABLED") != "false", (
        "Agent 侧把开关压成 false，镜像装了 CrewAI 也进不去"
    )
    assert any(
        (ref.get("configMapRef") or {}).get("name") == "iacp-config"
        for ref in container.get("envFrom") or []
    ), "Agent 必须从 iacp-config 继承 Pro 开关"


def test_openai_compat_endpoint_is_routed():
    """新端点必须真的挂在 /api/v1/llm 下，否则 Agent 指过去就是 404。"""
    from app.api.v1 import llm_proxy

    paths = {route.path for route in llm_proxy.router.routes}
    assert "/llm/v1/chat/completions" in paths, (
        "Agent 侧的 base_url 拼的是 {PLATFORM_URL}/llm/v1，路径对不上就是 404"
    )
    assert "/llm/chat" in paths, "原有简化端点要继续可用"


def test_proxy_token_ttl_covers_crewai_four_stages():
    """Agent 侧的模型代理令牌要撑得过四阶段流水线。

    Doc Agent 的 CrewAI 是提纲→正文→审查→修订四次串行模型调用；令牌中途失效
    只表现为"流水线失败、回退单次调用"，外部看任务照样 completed。默认 900s
    对长文档偏紧，所以在清单里显式给 1800s —— 这条断言防的是有人把配置删了
    又退回默认值，而且删了不会有任何报错。
    """
    cm = find_doc(BASE / "configmap.yaml", "ConfigMap", "iacp-config")
    ttl = int((cm.get("data") or {}).get("AGENT_LLM_PROXY_TOKEN_TTL", "0"))
    assert ttl >= 1800, f"AGENT_LLM_PROXY_TOKEN_TTL={ttl}，撑不过四阶段文档流水线"


@pytest.mark.parametrize("worker_name", ["flash-worker", "pro-worker"])
def test_dispatching_workers_receive_all_dispatch_secrets(worker_name: str):
    """Worker 自己就是编排器：缺任何一把钥匙都不会启动失败，只会静默降级。

    真实故障现场：pro-worker 没注入 ENCRYPTION_KEY / JWT_SECRET_KEY /
    AGENT_TOKEN，于是注册模型的 api_key 解不开、/task 请求不带令牌拿到 401，
    引擎把 401 当"Agent 不可用"转 LLM 兜底 —— 任务仍显示 completed，
    但 CrewAI 一次都没跑。这个坑只有在清单里把钥匙钉死才不会再踩。
    """
    doc = find_doc(BASE / "workers.yaml", "Deployment", worker_name)
    env = {
        item["name"]: item
        for item in container_of(doc).get("env", [])
        if isinstance(item, dict) and "name" in item
    }
    for key in ("JWT_SECRET_KEY", "ENCRYPTION_KEY", "AGENT_TOKEN", "AGENT_TASK_TOKEN"):
        assert key in env, f"{worker_name} 缺少 {key}，派单/模型代理会静默降级"
        ref = (env[key].get("valueFrom") or {}).get("secretKeyRef") or {}
        assert ref.get("name") == "iacp-secrets" and ref.get("key") == key


def test_mock_llm_fixture_can_drive_intent_and_count_calls():
    """端到端验证的夹具要能回合法规划 JSON，并暴露阶段调用计数。"""
    text = (DEPLOY / "test/mock-llm.yaml").read_text(encoding="utf-8")
    assert "意图解析引擎" in text, "意图解析要拿可 json.loads 的规划，散文会让意图 failed"
    assert '"chat_completions": n' in text, "没有 /stats 就无法断言四阶段真的调了模型"
    # 分支顺序决定四个阶段拿到的是各自文本还是全被"提纲"抢走
    assert text.index('if "修订" in t') < text.index('if "审查" in t') < text.index(
        'if "提纲" in t'
    ), "mock-llm 的阶段分支顺序错会让四阶段全返回提纲"


def test_runtime_verify_has_orchestrator_scenario():
    """端到端派发必须进 all，否则 CI 仍只证明 Agent 入口能跑。"""
    script = (Path(__file__).resolve().parents[2] / "scripts/k8s_runtime_verify.py").read_text(
        encoding="utf-8"
    )
    assert '"orchestrator", "all"' in script
    assert "if args.scenario in {\"orchestrator\", \"all\"}:" in script
    workflow = (Path(__file__).resolve().parents[3] / ".github/workflows/k8s-runtime.yml").read_text(
        encoding="utf-8"
    )
    assert "编排器端到端" in workflow, "CI 步骤名要写明覆盖编排器链路"


def test_orchestrator_probe_waits_for_agent_registration():
    """全新集群 Agent 靠心跳自注册，探针必须等，不能查一次就判失败。

    本地集群 Agent 早已注册，所以这个竞态只在 CI 全新集群暴露过：
    agents=[] 导致意图解析拿不到模型配置，探针 2/6 直接失败。
    """
    probe = (Path(__file__).resolve().parents[2] / "scripts/orchestrator_e2e_probe.py").read_text(
        encoding="utf-8"
    )
    assert "AGENT_REGISTER_WAIT_SECONDS" in probe, "必须有 Agent 注册等待窗口"
    assert "await asyncio.sleep(AGENT_REGISTER_POLL_SECONDS)" in probe, "必须轮询等待心跳"
    assert "while True:" in probe
    # 没等到 Agent 就提前退出，避免级联无意义失败
    assert "if not agent:" in probe and "return 1" in probe
    runtime = (Path(__file__).resolve().parents[2] / "scripts/k8s_runtime_verify.py").read_text(
        encoding="utf-8"
    )
    assert "PROBE_AGENT_WAIT_SECONDS" in runtime, "CI 要把等待窗口传进 Pod"
