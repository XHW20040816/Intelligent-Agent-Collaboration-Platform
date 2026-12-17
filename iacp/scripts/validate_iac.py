"""阿里云 Terraform 配置的离线契约校验（不需要云账号、不需要 terraform 二进制）。

``terraform plan/apply`` 需要真实 AK/SK 与计费资源，本地/CI 跑不了；但"配置
有没有把该断开的口子断开"这类回归完全可以静态守住：

- 必备资源是否还在（VPC/交换机/安全组/ECS/RDS/Tair/OSS/NAS）；
- 有没有硬编码 AccessKey 或明文密钥；
- 公网入向是否只开了 80/443；
- 数据库/缓存是否只允许 ECS 私网 IP，而不是 0.0.0.0/0；
- OSS 是否开了服务端加密 + 私有 ACL + 版本控制；
- 安全组之外还要求 tags 带环境/过期时间（缺失只告警，不阻断）。

装了 terraform 时额外跑 ``fmt -check``、``init -backend=false && validate``，
以及 ``tests/*.tftest.hcl`` 的 mock 计划断言（不需要 AK/SK）；
没装则明确标 SKIPPED，不把"没验证"伪装成"验证通过"。

用法::

    python scripts/validate_iac.py                    # 默认校验 deploy/aliyun/terraform
    python scripts/validate_iac.py --json-out iac.json
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1] / "deploy" / "aliyun" / "terraform"

REQUIRED_FILES = ("main.tf", "variables.tf", "outputs.tf", "versions.tf")
REQUIRED_RESOURCES = (
    "alicloud_vpc",
    "alicloud_vswitch",
    "alicloud_security_group",
    "alicloud_security_group_rule",
    "alicloud_instance",
    "alicloud_db_instance",
    "alicloud_kvstore_instance",
    "alicloud_oss_bucket",
    "alicloud_oss_bucket_acl",
    "alicloud_nas_file_system",
    "alicloud_nas_mount_target",
)
PUBLIC_PORTS = ("80", "443")

_BLOCK_RE = re.compile(r'resource\s+"([\w]+)"\s+"([\w-]+)"\s*\{')
_CRED_RE = re.compile(r"(?i)^\s*(access_key|secret_key|access_key_secret)\s*=\s*\"[^\"]+\"", re.M)
_AK_RE = re.compile(r"LTAI[0-9A-Za-z]{8,}")


def _blocks(text: str) -> dict[tuple[str, str], str]:
    """按顶层花括号切出 resource 块；tf 文件里没有字符串内的未转义花括号。"""
    blocks: dict[tuple[str, str], str] = {}
    for match in _BLOCK_RE.finditer(text):
        start = match.end()
        depth = 1
        index = start
        while index < len(text) and depth:
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
            index += 1
        blocks[(match.group(1), match.group(2))] = text[start:index]
    return blocks


def _merged(root: Path) -> str:
    return "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(root.glob("*.tf"))
    )


def check_files(root: Path) -> list[dict]:
    missing = [name for name in REQUIRED_FILES if not (root / name).is_file()]
    return [
        {
            "name": "required_files",
            "status": "FAIL" if missing else "PASS",
            "detail": f"缺失: {', '.join(missing)}" if missing else f"{len(REQUIRED_FILES)} 个文件齐备",
        }
    ]


def check_required_resources(blocks: dict) -> list[dict]:
    present = {resource_type for resource_type, _ in blocks}
    missing = [name for name in REQUIRED_RESOURCES if name not in present]
    return [
        {
            "name": "required_resources",
            "status": "FAIL" if missing else "PASS",
            "detail": f"缺失: {', '.join(missing)}" if missing else f"{len(REQUIRED_RESOURCES)} 类资源齐备",
        }
    ]


def check_credentials(text: str) -> list[dict]:
    hits = [f"硬编码键: {m.group(1)}" for m in _CRED_RE.finditer(text)]
    ak = _AK_RE.findall(text)
    if ak:
        hits.append(f"出现 AccessKey 形态字符串 {len(ak)} 处")
    return [
        {
            "name": "no_hardcoded_credentials",
            "status": "FAIL" if hits else "PASS",
            "detail": "; ".join(hits) if hits else "未发现硬编码 AK/SK",
        }
    ]


def check_public_ingress(blocks: dict) -> list[dict]:
    bad = []
    for (resource_type, name), body in blocks.items():
        if resource_type != "alicloud_security_group_rule":
            continue
        if "0.0.0.0/0" not in body:
            continue
        ports = re.search(r'port_range\s*=\s*"([^"]+)"', body)
        allowed = bool(ports) and any(port in ports.group(1) for port in PUBLIC_PORTS)
        if not allowed:
            bad.append(name)
    return [
        {
            "name": "public_ingress_limited",
            "status": "FAIL" if bad else "PASS",
            "detail": f"以下规则对 0.0.0.0/0 开放了非 80/443 端口: {', '.join(bad)}"
            if bad
            else "公网入向仅 80/443（或无公网规则）",
        }
    ]


def check_data_plane(blocks: dict) -> list[dict]:
    """数据库/缓存不能对公网开放；OSS 必须加密 + 私有 + 版本控制。"""
    problems = []
    for resource_type in ("alicloud_db_instance", "alicloud_kvstore_instance"):
        for (rtype, name), body in blocks.items():
            if rtype != resource_type:
                continue
            if re.search(r'security_ips\s*=\s*\[[^\]]*"0\.0\.0\.0/0"', body, re.S):
                problems.append(f"{name} 允许 0.0.0.0/0 直连")
    oss_bodies = [body for (rtype, _), body in blocks.items() if rtype == "alicloud_oss_bucket"]
    if not oss_bodies:
        problems.append("缺少 OSS bucket")
    else:
        if not any("server_side_encryption_rule" in body for body in oss_bodies):
            problems.append("OSS 未开服务端加密")
        if not any("versioning" in body for body in oss_bodies):
            problems.append("OSS 未开版本控制")
    acl_bodies = [body for (rtype, _), body in blocks.items() if rtype == "alicloud_oss_bucket_acl"]
    acl_values = [
        match.group(1)
        for body in acl_bodies
        for match in [re.search(r'\bacl\s*=\s*"([^"]+)"', body)]
        if match
    ]
    if not acl_bodies or not acl_values or any(value != "private" for value in acl_values):
        problems.append("OSS ACL 不是 private")
    return [
        {
            "name": "data_plane_hardening",
            "status": "FAIL" if problems else "PASS",
            "detail": "; ".join(problems) if problems else "RDS/Tair 仅私网，OSS 加密+私有+版本控制",
        }
    ]


def check_tags(blocks: dict) -> list[dict]:
    """计费资源缺 Environment/expire_at 标签只告警：不影响功能，但会漏掉成本归属。"""
    missing = []
    for resource_type in (
        "alicloud_instance",
        "alicloud_db_instance",
        "alicloud_kvstore_instance",
        "alicloud_oss_bucket",
    ):
        for (rtype, name), body in blocks.items():
            if rtype != resource_type:
                continue
            if "tags" not in body or "expire_at" not in body:
                missing.append(name)
    return [
        {
            "name": "cost_tags",
            "status": "WARN" if missing else "PASS",
            "detail": f"缺少 Environment/expire_at 标签: {', '.join(missing)}"
            if missing
            else "计费资源均带成本标签",
        }
    ]


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _clean(text: str) -> str:
    """terraform 输出带 ANSI 颜色码，进 JSON 前清掉，否则留档不可读。"""
    return _ANSI.sub("", text).strip()[:500]


def check_terraform(root: Path) -> list[dict]:
    """装了 terraform 就跑 fmt/validate/test；没装明确 SKIPPED。"""
    binary = shutil.which("terraform")
    if not binary:
        return [
            {
                "name": "terraform_fmt_validate",
                "status": "SKIPPED",
                "detail": "未安装 terraform，跳过 fmt/validate（配置契约已静态校验）",
            }
        ]
    results = []
    for name, cmd in (
        ("terraform_fmt", [binary, "fmt", "-check", "-recursive"]),
        ("terraform_validate", [binary, "init", "-backend=false", "-input=false"]),
    ):
        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True)
        results.append(
            {
                "name": name,
                "status": "PASS" if proc.returncode == 0 else "FAIL",
                "detail": _clean(proc.stderr or proc.stdout) or "ok",
            }
        )
        if name == "terraform_validate" and proc.returncode == 0:
            validate = subprocess.run(
                [binary, "validate", "-no-color"], cwd=str(root), capture_output=True, text=True
            )
            results.append(
                {
                    "name": "terraform_validate_result",
                    "status": "PASS" if validate.returncode == 0 else "FAIL",
                    "detail": _clean(validate.stdout or validate.stderr) or "ok",
                }
            )
            # 有 tests/*.tftest.hcl 就跑 mock 计划断言：它走 provider schema，
            # 能抓到"正则看不出来"的字段级错误（例如 Tair 把规格写进
            # instance_type），且不需要 AK/SK、不发云端请求。
            if any((root / "tests").glob("*.tftest.hcl")):
                tested = subprocess.run(
                    [binary, "test", "-no-color"], cwd=str(root), capture_output=True, text=True
                )
                results.append(
                    {
                        "name": "terraform_test",
                        "status": "PASS" if tested.returncode == 0 else "FAIL",
                        "detail": _clean(tested.stdout or tested.stderr) or "ok",
                    }
                )
    return results


def run_checks(root: Path) -> dict:
    results: list[dict] = []
    results += check_files(root)
    if any(item["status"] == "FAIL" for item in results):
        return {"root": str(root), "results": results, "errors": 1, "warnings": 0}

    text = _merged(root)
    blocks = _blocks(text)
    results += check_required_resources(blocks)
    results += check_credentials(text)
    results += check_public_ingress(blocks)
    results += check_data_plane(blocks)
    results += check_tags(blocks)
    results += check_terraform(root)
    errors = sum(1 for item in results if item["status"] == "FAIL")
    warnings = sum(1 for item in results if item["status"] == "WARN")
    return {"root": str(root), "results": results, "errors": errors, "warnings": warnings}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="阿里云 Terraform 配置离线校验")
    parser.add_argument("--root", default=str(DEFAULT_ROOT), help="terraform 目录")
    parser.add_argument("--json-out", default="", help="结果 JSON 输出路径")
    args = parser.parse_args(argv)

    root = Path(args.root)
    if not root.is_dir():
        print(f"BLOCKED: 目录不存在 {root}")
        return 2

    report = run_checks(root)
    for item in report["results"]:
        print(f"[{item['status']}] {item['name']} {item['detail']}")
    print(
        f"结论: {'PASS' if report['errors'] == 0 else 'FAIL'} "
        f"(errors={report['errors']}, warnings={report['warnings']})"
    )

    if args.json_out:
        payload = {"generated_at": datetime.now(timezone.utc).isoformat(), **report}
        Path(args.json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"结果已写入 {args.json_out}")
    return 0 if report["errors"] == 0 else 1


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    raise SystemExit(main())
