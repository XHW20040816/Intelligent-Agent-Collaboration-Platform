# 23 依赖 CVE 升级处理记录

> 论文引用提示：引用依赖安全结论时，请使用“生产锁文件 + 暴露面确认”的
> 汇总结论，不要单独引用某个 CVE 编号。

> 日期：2026-12-05（初版）/ 2026-12-07（Pro 可选依赖升级复核）
> 背景：上线前用 OSV.dev 对 `backend/requirements.lock` 全量锁定版本做比对，
> 需处理的 CVE 集中在三个机器学习相关依赖与其直接依赖上。
>
> **结论：生产锁文件中的高风险依赖已完成升级；剩余 chromadb 1.5.9 的 CVE
> 在本项目 `PersistentClient` 内嵌形态下不触发，记录为已接受剩余风险。
> Pro 可选依赖不进入默认镜像，且已在 2026-12-07 完成升级与全量回归：
> litellm / langchain / langgraph / json-repair / crewai 当前 OSV 均为 0 命中。**

## 一、升级总览

| 包 | 升级前 | 升级后 | 审计记录 | 处理 |
|---|---|---|---|---|
| sentence-transformers | 3.4.0 | 5.6.0 | 1 个，4.x 无补丁 | ✅ 大版本升级，OSV 复核 5.6.0 无已知问题 |
| transformers | 4.57.6 | 5.26.0 | 9 个，4.x 分支不再发版 | ✅ 大版本升级，OSV 复核 5.26.0 无已知问题 |
| chromadb | 1.5.9 | 1.5.9（不变） | 5 个（OSV 去重 8 条），**全量无 fixed 版本** | 待上游修复版本；已做暴露面确认与剩余风险记录（见第三节） |
| pillow | 12.2.0 | 13.0.0 | 4.x 系列历史问题线 | ✅ 随本轮升级 |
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

## 三、chromadb 1.5.9：无修复版本的暴露面确认

OSV 查询 chromadb 1.5.9 返回 8 条记录（5 个 CVE 的去重形式），
**所有条目的 `fixed` 事件为空——截至 2026-12-05 上游尚未发布带 `fixed` 的
修复版本**，1.5.9 即 PyPI 最新版。升级路径需等上游发布修复版本，当前以暴露面
分析确认可接受：

| CVE 记录 | 类型 | 对本项目是否成立 |
|---|---|---|
| GHSA-2wm9-hf6c-p5cr / PYSEC-2026-3813 | client-server 多租户鉴权 | ❌ 针对 server 模式，本项目不启用 |
| GHSA-36p7-vc44-83pf / PYSEC-2026-3814 | server API 入口 | ❌ 针对 server 模式，本项目不启用 |
| GHSA-f4j7-r4q5-qw2c / PYSEC-2026-311 | server 预认证入口 | ❌ 同上 |
| GHSA-xph7-9rjv-w5fr / PYSEC-2026-3815 | server RBAC 组件 | ❌ 同上 |

**本项目只用 `chromadb.PersistentClient`**（`app/core/rag.py:166`，内嵌 SQLite，
本地文件持久化），不启用 chroma server / HTTP 服务，无认证层、无网络监听面。
上述 CVE 的触发前提（连接 chroma server 的网络入口）在本项目部署形态下不成立。

**持续缓解措施：**

1. 部署约束：任何环境不得以 `chroma run` / `chromadb.HttpClient` server 模式对外
   暴露 chroma 服务（当前代码无此用法，此条为部署红线）；
2. collection 名与 persist 目录均为代码内常量，无用户可控注入点；
3. 跟踪 chromadb 上游发布，一旦出现带 `fixed` 的版本立即升级
   （OSV 监控建议纳入 CI dependency-lock 工作流的后续增强）。

结论：**剩余风险 = 已接受（上游暂无修复版本，且本项目暴露面不成立）**。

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
| 全量回归（Postgres 测试库） | 历史 **722 passed / 1 skipped**（2026-12-07，见第六节）；当前 804 passed / 1 skipped |

唯一环境条件不满足的用例 `test_round24_isolation.py::test_typescript_type_error_is_caught`：
backend 生产镜像不含 node/tsc（构建工具不进生产镜像），属本地环境限制，
CI（ubuntu + node）上通过。

**本地复跑注意事项**（下次直接用这条命令）：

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
              python -m pytest tests -q --cov=app --cov-fail-under=60"
```

**结论：transformers 5.26.0 / sentence-transformers 5.6.0 升级对全部业务测试无回归；
chromadb 1.5.9 的 5 个 CVE 在本项目暴露面下不成立，记录为已接受剩余风险。**

## 六、生产锁文件与 Pro 可选依赖复核（2026-12-07）

**生产锁文件（`requirements.lock`，152 个精确版本）**：与锁文件版本一致的
包中**只有 chromadb 1.5.9 命中（无修复版本，按第三节接受）**，其余 0 命中。
本地 venv 中另有 pytest 生态、Pro/开发依赖等命中包，不在生产锁文件内，
不进入默认镜像。

**Pro 可选依赖（`requirements-pro.txt`）已完成升级并回归。** 原审计共命中
8 个包、63 条 CVE 记录（同一 CVE 的别名会重复计数）；本轮按“有修复版本就
升级、无修复版本做暴露面确认”处理：

| 包 | 升级前 | 升级后 | 审计结果 | 处置 |
|---|---:|---:|---|---|
| litellm | 1.74.9 | 1.110.0 | 0 | ✅ 随 CrewAI 1.x 升级；1.110.0 起才放开 huggingface-hub<3 |
| langchain-core | 0.3.80 | 1.9.2 | 0 | ✅ 升级并回归 |
| langchain-openai | 0.3.35 | 1.1.14 | 0 | ✅ 升级并回归 |
| langgraph | 0.2.60 | 1.2.25 | 0 | ✅ 升级并回归 |
| langgraph-checkpoint | 2.1.2 | 4.3.2 | 0 | ✅ 升级并回归 |
| langgraph-sdk | 0.1.74 | 0.4.14 | 0 | ✅ 升级并回归 |
| json-repair | 0.25.2 | 0.60.1 | 0 | ✅ 随 CrewAI 1.x 升级 |
| crewai | 0.175.0 | 1.15.50 | 0 | ✅ 拆开 litellm/json-repair 的精确锁 |
| chromadb | 1.5.9 | 1.5.9 | 8 条（无 fixed） | 已按第三节接受 |

**升级路径说明：**

1. `crewai==0.175.0` 把 `litellm==1.74.9`、`json-repair==0.25.2` 写死，单独
   升级会破坏依赖约束；本轮升到 `crewai==1.15.50`，其 litellm 约束只写在
   `[litellm]` extra 里（`>=1.105.3,<1.105.4`），项目不安装该 extra，因此
   可以显式选用 `litellm==1.110.0`，同时解除 json-repair 的旧锁。
   **不能停在 1.105.3**：它要求 `huggingface-hub<2.0`，而 transformers 5.26.0
   要求 `>=2.4`，两者在镜像里直接冲突——构建能过，但 API 启动时
   `import transformers` 会报 `huggingface-hub<2.4.0` 的 ImportError。
   1.110.0 是首个放开 `<3.0` 的版本；`requirements-base-constraints.txt`
   同步钉住 `huggingface-hub==2.6.0`，避免安装 Pro 依赖时被传递依赖重新
   解析回 1.x。
2. CrewAI 1.x 要求 `pydantic<2.13`，因此 **Pro 可选镜像** 用
   `pydantic==2.12.5`、`aiosqlite==0.21.0`；基础镜像（不含 Pro）仍由
   `requirements.lock` 锁定 `pydantic 2.13.4`，两者不混用。
3. LangGraph 节点只使用 `StateGraph / add_node / add_edge / compile` 等稳定
   API，不依赖 LangGraph 自带的 checkpoint 序列化；升到 1.2.25 后节点代码
   无需改写。

**验证证据（2026-12-07）：**

- 依赖解析：`pip install --dry-run --ignore-installed -r requirements-pro.txt
  -c requirements-base-constraints.txt` 成功解析，无冲突；
- 版本复核：OSV 查询上述 9 个升级包（litellm / langchain-core /
  langchain-openai / langgraph / langgraph-checkpoint / langgraph-sdk /
  json-repair / crewai / instructor）均为 **0 条**；
- 全量回归（2026-12-07 历史快照）：`pytest tests -q` → **722 passed, 1 skipped**；覆盖率门禁
  `--cov-fail-under=60` → **63.01%**（130s）；当前为 **804 passed / 1 skipped、65%**（2026-12-09）；
- 镜像内验证：`pip check` 无冲突，`import app.main` 成功，
  `litellm 1.110.0 / huggingface-hub 2.6.0 / transformers 5.26.0`
  同镜像共存；
- CrewAI 真实流水线：用本地 OpenAI 兼容 mock 端点跑通四阶段
  `_generate_document_with_crewai_sync`，确认 1.x 的 `Agent/Task/Crew/LLM`
  调用路径与用量回传正常。

**镜像生效方式：** `requirements-pro.txt` 只约束构建阶段，运行镜像必须重新
构建才会带上新版本。生产/交付镜像由 `.github/workflows/images.yml` 在 main
推送时以 `INSTALL_PRO_EXTRAS=1` 构建并推送 `sha-<12>` tag；依赖文件变更的 PR
会先触发一次"只构建不推送"校验，避免冲突等到合并后才暴露。本机 kind 验证用的
`iacp-backend:local` 是临时构建（基础依赖下载约 6.6GB），不作为交付物；部署
流水线只按同一 commit 的 CI sha 镜像拉取。

**结论：Pro 可选依赖的 63 条 CVE 记录已清零（chromadb 按暴露面接受），
升级完成并通过全量回归；后续依赖复查纳入 CI 依赖锁工作流。**
