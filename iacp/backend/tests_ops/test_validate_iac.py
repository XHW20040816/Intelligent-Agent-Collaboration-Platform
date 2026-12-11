"""IaC 离线校验脚本的行为测试。

这份校验的意义是"守住配置里已经修过的口子"：一旦有人删掉 OSS 加密、把 22
端口对公网放开、或把 AK 写进 tf，CI 必须失败。所以每个检查都要有正反用例。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "validate_iac.py"

GOOD_MAIN = """
resource "alicloud_vpc" "a" {
  cidr_block = "10.0.0.0/8"
}
resource "alicloud_vswitch" "a" {
  cidr_block = "10.0.1.0/24"
}
resource "alicloud_security_group" "a" {
  vpc_id = alicloud_vpc.a.id
}
resource "alicloud_security_group_rule" "http" {
  port_range = "80/80"
  cidr_ip    = "0.0.0.0/0"
}
resource "alicloud_instance" "a" {
  instance_type = "ecs.c7.xlarge"
  tags = {
    Environment = "demo"
    expire_at   = "2026-12-31"
  }
}
resource "alicloud_db_instance" "a" {
  security_ips = [alicloud_instance.a.private_ip]
  tags = {
    Environment = "demo"
    expire_at   = "2026-12-31"
  }
}
resource "alicloud_kvstore_instance" "a" {
  security_ips = [alicloud_instance.a.private_ip]
  tags = {
    Environment = "demo"
    expire_at   = "2026-12-31"
  }
}
resource "alicloud_oss_bucket" "a" {
  server_side_encryption_rule {
    sse_algorithm = "AES256"
  }
  versioning {
    status = "Enabled"
  }
  tags = {
    Environment = "demo"
    expire_at   = "2026-12-31"
  }
}
resource "alicloud_oss_bucket_acl" "a" {
  acl = "private"
}
resource "alicloud_nas_file_system" "a" {
  protocol_type = "NFS"
}
resource "alicloud_nas_mount_target" "a" {
  network_type = "Vpc"
}
"""

GOOD_VERSIONS = """
terraform {
  required_providers {
    alicloud = {
      source = "aliyun/alicloud"
    }
  }
}
"""


def _load():
    if "validate_iac_mod" in sys.modules:
        return sys.modules["validate_iac_mod"]
    spec = importlib.util.spec_from_file_location("validate_iac_mod", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules["validate_iac_mod"] = module
    return module


def _make_root(tmp_path, main=GOOD_MAIN, versions=GOOD_VERSIONS):
    root = tmp_path / "tf"
    root.mkdir(parents=True, exist_ok=True)
    (root / "main.tf").write_text(main, encoding="utf-8")
    (root / "variables.tf").write_text('variable "region" {}\n', encoding="utf-8")
    (root / "outputs.tf").write_text('output "x" {}\n', encoding="utf-8")
    (root / "versions.tf").write_text(versions, encoding="utf-8")
    return root


def _status(results, name):
    return next(item for item in results if item["name"] == name)["status"]


def test_good_config_passes(tmp_path, monkeypatch):
    iac = _load()
    monkeypatch.setattr(iac.shutil, "which", lambda name: None)
    report = iac.run_checks(_make_root(tmp_path))
    assert report["errors"] == 0 and report["warnings"] == 0
    assert _status(report["results"], "required_resources") == "PASS"
    assert _status(report["results"], "terraform_fmt_validate") == "SKIPPED"


def test_missing_files_short_circuit(tmp_path):
    iac = _load()
    root = tmp_path / "tf"
    root.mkdir()
    (root / "main.tf").write_text(GOOD_MAIN, encoding="utf-8")
    report = iac.run_checks(root)
    assert report["errors"] == 1
    assert _status(report["results"], "required_files") == "FAIL"


def test_missing_required_resources(tmp_path, monkeypatch):
    iac = _load()
    monkeypatch.setattr(iac.shutil, "which", lambda name: None)
    root = _make_root(tmp_path, main='resource "alicloud_vpc" "a" {}\n')
    report = iac.run_checks(root)
    assert _status(report["results"], "required_resources") == "FAIL"
    assert "alicloud_db_instance" in next(
        item for item in report["results"] if item["name"] == "required_resources"
    )["detail"]


def test_hardcoded_credentials_detected(tmp_path, monkeypatch):
    iac = _load()
    monkeypatch.setattr(iac.shutil, "which", lambda name: None)
    main = GOOD_MAIN + '\nprovider "alicloud" {\n  access_key = "LTAI5tExample1234"\n}\n'
    report = iac.run_checks(_make_root(tmp_path, main=main))
    assert _status(report["results"], "no_hardcoded_credentials") == "FAIL"
    assert report["errors"] >= 1


def test_public_ingress_must_be_http_or_https(tmp_path, monkeypatch):
    iac = _load()
    monkeypatch.setattr(iac.shutil, "which", lambda name: None)
    main = GOOD_MAIN.replace(
        'resource "alicloud_security_group_rule" "http" {\n  port_range = "80/80"',
        'resource "alicloud_security_group_rule" "ssh" {\n  port_range = "22/22"',
    )
    report = iac.run_checks(_make_root(tmp_path, main=main))
    item = next(item for item in report["results"] if item["name"] == "public_ingress_limited")
    assert item["status"] == "FAIL" and "ssh" in item["detail"]


def test_data_plane_hardening_detected(tmp_path, monkeypatch):
    iac = _load()
    monkeypatch.setattr(iac.shutil, "which", lambda name: None)
    main = (
        GOOD_MAIN.replace('security_ips = [alicloud_instance.a.private_ip]',
                          'security_ips = ["0.0.0.0/0"]')
        .replace("server_side_encryption_rule", "unused_attr")
        .replace('acl = "private"', 'acl = "public-read"')
    )
    report = iac.run_checks(_make_root(tmp_path, main=main))
    item = next(item for item in report["results"] if item["name"] == "data_plane_hardening")
    assert item["status"] == "FAIL"
    assert "0.0.0.0/0" in item["detail"]
    assert "OSS" in item["detail"]


def test_missing_tags_only_warn(tmp_path, monkeypatch):
    iac = _load()
    monkeypatch.setattr(iac.shutil, "which", lambda name: None)
    main = GOOD_MAIN.replace("    expire_at   = \"2026-12-31\"\n", "")
    report = iac.run_checks(_make_root(tmp_path, main=main))
    item = next(item for item in report["results"] if item["name"] == "cost_tags")
    assert item["status"] == "WARN"
    assert report["errors"] == 0 and report["warnings"] == 1


class _Proc:
    def __init__(self, returncode, stdout="ok", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_terraform_checks_run_when_binary_present(tmp_path, monkeypatch):
    iac = _load()
    monkeypatch.setattr(iac.shutil, "which", lambda name: "terraform")
    monkeypatch.setattr(iac.subprocess, "run", lambda *a, **k: _Proc(0))
    report = iac.run_checks(_make_root(tmp_path))
    names = [item["name"] for item in report["results"]]
    assert "terraform_validate_result" in names
    assert all(
        item["status"] == "PASS"
        for item in report["results"]
        if item["name"].startswith("terraform")
    )


def test_terraform_test_runs_when_tftest_present(tmp_path, monkeypatch):
    """有 tests/*.tftest.hcl 时必须跑 mock 计划断言，没有就不要再调一次 terraform。"""
    iac = _load()
    monkeypatch.setattr(iac.shutil, "which", lambda name: "terraform")
    calls = []

    def _run(cmd, **kwargs):
        calls.append(cmd)
        return _Proc(0)

    monkeypatch.setattr(iac.subprocess, "run", _run)

    root = _make_root(tmp_path)
    report = iac.run_checks(root)
    assert not any("test" in cmd for cmd in calls)
    assert "terraform_test" not in [item["name"] for item in report["results"]]

    (root / "tests").mkdir()
    (root / "tests" / "deploy.tftest.hcl").write_text("", encoding="utf-8")
    calls.clear()
    report = iac.run_checks(root)
    assert any("test" in cmd for cmd in calls)
    assert _status(report["results"], "terraform_test") == "PASS"


def test_terraform_checks_fail_when_binary_errors(tmp_path, monkeypatch):
    iac = _load()
    monkeypatch.setattr(iac.shutil, "which", lambda name: "terraform")
    monkeypatch.setattr(iac.subprocess, "run", lambda *a, **k: _Proc(1, stderr="bad syntax"))
    report = iac.run_checks(_make_root(tmp_path))
    assert report["errors"] >= 1
    assert _status(report["results"], "terraform_fmt") == "FAIL"


def test_main_exit_codes_and_json(tmp_path, capsys, monkeypatch):
    iac = _load()
    monkeypatch.setattr(iac.shutil, "which", lambda name: None)
    root = _make_root(tmp_path)
    out = tmp_path / "iac.json"
    assert iac.main(["--root", str(root), "--json-out", str(out)]) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["errors"] == 0 and payload["results"]
    assert "结论: PASS" in capsys.readouterr().out

    assert iac.main(["--root", str(tmp_path / "missing")]) == 2

    bad = _make_root(tmp_path / "bad", main='resource "alicloud_vpc" "a" {}\n')
    assert iac.main(["--root", str(bad)]) == 1
