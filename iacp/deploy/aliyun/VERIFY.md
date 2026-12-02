# 阿里云部署的自检记录（2026-12-01，本机实测）

> 说明：本机**没有阿里云账号凭据**，所以没有执行 `terraform apply`，也没有产生任何费用。
> 下面记录的是「不依赖账号也能跑」的五类验证（编排解析、预检、存储测试、运行时链路、全量回归）；有账号后按 README 第三节执行 `plan/apply` 再补一份带 `outputs.json` 的记录。

## 1. 编排文件可解析

```powershell
cd D:\idea项目\毕设(最终版）\iacp
docker compose -f deploy/aliyun/docker-compose.prod.yml --env-file deploy/aliyun/.env.production.example config -q
# 退出码 0（无输出即通过）
```

## 2. 上线前预检（离线，7/7）

```powershell
backend\venv\Scripts\python.exe deploy\aliyun\scripts\preflight.py --offline --env deploy\aliyun\.env.production.example
```

```
环境文件：deploy\aliyun\.env.production.example（23 项）
OK   必需变量            7 项齐全
OK   OSS 变量            iacp-artifacts-xxxx
OK   OSS 内网 endpoint   https://oss-cn-beijing-internal.aliyuncs.com
OK   NAS 挂载路径         /app/uploads/projects
OK   compose 未内置 PG/Redis  外部 RDS/Tair
OK   compose 挂载 NAS    ok
OK   compose 可解析      docker compose config -q 通过

通过 7/7 项
```

## 3. 存储后端单元测试（9/9）

```powershell
cd backend
.\venv\Scripts\python.exe -m pytest tests\test_storage_backend.py -q
# 9 passed in 0.15s
```

覆盖：本地写入/读取/路径穿越拒绝/只读降级、OSS 前缀与预签名（用假 oss2 替身，不联网）、
未知后端报错、目录归档、`storage_health()` 不抛异常。

## 4. 运行时链路

```powershell
# /health 新增 storage 字段（本地后端）
Invoke-WebRequest http://127.0.0.1:8010/health
```

```json
{"status":"ok","database":"connected","redis":"connected",
 "storage":{"backend":"local","root":"...\\backend\\uploads\\archive","writable":true,"detail":"writable"},
 "concurrency":{...}}
```

```powershell
# 产物目录可被 NAS 挂载点覆盖
$env:IACP_PROJECTS_ROOT="C:\...\iacp_projects_probe"
python -c "from app.core.paths import projects_root; print(projects_root())"
# C:\...\iacp_projects_probe

# 归档脚本端到端（local 后端）
python scripts\archive_to_oss.py --project archive_probe
# OK local projects/archive_probe.tar.gz 243B
```

## 5. 全量回归（代码改动没有破坏既有功能）

```powershell
cd backend
.\venv\Scripts\python.exe -m pytest -q
# 360 项：359 passed, 1 failed, 84s
```

唯一失败：`tests/test_round35_model_routing.py::test_env_config_beats_first_agent`
——用例里模型名 `env-model` 没有 base_url，`_infer_base_url()` 按设计抛 `ValueError`（拒绝把密钥发往默认 OpenAI 端点），
属于**用例预期与实现演进不同步**，与本次阿里云改造无关。此前 Redis 未启动时的失败项，在 Redis 起来后已通过。

## 6. 还有哪些没被证明（如实标注）

| 项目 | 状态 | 原因 |
|---|---|---|
| `terraform plan/apply` 成功 | **未验证** | 无 AK/SK；HCL 仅做了语法解析（`hcl2` 四个文件全通过），属性名是否与 provider 版本完全一致需 `plan` 校对 |
| RDS / Tair / OSS / NAS 真连通 | **未验证** | 同上，`preflight.py --online` 已备好，拿到凭据后一条命令出结果 |
| ECS 上容器化启动 | **未验证** | 需 ECS；`compose config` 只证明编排能被正确解析与插值 |
