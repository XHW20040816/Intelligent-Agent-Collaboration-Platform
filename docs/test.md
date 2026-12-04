# IACP 测试文档

> 项目：IACP 智能体协同平台（Intelligent Agent Collaboration Platform）
> 更新日期：2026-12-04

## 1. 测试体系总览

| 层级 | 框架 | 规模 | 运行入口 |
| --- | --- | --- | --- |
| 后端单元/集成测试 | pytest + pytest-asyncio + pytest-cov | 68 个测试模块，539 条收集（**538 passed / 1 skipped**） | `iacp/backend` 下 `python -m pytest tests` |
| 前端组件测试 | Vitest + Testing Library | 9 个测试文件 | `iacp/frontend` 下 `npm run test:coverage` |
| 前端静态检查 | ESLint / Prettier / lint-staged | 全量源码 | `npm run lint` |
| 端到端测试（E2E） | Playwright | 8 个 spec，**26 条用例**（另 1 条 `LIVE_MODEL=1` 真实链路用例，默认跳过） | `iacp/frontend` 下 `npm run e2e` |
| 后端静态检查 | Ruff（版本锁定 0.8.4） | `app scripts tests` | `ruff check app scripts tests` |
| 变异测试 | mutmut（build_changes 专项） | 1 个专项测试集 | `test_build_changes_mutation.py` |

覆盖率门禁：CI 强制 `--cov-fail-under=55`，当前全仓行覆盖率 **63.93%**（7527/11774）。

依赖锁定：`iacp/backend/requirements.lock` 以 pip 约束文件（`-c`）方式将直接依赖锁定为验证过的精确版本，CI 两个后端相关 job 安装依赖时统一施加，防止解析漂移（Ruff 未锁版本导致 CI 失败事件的制度化防线）。

## 2. 后端测试（pytest）

### 2.1 测试基础设施

- **异步优先**：全部以 `pytest-asyncio`（STRICT 模式）驱动，无同步阻塞调用；每个用例独立事件循环，DB/Redis 连接池在用例间显式重置与 dispose（见 `tests/conftest.py` 与 `test_email_retry.py` 的 `_dispose_engine_between_loops`）。
- **种子账号 fixture**：`conftest.py` 提供 `seed_users` fixture——目标库无 `admin` 时按 role/status 落库创建 `admin`（Admin@12345）与 `demo_user`（Demo@12345），供权限、审计、上传等测试直接取管理员上下文。
- **CI 空库复现**：`backend/scripts/create_ci_scratch_db.py` 创建与 CI 完全一致的全新库（Alembic `upgrade head` + `seed_skills.py`），用于忠实复现 CI 的 pytest 行为。
- **隔离测试**：`round33` 并发/部署测试使用 `tmp_path` SQLite 独立库，不依赖共享 PostgreSQL。

### 2.2 功能回归测试

| 测试模块 | 覆盖内容 |
| --- | --- |
| `test_audit_chain.py` | 审计哈希链：盖章、篡改检测、保留期清理与锚点续链 |
| `test_business_audit.py` | 项目与知识条目的字段级变更必须落审计链 |
| `test_email_notify.py` | 任务终态邮件通知：配置门控、报文生成、SMTP 发送与旁路容错 |
| `test_email_retry.py` | 指数退避重试、退信分类（bounced 不重试）、限流 skipped、投递留痕 |
| `test_upload_chunks.py` | 分片上传（断点续传）init/chunk/complete/abort 全流程与安全边界 |
| `test_upload_gc.py` | 分片上传会话 GC：超时 uploading 会话与孤儿分片目录清理 |
| `test_zip_nested.py` | ZIP 内容级检测：嵌套归档递归深度与可执行魔数 |
| `test_storage_backend.py` / `test_storage_fake.py` | 本地/OSS 存储后端（假 oss2 模块替身，不联网）与回收站语义 |
| `test_agent_service.py` | Agent 服务层：心跳超时判定（naive/aware 归一化）、批量状态刷新节流与 force、busy/online/error 状态写辅助、索引重建单飞调度合并与容错 |
| `test_projects_list.py` | 项目列表分页回归（offset/limit 必须真实生效） |
| `test_project_acl.py` | 项目资源 ACL：授权层级、临时授权过期、转交与可见列表 |
| `test_permission_registry.py` / `test_path_rules.py` | 权限点注册表 seed/增删改/动态路径匹配/缓存失效；路径规则回退语义 |
| `test_device_risk.py` / `test_recovery_codes.py` | 设备信誉与分级挑战；TOTP 恢复码生成/单次消费/再生成作废 |
| `test_race_conflict.py` | 竞速文件冲突不静默覆盖、逐条留痕、冲突裁决接口 |
| `test_intent_parser.py` | 意图解析（自然语言 → 结构化意图） |
| `test_llm_client.py` / `test_rag.py` / `test_kms.py` | LLM 客户端、RAG 检索、KMS 密钥源抽象（file/env 后端）及其接入 jwt_keys 主链路（含只读后端轮换跳过） |
| `test_validator.py` | 执行结果验证器 |
| `test_self_healing.py` | 自愈模块：断路器、降级策略、自适应参数 |
| `test_autoscaler.py` / `test_scheduler_version.py` | 扩缩容看门狗（空闲判据用 `last_task_finished_at`，心跳新鲜但刚干完活的实例不会被暂停）、调度器版本协商与暂停过滤 |
| `test_task_queue.py` | 任务持久化队列：Task+SubTask 原子创建（中途异常不留空任务）、孤儿任务自动重投（running→pending 累计次数）、超上限才收敛 failed |
| `test_dual_profile.py` | 双执行面：档位固定与校验、Flash/Pro 分发（外部模式队列/Outbox）、Pro 同事务命令、Outbox 发布与重试、通知消息契约与去重、节点幂等、Checkpoint 恢复（已完成节点不重跑）、Neo4j/AutoGen/CrewAI 扩展隔离 |
| `test_metrics_smoothing.py` | 成功率贝叶斯平滑（冷启动/低样本权重稳定） |
| `test_health.py` | 健康检查端点 |
| `test_execution_contracts.py` | 执行结果契约（信封结构与回退语义） |

### 2.3 轮次回归测试（round8–round37）

每一轮人工/AI 审查发现的缺陷都沉淀为独立的回归测试模块，防止修复项回退，构成项目的"缺陷考古层"：

| 轮次 | 主题 |
| --- | --- |
| round8 / round9 | 遗留状态收敛；知识库跨用户隔离与入库脱敏 |
| round10–round13 | 运行时韧性；时区序列化/中间态并发/后台任务生命周期；prompt 体积预算；技能触发词显式调用 |
| round14–round17 | 证据入库异步化；证据幂等写入；自愈/降级链路"越救越死"修复；全局并发闸门与 messages 清理 |
| round18–round20 | 项目级代码生成（文件规划/契约上下文/落盘合并校验）；无项目产物丢失与连接占用；部分落盘（半成品项目） |
| round21–round24 | 沙箱编译验证；messages 清理可验证；超时收敛/槽位泄漏/续跑/手动重验；沙箱隔离与跨进程项目写锁 |
| round25–round29 | 三处"没验证却说验证通过"的假阳性；启动验证（能导入≠能起来）；重复提交幂等；提交限流；TS 启动验证 |
| round30–round33 | OS 级进程资源限制；严格模式 fail-open 与手动验证滥用保护；隔离/未验证滑动收口；并发压测与部署层审计 |
| round35–round37 | 多模型路由；负载感知调度/并行竞速归并/兜底模板；审计日志与 RBAC 矩阵；上传路由/密码生命周期/TOTP 防重放 |

另有整体审查回归：`test_critical_fixes.py`（第五轮致命/高危）、`test_lowrisk_fixes.py`（第六轮低危）、`test_fk_delete_fixes.py`（第七轮外键删除失败）、`test_full_scan_fixes.py`（全项目扫描）、`test_third_round_fixes.py`（第三轮审查）。

### 2.4 变异测试

- `test_build_changes_mutation.py`：`build_changes` 字段级 diff 专项测试集，作为 mutmut 变异测试的 runner 目标，衡量 diff 逻辑对等价变异体的鲁棒性。
- `test_build_changes_copy_sync.py`：守护测试，保证变异目标副本与真实实现逐字同步，防止双源漂移。

### 2.5 真实模型全链路验收（可选）

CI 的 E2E 会拦截业务接口返回桩数据，证明的是"页面与接口流程可用"。要证明"多 Agent 真能拼出可编译项目"，在配好模型 Key、后端与 Agent 已启动的本地/预发环境运行：

```bash
cd iacp/backend
python scripts/live_fullchain_check.py      # 走真实 /intents → /tasks → /executions 全链路
```

脚本输出意图解析耗时、子任务完成率、项目文件数与各验证阶段错误数；任务未达 `completed` 时以非零码退出。前端对应有一条 `LIVE_MODEL=1` 的 Playwright 用例（`e2e/fullchain.spec.ts`），默认跳过。

## 3. 前端组件测试（Vitest）

> 项目 IDE 已并入主前端（`/ide`），只读的 `iacp/ide-frontend` 已移除，前端只保留一套 API/登录/编辑器代码。

| 测试文件 | 覆盖内容 |
| --- | --- |
| `src/pages/__tests__/Dashboard.test.tsx` | 仪表盘页渲染与数据展示 |
| `src/pages/__tests__/Knowledge.test.tsx` | 知识库页列表与操作 |
| `src/pages/__tests__/Login.test.tsx` | 登录页表单校验与提交 |
| `src/pages/__tests__/Tasks.test.tsx` | 任务编排页 |
| `src/pages/__tests__/Users.test.tsx` | 用户管理页 |
| `src/__tests__/i18nRuntime.test.ts` | i18n 运行时切换与回退 |
| `src/__tests__/tokenStore.test.ts` | JWT 令牌存取 |
| `src/__tests__/uploader.test.ts` | 分片上传前端逻辑 |
| `src/__tests__/useDraft.test.ts` | 意图草稿离线恢复 hook |

## 4. 端到端测试（Playwright）

配置：`frontend/playwright.config.ts`，单 worker 串行执行，失败保留 trace 与截图；本地 `retries=0` 保证问题尽早暴露，CI 环境 `retries=1` 吸收偶发 flake。本地默认复用本机 Chrome（`channel=chrome`），CI 用 Playwright 自带 Chromium（`E2E_CHANNEL=chromium`），登录通过真实表单走 `/auth/login`（`e2e/helpers.ts`）。

| Spec | 用例数 | 覆盖内容 |
| --- | --- | --- |
| `a11y.spec.ts` | 9 | axe-core 自动审计：仪表盘/意图/编排/监控/知识库/技能/用户/健康 8 页面 + 登录页，0 条 WCAG 2.1 A/AA 违规 |
| `login.spec.ts` | 3 | 空表单校验、语言切换、管理员真实登录进入仪表盘 |
| `users.spec.ts` | 4 | 用户列表角色/状态标签、关键词过滤、管理员按钮禁用、禁用二次确认 |
| `keyboard.spec.ts` | 4 | Skip-link 焦点链、菜单方向键导航、Esc 关弹窗焦点归还、纯键盘登录 |
| `mobile.spec.ts` | 2 | 390×844 视口：窄屏无横向溢出、侧栏收起（轮询等待 antd 0.2s 宽度过渡落定）、表格容器内横向滚动 |
| `i18n.spec.ts` | 2 | 登录页英文切换、15 个页面无残留中文文案 |
| `draft.spec.ts` | 1 | 意图离线草稿：刷新恢复、丢弃后不再提示 |
| `fullchain.spec.ts` | 1（+1 可选） | 桩模式：意图提交 → 编排 → 任务完成态可视化全链路；`LIVE_MODEL=1` 时改跑真实模型全链路（默认跳过） |

E2E 数据准备：CI 用全新库走 Alembic 迁移 + `scripts/seed_e2e_users.py` 建 admin/demo_user；`mobile.spec.ts` 内置 `seedProjects()` 经 `/api/v1/projects/upload` 用最小合法 ZIP 种项目，保证表格断言在空库下有据可依。

## 5. CI 流水线（GitHub Actions）

`.github/workflows/ci.yml`，push/PR 触发，四个检查 job（分支保护当前要求 backend/frontend/e2e 三项）：

| Job | 环境 | 步骤 |
| --- | --- | --- |
| 后端 pytest | Python 3.11 + PostgreSQL 16 + Redis 7 service 容器 | 装依赖（`-c requirements.lock` 锁定版本）→ Ruff（0.8.4）→ Alembic 迁移 → 导入技能库 → pytest + 覆盖率门禁（≥55%） |
| 前端 lint / 组件测试 / 构建 | Node 22 | `npm ci` → ESLint → `npm run test:coverage`（v8 覆盖率阈值生效）→ `npm run build` |
| 部署清单静态校验 | Ubuntu + Docker Compose + PyYAML | `docker compose config -q` → `python iacp/scripts/validate_manifests.py` |
| Playwright 端到端 | Node 22 + Python 3.11 + PG/Redis 容器 | 装依赖（`-c requirements.lock`）→ 安装 Chromium（`--with-deps`）→ 迁移 → 启动后端（健康检查等待）→ `seed_e2e_users.py` → `npm run e2e`（CI 下 1 次重试） → 失败上传 playwright-report |

## 6. 本地运行方式

```bash
# 后端单元测试（指向本地 scratch 库，与 CI fresh DB 一致的环境变量）
cd iacp/backend
set DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/iacp_ci
set REDIS_URL=redis://localhost:6379/0
set SECRET_KEY=ci-test-secret
set BOOTSTRAP_ADMIN_TOKEN=ci-bootstrap-token
venv\Scripts\python.exe -m pytest tests --cov=app --cov-fail-under=55

# 前端组件测试（含覆盖率阈值）与构建
cd iacp/frontend
npm run test:coverage
npm run build

# E2E（CI 等价模式：Chromium + 8010 后端；本地复现可用 8011 实例）
set E2E_CHANNEL=chromium
set VITE_BACKEND_ORIGIN=http://127.0.0.1:8010
npm run e2e
```

注意事项：

- Windows 下 pytest 前需 `set PYTHONIOENCODING=utf-8`，避免中文 docstring/断言输出乱码。
- E2E 登录依赖 `seed_e2e_users.py` 建立的账号（admin / Admin@12345），后端启动时 `BOOTSTRAP_ADMIN_TOKEN` 必须在进程启动前设置。
- 变异测试目标副本改动后必须同步真实实现并保持 `test_build_changes_copy_sync.py` 通过。
