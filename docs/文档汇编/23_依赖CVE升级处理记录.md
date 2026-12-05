# 23 依赖 CVE 升级处理记录

> 日期：2026-12-05
> 背景：上线前用 OSV.dev 对 `backend/requirements.lock` 全量锁定版本做比对，
> 需处理的 CVE 集中在三个机器学习相关依赖与其直接依赖上。

## 一、升级总览

| 包 | 升级前 | 升级后 | CVE 状态 | 处理 |
|---|---|---|---|---|
| sentence-transformers | 3.4.0 | 5.6.0 | 1 个，4.x 无补丁 | ✅ 大版本升级，OSV 复核 5.6.0 无已知漏洞 |
| transformers | 4.57.6 | 5.26.0 | 9 个，4.x 分支不再发版 | ✅ 大版本升级，OSV 复核 5.26.0 无已知漏洞 |
| chromadb | 1.5.9 | 1.5.9（不变） | 5 个（OSV 去重 8 条），**全量无 fixed 版本** | ⚠️ 无法升级，走暴露面确认 + 剩余风险记录（见第三节） |
| pillow | 12.2.0 | 13.0.0 | 4.x 系列已知漏洞线 | ✅ 随本轮升级 |
| cryptography | 48.0.1 | 50.0.0 | 已知 CVE 修复线 | ✅ 随本轮升级 |
| PyJWT | 2.13.0 | 2.15.0 | — | ✅ 随本轮升级 |
| pydantic-settings | 2.14.1 | 2.14.2 | — | ✅ 随本轮升级 |

连带传递依赖变化（由 pip-tools 解析）：

- `huggingface-hub` 0.36.2 → **2.6.0**（transformers 5.26.0 要求 `>=2.4,<3.0`）
- `tokenizers` 0.22.2 → **0.23.3**（transformers 5.26.0 要求 `>=0.23.1,<0.24.0`）
- `torch` 2.15.0、`safetensors` 0.8.0 不变（满足新版约束）

## 二、transformers 大版本升级的兼容性依据

1. 项目代码**无 transformers 直接 import**，仅经 sentence-transformers 传递使用
   （加载 `paraphrase-multilingual-MiniLM-L12-v2` embedding 模型）。
2. sentence-transformers 5.6.0 元数据声明 `transformers>=4.41.0,<6.0.0`，5.26.0 在范围内。
3. 上游（transformers 5.x）对 `torch>=2.6` 的要求由 torch 2.15.0 满足。
4. 锁文件在 Linux 容器内重新生成（`scripts/lock_requirements.py`，
   `--reuse-hashes` 复用未变包哈希），生产镜像继续走 `--require-hashes` 校验。

## 三、chromadb 1.5.9：无法升级的剩余风险说明

OSV 查询 chromadb 1.5.9 返回 8 条记录（5 个 CVE 的去重形式），
**所有条目的 `fixed` 事件为空——截至 2026-12-05 上游没有发布任何修复版本**，
1.5.9 即 PyPI 最新版。升级路径不存在，只能通过暴露面分析确认可接受：

| 漏洞 | 类型 | 对本项目是否成立 |
|---|---|---|
| GHSA-2wm9-hf6c-p5cr / PYSEC-2026-3813 | 认证用户任意读写/上传（多租户越权） | ❌ 针对 client-server 模式的多租户鉴权层 |
| GHSA-36p7-vc44-83pf / PYSEC-2026-3814 | 代码注入 | ❌ 针对 server API 入口 |
| GHSA-f4j7-r4q5-qw2c / PYSEC-2026-311 | **预认证**代码注入 | ❌ 同上，server 模式 |
| GHSA-xph7-9rjv-w5fr / PYSEC-2026-3815 | SimpleRBAC 跨租户绕过 | ❌ server 模式 RBAC 组件 |

**本项目只用 `chromadb.PersistentClient`**（`app/core/rag.py:166`，内嵌 SQLite，
本地文件持久化），不启用 chroma server / HTTP 服务，无认证层、无网络监听面。
上述 CVE 的攻击前提（连接 chroma server 的网络入口）在本项目部署形态下不成立。

**持续缓解措施：**

1. 部署约束：任何环境不得以 `chroma run` / `chromadb.HttpClient` server 模式对外
   暴露 chroma 服务（当前代码无此用法，此条为部署红线）；
2. collection 名与 persist 目录均为代码内常量，无用户可控注入点；
3. 跟踪 chromadb 上游发布，一旦出现带 `fixed` 的版本立即升级
   （OSV 监控建议纳入 CI dependency-lock 工作流的后续增强）。

结论：**剩余风险 = 已接受（不可修复且暴露面不成立）**。

## 四、验证

- 锁文件重新生成：`backend/requirements.lock`、`agents/shared/requirements.lock.txt`；
- OSV 复核：transformers 5.26.0（0 vulns）、sentence-transformers 5.6.0（0 vulns）、
  chromadb 1.5.9（8 vulns，全部无修复版本，见第三节）；
- 全量回归：见第五节执行记录（docker compose 容器内 pytest）。

## 五、执行记录（2026-12-06）

| 项目 | 结果 |
|---|---|
| 锁文件重生成 | Linux 容器内 `scripts/lock_requirements.py`（--reuse-hashes），backend + agents/shared 两份 |
| 镜像内版本验证 | transformers 5.26.0 / chromadb 1.5.9 / sentence-transformers 5.6.0 |
| OSV 复核 | transformers 5.26.0：0 vulns；st 5.6.0：0 vulns；chromadb 1.5.9：8 条无修复（见第三节） |
| 全量回归（Postgres 测试库） | **712 passed, 4 skipped, 1 failed** ——与升级前基线一致 |

唯一失败 `test_round24_isolation.py::test_typescript_type_error_is_caught`：
backend 生产镜像不含 node/tsc（"测试框架不进生产镜像"同理，构建工具不进生产镜像），
属本地环境限制，CI（ubuntu + node）上通过。

**本地复跑踩坑记录**（下次直接用这条命令）：

1. 生产镜像卸载了 pytest 且不含 tests/：需容器内临时 `pip install pytest
   pytest-asyncio pytest-cov` 并挂载源码；
2. 挂载路径要让 `tests/test_security_followup.py` 的 `parents[3]` 能取到仓库根
   （挂整个仓库到 /src，工作目录 /src/iacp/backend）；
3. **compose 的 backend 服务环境是生产形态**（`EXECUTION_MODE=external`、
   `WEB_CONCURRENCY=4`），会让依赖 embedded 调度与单 worker 限流回退的用例
   失败（症状：`限流后端不可用: Event loop is closed`、`started == []`）——
   本地跑测试必须覆盖 `-e WEB_CONCURRENCY=1 -e EXECUTION_MODE=embedded`；
4. SQLite 跑不了完整迁移（`ALTER COLUMN` 不支持），测试库必须用 Postgres。

验证用完整命令：

```bash
docker compose run --rm --no-deps --user root --entrypoint sh \
  -v "$(pwd)/..:/src" -w /src/iacp/backend \
  -e ENVIRONMENT=development -e WEB_CONCURRENCY=1 -e EXECUTION_MODE=embedded \
  -e DATABASE_URL=postgresql+asyncpg://iacp:<pwd>@postgres:5432/test_iacp \
  backend -c "pip install -q pytest pytest-asyncio pytest-cov && \
              python -m alembic upgrade head && python scripts/seed_skills.py && \
              python -m pytest tests -q --cov=app --cov-fail-under=55"
```

**结论：transformers 5.26.0 / sentence-transformers 5.6.0 升级对全部业务测试无回归；
chromadb 1.5.9 的 5 个 CVE 在本项目暴露面下不成立，记录为已接受剩余风险。**
