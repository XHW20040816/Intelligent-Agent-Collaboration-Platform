# -*- coding: utf-8 -*-
"""对 deploy/cpolar/public_urls.json 中的公网地址做可达性自检。

用法：
    python deploy/cpolar/verify_public_urls.py                # 检查全部隧道
    python deploy/cpolar/verify_public_urls.py --json out.json # 结果写文件

约定：
  - 后端隧道检查 /health，期望 200 且 body 内含 "status"；
  - Agent 隧道检查 /health（Agent 服务同构，未提供则回落到根路径）；
  - 前端隧道检查根路径，期望 200。
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
URLS = os.path.join(HERE, "public_urls.json")

CHECKS = {
    "iacp-backend": "/health",
    "iacp-code-agent": "/health",
    "iacp-test-agent": "/health",
    "iacp-review-agent": "/health",
    "iacp-doc-agent": "/health",
    "iacp-frontend": "/",
}


def fetch(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": "iacp-verify/1.0"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(4096).decode("utf-8", "ignore")
            return resp.status, body, int((time.time() - t0) * 1000)
    except urllib.error.HTTPError as e:
        return e.code, e.read(2048).decode("utf-8", "ignore"), int((time.time() - t0) * 1000)
    except Exception as e:  # 网络不可达、DNS、超时
        return None, str(e), int((time.time() - t0) * 1000)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="")
    ap.add_argument("--url-file", default=URLS)
    args = ap.parse_args()

    if not os.path.exists(args.url_file):
        print(f"未找到 {args.url_file}，请先运行 start_tunnels.ps1 / start_tunnels.sh")
        return 2

    with open(args.url_file, "r", encoding="utf-8") as f:
        rows = json.load(f)
    if isinstance(rows, dict):
        rows = [rows]

    results, failed = [], 0
    for row in rows:
        name = row.get("tunnel", "")
        base = (row.get("url") or "").rstrip("/")
        path = CHECKS.get(name, "/")
        # 前端隧道也可能叫 iacp-web / frontend 之类，命中关键字则按根路径检查
        if "front" in name or "web" in name:
            path = "/"
        url = base + path
        status, body, ms = fetch(url)
        ok = status is not None and 200 <= status < 400
        if name == "iacp-backend":
            ok = ok and '"status"' in body.replace(" ", "")
        if not ok:
            failed += 1
        results.append({"tunnel": name, "url": url, "status": status, "ms": ms, "ok": ok,
                        "note": body[:120]})
        mark = "OK  " if ok else "FAIL"
        print(f"{mark} {name:<18} {status!s:<5} {ms:>5}ms  {url}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
        print("结果已写入", args.json)

    print(f"\n通过 {len(results) - failed}/{len(results)} 条隧道")
    if failed:
        print("失败排查：1) 本地端口是否在听；2) authtoken 是否有效；3) 免费套餐隧道数上限（默认 2 条）；4) 域名是否 24 小时内失效")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
