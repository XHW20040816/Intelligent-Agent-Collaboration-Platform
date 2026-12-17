"""用 kubeconfig 凭据驱动一次完整发布，并在失败时回滚。

``deploy-k8s.yml`` 有一个无法靠静态检查证明的前提：**凭据能把 kubectl 指向
目标集群**。这一步如果只存在于 workflow 的 ``run:`` 块里，本地既跑不了、仓库
里也留不下执行痕迹，"部署流水线可执行"就只是一句声明。

本脚本复刻流水线的凭据与发布顺序，任何集群都可以用它做一次演练：

1. 解码 ``KUBE_CONFIG_B64``（或 ``KUBE_CONFIG``）到独立的 KUBECONFIG 文件——
   用独立文件而不是复用 ``~/.kube/config``，才能证明"只凭一段 base64 就能
   驱动另一个集群"，而不是偷偷用了本机现有上下文；
2. 建命名空间（空集群上第一次部署）；
3. 调用 ``k8s_release.deploy`` 发布（与 workflow 同一份实现）；
4. 调用 ``k8s_verify.py`` 在集群内做运行态断言；
5. 故意发一个不存在的镜像 tag，断言发布**失败**（这是回滚的前置条件）；
6. 调用 ``k8s_release.rollback`` 回滚，核对镜像真的回到发布成功后的版本。

只依赖 kubectl 与 kustomize，不引入 kubernetes Python 客户端。
"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from k8s_cluster_preflight import scenario as cluster_preflight
from k8s_release import (
    ReleaseError,
    current_images,
    deploy,
    kubectl,
    preflight_images,
    rollback,
    wait_rollout,
)
from k8s_verify import ClusterError, check

BAD_TAG = "sha-0000000000ff"


def _decode_kubeconfig(args: argparse.Namespace) -> tuple[str, str]:
    """按流水线的顺序取凭据：B64 → 原始文本 → 文件。返回（内容，来源说明）。"""
    b64 = ""
    if args.kubeconfig_b64:
        b64 = args.kubeconfig_b64
    elif args.kubeconfig_b64_env:
        b64 = os.environ.get(args.kubeconfig_b64_env, "")
    if b64:
        try:
            text = base64.b64decode(b64, validate=False).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise ReleaseError(f"KUBE_CONFIG_B64 解码失败: {exc}") from exc
        return text, f"base64 环境变量 {args.kubeconfig_b64_env}"

    raw = os.environ.get("KUBE_CONFIG", "")
    if raw:
        return raw, "原始 kubeconfig 环境变量 KUBE_CONFIG"
    if args.kubeconfig_file:
        return Path(args.kubeconfig_file).read_text(encoding="utf-8"), "kubeconfig 文件"
    raise ReleaseError(
        "缺少集群凭据：设置 KUBE_CONFIG_B64 / KUBE_CONFIG，或用 --kubeconfig-file 指定"
    )


def _isolate_kubeconfig(text: str) -> Path:
    """把凭据写到临时 KUBECONFIG，供后续所有 kubectl 使用。"""
    if "clusters:" not in text:
        raise ReleaseError("kubeconfig 内容里没有 clusters 段，凭据可能不是 kubeconfig")
    tmpdir = Path(tempfile.mkdtemp(prefix="iacp-kubeconfig-"))
    path = tmpdir / "config"
    path.write_text(text, encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:  # pragma: no cover - Windows 上 chmod 语义有限
        pass
    os.environ["KUBECONFIG"] = str(path)
    # 显式清掉可能把 kubectl 拽回默认上下文的变量
    os.environ.pop("KUBECTL_CONTEXT", None)
    return path


def _ensure_namespace(namespace: str) -> bool:
    proc = subprocess.run(
        ["kubectl", "create", "namespace", namespace],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    # 已存在（AlreadyExists）也算成功：重复发布不能因为命名空间存在就失败
    return proc.returncode == 0 or "AlreadyExists" in proc.stderr


def _break_one_deployment(namespace: str, name: str, timeout: int) -> tuple[bool, str]:
    """把某个 Deployment 指向不存在的 tag，确认它真的发布失败。

    ``kubectl set image`` 的语法是 ``容器名=镜像``，容器名不保证等于
    Deployment 名（这里是 api / websocket 之类）。写死成 Deployment 名会在
    "改镜像"这一步就报错，演练于是**从来没真的发出过坏版本**，
    后面那两条回滚断言就成了对着没坏的系统自证清白。
    """
    container = kubectl(
        "get",
        "deploy",
        name,
        "-n",
        namespace,
        "-o",
        "jsonpath={.spec.template.spec.containers[0].name}",
        check=False,
    ).strip()
    if not container:
        return False, f"Deployment {name} 不存在或没有容器"
    repo = current_images(namespace).get(name, "").rsplit(":", 1)[0]
    if not repo:
        return False, f"读不到 {name} 当前镜像，无法构造坏 tag"

    proc = subprocess.run(
        [
            "kubectl",
            "set",
            "image",
            f"deployment/{name}",
            f"{container}={repo}:{BAD_TAG}",
            "-n",
            namespace,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return False, f"改镜像失败: {proc.stderr.strip()[:200]}"

    deadline = time.time() + timeout
    reason = ""
    while time.time() < deadline:
        status = subprocess.run(
            [
                "kubectl",
                "rollout",
                "status",
                f"deployment/{name}",
                "-n",
                namespace,
                "--timeout=10s",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if status.returncode != 0:
            reason = (status.stdout or status.stderr).strip().splitlines()[-1][:200]
            # 再确认一下确实是拉镜像失败，而不是别的原因（比如被驱逐）
            pods = subprocess.run(
                [
                    "kubectl",
                    "get",
                    "pods",
                    "-n",
                    namespace,
                    "-l",
                    f"app={name}",
                    "-o",
                    "jsonpath={range .items[*]}{.status.containerStatuses[0].state}"
                    ".waiting.reason}{\"\\n\"}{end}",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).stdout
            if "ImagePull" in pods or "ErrImage" in pods or "InvalidImage" in pods:
                return True, f"发布失败且原因为拉镜像: {reason}（{pods.strip()[:80]}）"
            return True, f"发布失败: {reason}"
        time.sleep(5)
    return False, f"{timeout}s 内没有观察到失败，坏镜像居然发布成功了"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="以 kubeconfig 驱动一次发布 + 失败回滚")
    parser.add_argument("--namespace", default="iacp")
    parser.add_argument("--overlay", default="deploy/k8s/overlays/local")
    parser.add_argument("--kubeconfig-b64-env", default="KUBE_CONFIG_B64")
    parser.add_argument("--kubeconfig-b64", default="")
    parser.add_argument("--kubeconfig-file", default="")
    parser.add_argument(
        "--break-target",
        default="iacp-api",
        help="故意发坏版本的 Deployment（空字符串表示跳过该步）",
    )
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument(
        "--no-preload",
        action="store_true",
        help="只检查镜像不预载（真实远端集群用）",
    )
    parser.add_argument(
        "--kind-node",
        default="",
        help="kind 节点容器名，默认按上下文推导（kind-xxx → xxx-control-plane）",
    )
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv[1:])

    if not shutil.which("kubectl"):
        print("未找到 kubectl")
        return 2

    checks: list[dict[str, Any]] = []
    evidence: dict[str, Any] = {
        "namespace": args.namespace,
        "overlay": args.overlay,
    }
    try:
        text, origin = _decode_kubeconfig(args)
        checks.append(check("credential_loaded", True, f"凭据来源: {origin}"))

        path = _isolate_kubeconfig(text)
        checks.append(
            check(
                "kubeconfig_isolated",
                os.environ.get("KUBECONFIG") == str(path),
                f"KUBECONFIG 指向独立文件，不落 ~/.kube/config: {path}",
            )
        )

        context = kubectl("config", "current-context").strip()
        server = kubectl("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}")
        evidence["context"] = context
        evidence["server"] = server.strip()
        checks.append(
            check("cluster_reachable", True, f"context={context} server={server.strip()}")
        )

        created = _ensure_namespace(args.namespace)
        checks.append(
            check("namespace_ready", created, f"命名空间 {args.namespace} 可用")
        )

        # 集群体检：默认 StorageClass、容量、镜像凭据、占位符、Neo4j 形态。
        # 这些差异在云端不会以"环境错"报出来，而是让 PVC 一直 Pending、
        # Pod 全员 ImagePullBackOff——所以在 apply 之前先问清楚。
        try:
            pre_checks = cluster_preflight(args.overlay, args.namespace)
        except Exception as exc:  # noqa: BLE001 - 体检失败本身要进证据
            pre_checks = [
                check(
                    "cluster_preflight",
                    False,
                    f"体检无法执行: {type(exc).__name__}: {exc}",
                )
            ]
        evidence["cluster_preflight"] = pre_checks
        pre_failed = [c for c in pre_checks if not c["ok"]]
        checks.append(
            check(
                "cluster_preflight",
                not pre_failed,
                f"{len(pre_checks) - len(pre_failed)}/{len(pre_checks)} 项通过"
                + (
                    ""
                    if not pre_failed
                    else "；不通过: " + ", ".join(c["name"] for c in pre_failed)
                ),
            )
        )

        # 镜像必须在节点上可用：否则后面只会看到"等 postgres 超时"，把环境问题
        # 伪装成发布逻辑问题。kind 上下文下缺的镜像从本机 docker 预载。
        preflight = preflight_images(
            args.overlay,
            context=context.strip(),
            preload=not args.no_preload,
            node=args.kind_node,
        )
        evidence["images"] = preflight
        if preflight["skipped"]:
            detail = f"{preflight['reason']}（需要 {len(preflight['required'])} 个镜像）"
        else:
            detail = (
                f"节点 {preflight['kind_node']}：需要 {len(preflight['required'])} 个，"
                f"本次预载 {len(preflight['loaded'])} 个"
                f"（{', '.join(preflight['loaded']) or '无'}），"
                f"仍缺 {len(preflight['missing_after'])} 个"
                f"（{', '.join(preflight['missing_after']) or '无'}）"
            )
        checks.append(check("images_available", not preflight["missing_after"], detail))
        if preflight["missing_after"]:
            raise ReleaseError(
                "节点上缺少镜像且无法从本机 docker 预载: "
                + ", ".join(preflight["missing_after"])
                + "；继续发布会卡在 ImagePullBackOff（表现为等待中间件超时）"
            )

        # 空集群上第一次部署，与 workflow 的第一步完全一致
        result = deploy(args.namespace, args.overlay, args.timeout)
        good_images = result["images"] or current_images(args.namespace)
        evidence["deployed_images"] = good_images
        checks.append(
            check(
                "deploy_completed",
                bool(good_images),
                f"发布完成，镜像: {json.dumps(good_images, ensure_ascii=False)[:400]}",
            )
        )

        verify = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).with_name("k8s_verify.py")),
                "--namespace",
                args.namespace,
                "--timeout",
                str(args.timeout),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        tail = (verify.stdout or verify.stderr).strip().splitlines()
        checks.append(
            check(
                "cluster_verify_passed",
                verify.returncode == 0,
                f"k8s_verify.py 退出码 {verify.returncode}；{tail[-1] if tail else '无输出'}",
            )
        )

        if args.break_target:
            failed, detail = _break_one_deployment(
                args.namespace, args.break_target, max(120, args.timeout // 3)
            )
            checks.append(check("bad_release_failed", failed, detail))

            if not failed:
                # 坏版本没发出去，就没有"坏"可回滚：此时跑 rollback 只会
                # 对着一套本来就正常的系统自证清白，两条断言都是假绿。
                checks.append(
                    check(
                        "rollback_exercised",
                        False,
                        "跳过回滚断言：坏版本未生效，回滚无可验证的对象",
                    )
                )
                raise ReleaseError(f"坏版本未能生效（{detail}），回滚路径未被验证")

            rolled = rollback(args.namespace, good_images, args.timeout)
            evidence["rollback"] = rolled
            checks.append(
                check(
                    "rollback_restored",
                    not rolled["mismatched"],
                    f"回滚结果: undone={rolled['undone']} 不一致={rolled['mismatched']}",
                )
            )
            wait_rollout(args.namespace, list(good_images), args.timeout)
            final = current_images(args.namespace)
            checks.append(
                check(
                    "rollback_images_match",
                    all(final.get(k) == v for k, v in good_images.items()),
                    f"回滚后镜像: {json.dumps(final, ensure_ascii=False)[:400]}",
                )
            )
    except (ReleaseError, ClusterError) as exc:
        print(f"演练中断: {exc}")
        checks.append(check("remote_release_completed", False, str(exc)[:400]))

    failed = [c for c in checks if not c["ok"]]
    for item in checks:
        print(f"[{'PASS' if item['ok'] else 'FAIL'}] {item['name']}: {item['detail']}")

    evidence.update(
        {
            "passed": len(checks) - len(failed),
            "failed": len(failed),
            "checks": checks,
        }
    )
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
