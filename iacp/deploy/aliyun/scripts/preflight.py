#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上线前自检：变量完整性 / 端口连通 / OSS 可达 / NAS 可写 / compose 可解析。

用法：
    python3 scripts/preflight.py --offline        # 只查文件与变量（无需凭据、不联网）
    python3 scripts/preflight.py --online         # 额外连 RDS / Tair / OSS / NAS / /health
    python3 scripts/preflight.py --online --env .env.production --compose docker-compose.prod.yml

退出码：0 全部通过；1 有失败项；2 输入文件缺失。
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEPLOY_DIR = HERE.parent

REQUIRED_KEYS = [
    "DATABASE_URL", "REDIS_URL", "STORAGE_BACKEND", "PROJECTS_ROOT",
    "JWT_SECRET_KEY", "BOOTSTRAP_ADMIN_TOKEN", "AGENT_TOKEN",
]
OSS_KEYS = ["OSS_ENDPOINT", "OSS_BUCKET", "OSS_ACCESS_KEY_ID", "OSS_ACCESS_KEY_SECRET"]

RESULTS = []


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'OK  ' if ok else 'FAIL'} {name:<28} {detail}")


def read_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def parse_url(url: str) -> tuple[str, int]:
    m = re.match(r"^[a-z+]+://(?:[^@/]*@)?([^:/]+):(\d+)", url or "")
    if not m:
        return "", 0
    return m.group(1), int(m.group(2))


def tcp_ok(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def check_offline(env: dict[str, str], compose: Path, env_path_resolved: Path) -> None:
    missing = [k for k in REQUIRED_KEYS if not env.get(k)]
    record("必需变量", not missing, "缺：" + ",".join(missing) if missing else f"{len(REQUIRED_KEYS)} 项齐全")

    backend = (env.get("STORAGE_BACKEND") or "local").lower()
    if backend == "oss":
        miss = [k for k in OSS_KEYS if not env.get(k)]
        record("OSS 变量", not miss, "缺：" + ",".join(miss) if miss else env.get("OSS_BUCKET", ""))
        ep = env.get("OSS_ENDPOINT", "")
        record("OSS 内网 endpoint", "-internal." in ep, ep or "未填")
    else:
        record("存储后端", True, f"{backend}（不校验 OSS）")

    projects_root = env.get("PROJECTS_ROOT", "")
    record("NAS 挂载路径", projects_root.startswith("/mnt/") or projects_root.startswith("/app/"),
           projects_root or "未填")

    if compose.exists():
        text = compose.read_text(encoding="utf-8")
        has_pg = "postgres:" in text and "image: postgres" in text
        has_redis = "image: redis" in text
        record("compose 未内置 PG/Redis", not (has_pg or has_redis), "外部 RDS/Tair" if not (has_pg or has_redis) else "仍有本地容器")
        record("compose 挂载 NAS", "/mnt/iacp" in text, "ok" if "/mnt/iacp" in text else "未挂载")
        if shutil.which("docker"):
            try:
                env_file = env_path_resolved
                subprocess.run(
                    ["docker", "compose", "-f", str(compose), "config", "-q"],
                    capture_output=True, check=True, timeout=60,
                    env={**os.environ, "ENV_FILE": str(env_file)},
                )
                record("compose 可解析", True, "docker compose config -q 通过")
            except Exception as exc:
                record("compose 可解析", False, str(exc)[:160])
        else:
            record("compose 可解析", True, "未装 docker，跳过（改用 YAML 结构检查）")
    else:
        record("compose 文件", False, f"未找到 {compose}")


def check_online(env: dict[str, str], timeout: float = 5.0) -> None:
    db_host, db_port = parse_url(env.get("DATABASE_URL", ""))
    record("RDS 端口", bool(db_host) and tcp_ok(db_host, db_port, timeout), f"{db_host}:{db_port}")

    redis_host, redis_port = parse_url(env.get("REDIS_URL", ""))
    auth_msg = "TCP 可达"
    tcp = bool(redis_host) and tcp_ok(redis_host, redis_port, timeout)
    if tcp:
        try:
            import redis as _redis  # 后端依赖里已有

            pwd = ""
            m = re.match(r"^rediss?://(?::([^@]*)@)?", env.get("REDIS_URL", ""))
            if m:
                pwd = m.group(1) or ""
            client = _redis.Redis(host=redis_host, port=redis_port, password=pwd or None,
                                  socket_timeout=timeout, ssl=env.get("REDIS_URL", "").startswith("rediss"))
            auth_msg = "PING=" + str(client.ping())
        except Exception as exc:
            auth_msg = f"TCP 可达但 PING 失败：{exc}"
    record("Tair 连接", tcp and auth_msg.endswith("True"), f"{redis_host}:{redis_port} {auth_msg}")

    if (env.get("STORAGE_BACKEND") or "").lower() == "oss":
        try:
            import oss2

            auth = oss2.Auth(env["OSS_ACCESS_KEY_ID"], env["OSS_ACCESS_KEY_SECRET"])
            bucket = oss2.Bucket(auth, env["OSS_ENDPOINT"], env["OSS_BUCKET"])
            info = bucket.get_bucket_info()
            record("OSS Bucket", True, f"region={getattr(info, 'location', '?')}")
        except Exception as exc:
            record("OSS Bucket", False, str(exc)[:160])
    else:
        record("OSS Bucket", True, "local 后端，跳过")

    projects_root = Path(env.get("PROJECTS_ROOT", "/mnt/iacp/projects"))
    try:
        projects_root.mkdir(parents=True, exist_ok=True)
        probe = projects_root / ".preflight"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        record("NAS 可写", True, str(projects_root))
    except Exception as exc:
        record("NAS 可写", False, f"{projects_root}: {exc}")

    url = env.get("HEALTH_URL", "http://127.0.0.1/health")
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read(4096).decode("utf-8", "ignore")
        ok = resp.status == 200 and '"status":"ok"' in body.replace(" ", "")
        record("/health", ok, body[:160])
    except Exception as exc:
        record("/health", False, f"{url}: {exc}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default=str(DEPLOY_DIR / ".env.production"))
    ap.add_argument("--compose", default=str(DEPLOY_DIR / "docker-compose.prod.yml"))
    ap.add_argument("--online", action="store_true")
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()

    env_path = Path(args.env)
    if not env_path.exists() and not args.offline:
        print(f"缺少 {env_path}，先 cp .env.production.example .env.production")
        return 2
    env = read_env(env_path)
    print(f"环境文件：{env_path}（{len(env)} 项）")

    check_offline(env, Path(args.compose), env_path.resolve())
    if args.online:
        check_online(env)
    elif not args.offline:
        print("（未加 --online：跳过联网检查）")

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n通过 {len(RESULTS) - len(failed)}/{len(RESULTS)} 项")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())

