"""集群侧一次性引导：命名空间、iacp-secrets、私有仓库 regcred。

以前这三件事只写在 deploy-k8s.yml 的注释里，靠人工执行；漏一项的后果分别是
"命名空间不存在"、"Pod 起来但功能随机失败"、"全员 ImagePullBackOff"。
本脚本把它们变成部署前固定一步，并且是幂等的（可重复执行）。

关键约束：ENCRYPTION_KEY 用于加密 Agent API Key，**多副本必须完全一致**。
因此脚本不会随机生成新密钥覆盖已有 Secret——发现指纹变化时直接拒绝，
除非显式传 `--allow-key-rotation`（轮换意味着旧密文需要迁移）。

用法：
    bash iacp/scripts/gen-iacp-secrets.sh        # 产出 ./IACP_SECRETS_ENV
    python iacp/scripts/k8s_bootstrap.py --namespace iacp --env-file ./IACP_SECRETS_ENV \
        --registry ghcr.io --registry-user <user> --registry-token <PAT>

CI 中由 secrets.IACP_SECRETS_ENV 提供 env 文本，写入临时文件后调用本脚本。
只读输出指纹，不打印任何密钥值。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REQUIRED_KEYS = (
    "DATABASE_URL",
    "POSTGRES_PASSWORD",
    "JWT_SECRET_KEY",
    "ENCRYPTION_KEY",
    # 生产启动 fail-fast 要求非空：缺失时 API/迁移 Job 会直接退出，
    # 在引导阶段拦比在集群里 CrashLoop 更容易定位。
    "BOOTSTRAP_ADMIN_TOKEN",
    # 首次注册与任务下发用；iacp-agents 通过 secretKeyRef 引用，缺失则起不来。
    "AGENT_TOKEN",
    "AGENT_TASK_TOKEN",
)
FP_ANNOTATION = "iacp.io/encryption-key-sha256"


def kubectl(*args: str, stdin: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["kubectl", *args],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} 失败: {proc.stderr.strip()[:400]}")
    return proc


def read_env(path: Path) -> dict[str, str]:
    """解析 KEY=VALUE env 文件；忽略注释与空行。"""
    values: dict[str, str] = {}
    # Windows 记事本/PowerShell 可能写 UTF-8 BOM，不剥掉会让第一个键
    # 变成 "\ufeffDATABASE_URL" 而误报缺失。
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        # 值保持原样：kubectl --from-env-file 不剥引号/空格（实测 '"x"' 会原样
        # 存进 Secret）。这里若自作主张 strip，会把指纹算成另一个值，
        # 导致"密钥被轮换"的误报。
        values[key.strip()] = value
    return values


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def existing_secret(namespace: str, name: str) -> dict | None:
    proc = kubectl("get", "secret", name, "-n", namespace, "-o", "json", check=False)
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def guard_key_rotation(secret: dict | None, new_fp: str, allow_rotation: bool) -> None:
    """已有 Secret 的 ENCRYPTION_KEY 与本次不同则拒绝（除非显式允许轮换）。"""
    if not secret:
        return
    annotations = (secret.get("metadata") or {}).get("annotations") or {}
    old_fp = annotations.get(FP_ANNOTATION, "")
    if not old_fp:
        encoded = ((secret.get("data") or {}).get("ENCRYPTION_KEY") or "").strip()
        if not encoded:
            return
        try:
            old_fp = fingerprint(base64.b64decode(encoded).decode("utf-8"))
        except Exception:
            return
    if old_fp == new_fp:
        return
    if allow_rotation:
        print(
            "[bootstrap] 警告：ENCRYPTION_KEY 已变化（允许轮换）。"
            "旧密文需要用旧密钥迁移，否则解密失败。"
        )
        return
    raise SystemExit(
        "[bootstrap] 拒绝覆盖：集群里 iacp-secrets 的 ENCRYPTION_KEY 与本次不同。\n"
        "多副本/跨发布会因此无法解密既有 Agent API Key。\n"
        "确需轮换请加 --allow-key-rotation，并先完成密文迁移。"
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Kubernetes 集群侧一次性引导")
    parser.add_argument("--namespace", default="iacp")
    parser.add_argument("--env-file", required=True, help="iacp-secrets 的 KEY=VALUE 文件")
    parser.add_argument("--registry", default="ghcr.io", help="私有镜像仓库地址")
    parser.add_argument("--registry-user", default="", help="镜像仓库用户名")
    parser.add_argument("--registry-token", default="", help="镜像仓库 token（read:packages）")
    parser.add_argument("--allow-key-rotation", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="只打印将执行的动作")
    args = parser.parse_args(argv[1:])

    if not shutil.which("kubectl"):
        print("未找到 kubectl", file=sys.stderr)
        return 2

    env_path = Path(args.env_file)
    if not env_path.is_file():
        print(f"env 文件不存在: {env_path}", file=sys.stderr)
        return 2
    values = read_env(env_path)
    missing = [k for k in REQUIRED_KEYS if not values.get(k)]
    if missing:
        print(
            f"iacp-secrets 缺少必需键: {missing}\n"
            "生产不会自动生成随机密钥（会导致跨副本/跨发布解密失败）。",
            file=sys.stderr,
        )
        return 1

    new_fp = fingerprint(values["ENCRYPTION_KEY"])
    secret = existing_secret(args.namespace, "iacp-secrets")
    guard_key_rotation(secret, new_fp, args.allow_key_rotation)

    actions = [
        f"命名空间 {args.namespace}",
        f"Secret iacp-secrets（{len(values)} 个键，ENCRYPTION_KEY 指纹 {new_fp[:12]}）",
    ]
    if args.registry_user and args.registry_token:
        actions.append(f"Secret regcred（{args.registry}，用户 {args.registry_user}）")
    else:
        print(
            "[bootstrap] 未提供 registry-user / registry-token，跳过 regcred；"
            "私有 GHCR 镜像会 ImagePullBackOff。",
            file=sys.stderr,
        )
    if args.dry_run:
        print("[bootstrap] dry-run，将执行:")
        for item in actions:
            print(f"  - {item}")
        return 0

    # 1. 命名空间（幂等）
    manifest = kubectl(
        "create", "namespace", args.namespace, "--dry-run=client", "-o", "yaml"
    ).stdout
    kubectl("apply", "-f", "-", stdin=manifest)

    # 2. iacp-secrets（从 env 文件生成，值不落到 stdout）
    # 用规范化后的临时文件（无 BOM、LF）喂给 kubectl：否则 Windows 上带 BOM
    # 的 env 文件会让第一个键变成 "\ufeffDATABASE_URL"，而指纹守卫按正确键
    # 计算，两边对不上却查不出原因。
    fd, normalized_name = tempfile.mkstemp(prefix="iacp-secrets-", suffix=".env")
    try:
        with open(fd, "w", encoding="utf-8", newline="\n") as fh:
            for key, value in values.items():
                fh.write(f"{key}={value}\n")
        secret_yaml = kubectl(
            "create",
            "secret",
            "generic",
            "iacp-secrets",
            "-n",
            args.namespace,
            "--from-env-file",
            normalized_name,
            "--dry-run=client",
            "-o",
            "yaml",
        ).stdout
    finally:
        Path(normalized_name).unlink(missing_ok=True)
    kubectl("apply", "-f", "-", stdin=secret_yaml)
    # 指纹写入 annotation：下一次引导据此识别密钥是否被意外替换
    kubectl(
        "annotate",
        "secret",
        "iacp-secrets",
        "-n",
        args.namespace,
        f"{FP_ANNOTATION}={new_fp}",
        "--overwrite",
    )

    # 3. 私有仓库拉取凭据（幂等）
    if args.registry_user and args.registry_token:
        regcred_yaml = kubectl(
            "create",
            "secret",
            "docker-registry",
            "regcred",
            "-n",
            args.namespace,
            f"--docker-server={args.registry}",
            f"--docker-username={args.registry_user}",
            f"--docker-password={args.registry_token}",
            "--dry-run=client",
            "-o",
            "yaml",
        ).stdout
        kubectl("apply", "-f", "-", stdin=regcred_yaml)

    print("[bootstrap] 完成:")
    for item in actions:
        print(f"  - {item}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
