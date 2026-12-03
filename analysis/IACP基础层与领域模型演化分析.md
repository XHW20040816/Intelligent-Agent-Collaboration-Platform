# IACP 基础层与领域模型演化分析

- **分析对象**：`D:/idea项目/毕设(最终版）`（IACP — 多智能体协同编程系统）
- **分析日期**：2026-12-03
- **分析角度**：角度二 · 这套架构是怎么演化来的，从提交历史还原设计演进
- **证据口径**：全部结论来自 `git log/show/diff/cat-file` 实测；推断单独标注

## 结论先行

IACP 在 **7 天（2026-11-27 ~ 12-03）内**从单体初始提交演化为一个带安全加固、动态权限、调度竞速、分片上传、CI 门禁的完整平台。演化呈现三条清晰主线：**①配置从代码常量迁到数据库/环境变量/运行时解析；②安全从静态令牌升级为设备信誉+TOTP+审计哈希链；③调度从静态评分升级为版本协商+Beta 平滑+自动扩缩**。一个易被误判的事实：**36 次提交不是"重复提交"，而是两条平行分支（main 29 次 / main-history-cleaned 7 次，无 merge）**，两链在清理本地文件后 tree 收敛。

---

## 一、完整时间线（提交号 + 日期 + 阶段标签）

> 实测命令：`git log --format="%h|%ad|%s" --date=format:"%Y-%m-%d %H:%M" --all --reverse`

### 阶段 A · 初始提交（11-27 23:14）
| 提交 | 说明 |
| --- | --- |
| `4b6baa3` / `854531b` | Initial commit: IACP 多智能体协同编程系统（两条分支各自的初始提交） |

### 阶段 B · 功能加固（12-02 17:42 ~ 18:21）
| 提交 | 说明 |
| --- | --- |
| `3c22ede` / `d87c464` | feat: harden auth, permissions, agent scheduling and test coverage |
| `e6ef98c` / `d8d634b` | ci: seed skills, install test deps, run node 22 |
| `be49912` / `af67c05` | fix(i18n): localize knowledge empty state and builtin role labels |
| `e2217b0` / `908e274` | docs: record green GitHub Actions run |

### 阶段 C · 安全与权限加固（12-02 20:01 ~ 12-03 20:13）
| 提交 | 说明 |
| --- | --- |
| `02d9212` / `ba1f8cf` | fix: 修复上传路由回归并完成第 37 轮安全加固 |
| `cb33866` / `b8df2c7` | chore: stop tracking local papers and IDE settings |
| `69d783b` | feat: harden auth with device risk, recovery codes and audit chain |
| `f11da64` | feat: dynamic permission registry, path rules and project ACL |
| `ac97750` | feat(audit): 业务对象变更留痕扩展到项目与知识条目 |

### 阶段 D · 调度范式切换（12-03 17:26）
| 提交 | 说明 |
| --- | --- |
| `2bbcc2a` | feat: race conflict ledger, smoothed metrics, version negotiation and autoscaler |

### 阶段 E · 上传与存储（12-03 15:39 ~ 20:32）
| 提交 | 说明 |
| --- | --- |
| `0e53a09` | refactor: move source images into frontend assets |
| `4ff8483` | test: support Node 26 localStorage in Vitest |
| `8ae5e3f` | chore: keep local-only materials out of the repository |
| `0a6d860` | feat: zip content inspection, storage recycle bin and backup verification |
| `6d7669e` | feat: chunked uploads, email retry with delivery log, CI coverage gates and pre-commit |
| `9860e41` | feat: mobile adaptation, chunked upload UI, i18n examples and a11y live region |
| `c67849b` | fix: upload session GC, whole-file sha256 and chunked upload cancel |
| `597a3b9` | fix(terraform)+feat(scripts): provider schema 验证与邮件链路本机联调 |
| `3d6c9ad` | feat(eng): 前端分包与队列、后端性能基线与变异测试、提交钩子统一 |

### 阶段 F · CI 修复与工程化收口（12-03 21:09 ~ 23:01）
| 提交 | 说明 |
| --- | --- |
| `55b8aff` | fix(security)+perf(frontend)+chore: 六项复查问题全量修复 |
| `48984c3` | 修复 CI 七连红：Ruff 版本锁定与 77 项违规清理、stream_via_agent 缺失实现、E2E 空库种子与收起动画断言 |
| `bbb3b02` | 修复 test_email_retry 全量跑偶发失败：测试前 dispose 引擎丢弃旧事件循环连接 |
| `e4dded6` | 新增测试文档 test.md |
| `f7ab02c` | 提升 CI 抗抖动与依赖锁定，补齐 agent_service 关键路径测试 |
| `d61ca53` | 仓库瘦身与工程化收口：解除运行产物跟踪、ruff 显式规则集、迁移版本动态解析 |
| `dfa993a` | 解除 pptxgenjs 技能上游库源码跟踪（46MB） |
| `297fe82` | 修复 ide-frontend 开发代理硬编码 8000：改为 VITE_BACKEND_ORIGIN 环境变量驱动 |

---

## 二、关键事实澄清：成对提交 ≠ 重复提交

初看日志，很多提交成对出现（相同 message、相同时间、不同 hash，如 `4b6baa3`/`854531b`、`3c22ede`/`d87c464`）。实测确认这是**两条平行分支**，不是同一提交的重复：

| 检查项 | 实测结果 | 证据命令 |
| --- | --- | --- |
| 分支 | `main` 29 提交；`main-history-cleaned` 7 提交；无 merge 提交 | `git branch -a -v`、`git log --oneline <branch>` |
| 初始提交 tree | `4b6baa3` = `8a2fc51…`；`854531b` = `3eeddc7…`，**不同** | `git rev-parse <hash>^{tree}` |
| 两初始提交差异 | `337 files changed, 53822 deletions(-)`；`4b6baa3` 504 文件 vs `854531b` 167 文件 | `git diff --shortstat 4b6baa3 854531b` |
| 剥离内容 | 主要是 `.trae/skills`（250 项）等本地材料 | 推断（基于 diff 文件分布） |
| 后期 tree 收敛 | `cb33866^{tree}` 与 `b8df2c7^{tree}` 均为 `f71bca96…` | `git rev-parse cb33866^{tree} b8df2c7^{tree}` |

**结论**：`main-history-cleaned` 是一条从初始提交起就剔除本地材料的"干净历史"分支，两链最终 tree 收敛。**推断**：用途是给答辩/归档提供一个不含本地论文、IDE 设置的仓库视图。

---

## 三、决定性重构提交逐个分析

### 3.1 `69d783b` — 认证安全体系重构（22 files, +1293/-16）

实测 `git show --stat 69d783b`：新增 `core/kms.py`（KMSProvider Protocol）、`services/device_risk.py`、`services/audit_chain.py`（sha256 链 + 锚点）、`services/recovery_code.py`；`auth_service.py` 风控顺序改为「IP 封禁 → 锁定 → 限流 → 分级挑战 → TOTP/恢复码」。

**语义变化**：认证从"账号密码 + JWT"升级为"设备信誉 + MFA + 恢复码 + 不可篡改审计链"的完整信任链。这是**领域需求（毕设答辩要展示安全深度）反向驱动基础层（新增 KMS 抽象、哈希链服务）**的典型。

**边界（实测）**：`git grep KMSProvider HEAD -- '*.py'` 仅命中 `core/kms.py:4,23,91`，`jwt_keys.py` 未接入 KMS。即 **KMS 抽象尚未落地主链路**，仍是"预留插槽"。

### 3.2 `f11da64` — 权限治理范式切换（18 files, +1408/-24）

实测 diff：`required_permission()` 从静态常量改为"先查 DB 最长前缀路径规则，未命中回退 `_builtin_required_permission`"；新增权限点 CRUD、Redis 失效广播、项目 ACL 临时授权。

**语义变化**：权限从"代码常量"迁到"数据库规则 + 管理界面在线编辑"，新增业务资源不再需要改代码重启。这是**配置下沉**的标志性提交。

### 3.3 `2bbcc2a` — 调度范式切换（20 files, +692/-15）

实测：新增 `supports_version()`（心跳上报 capabilities 版本）、paused 实例剔除、`smoothed_rate()` Beta 平滑、新增 `services/autoscaler.py`（队列深度软扩缩）。语义变化：调度从"静态语义分"升级为"语义分 - 负载惩罚 - 心跳陈旧惩罚 + Beta 平滑成功率 + 版本门控"。

### 3.4 `d61ca53` — 工程化收口（112 files, +416/-262）

实测 diff（`git show d61ca53 -- app/main.py`）：

```diff
-EXPECTED_MIGRATION = "f2a3b4c5d6e0"
+def _alembic_head() -> str | None:
+    heads = ScriptDirectory(migrations_dir).get_heads()
+    return heads[0] if len(heads) == 1 else None
-    if version != EXPECTED_MIGRATION:
+    if version != expected:
```

**语义变化**：迁移版本号从"手写常量"改为"运行时解析 head"，杜绝"常量停在上一版导致的假告警"——这是**配置下沉到运行时真源**的经典案例。同提交还新增 ruff.toml 显式规则集 `select = ["E4","E7","E9","F","I","W"]`，解除 redis.zip/.pdb/.bak 等运行产物跟踪。

### 3.5 `48984c3` — CI 七连红修复（41 files, +239/-150）

实测：`pip install ruff` → `ruff==0.8.4`（版本锁定）；补齐 `stream_via_agent` SSE 实现避免 NameError；E2E 空库种子与收起动画断言修复。语义变化：从"能跑就行"到"可复现的绿色 CI"。

---

## 四、抽象下沉证据（领域需求反向驱动基础层）

| 提交 | 演化前 | 演化后（实测 diff 证据） |
| --- | --- | --- |
| `f11da64` | 权限点与路径规则是代码常量 | 迁入 DB + Redis 失效广播：`required_permission()` 先查 DB 最长前缀规则，未命中回退 `_builtin_required_permission` |
| `297fe82` | `target: 'http://localhost:8000'` 硬编码 | `const backendOrigin = env.VITE_BACKEND_ORIGIN \|\| 'http://localhost:8010'` |
| `f7ab02c` | `level="DEBUG"` 硬编码 | `level=settings.console_log_level.upper()` |
| `d61ca53` | `EXPECTED_MIGRATION = "f2a3b4c5d6e0"` 常量 | `_alembic_head()` 运行时从迁移目录解析 |
| `69d783b` | 无 KMS 抽象 | 新增 `KMSProvider` Protocol + `build_provider()`（**但尚未接入 jwt_keys，属预留插槽**） |

**规律**：后 1/3 的提交大量在做"把硬编码换成真源"——数据库规则表、环境变量、运行时解析。这是项目从"演示原型"走向"可配置系统"的标志。

---

## 五、重命名对照表（实测）

`git log --diff-filter=R --summary --all` 仅 2 个提交命中：

| 提交 | 重命名 | 数量 | 相似度 |
| --- | --- | --- | --- |
| `0e53a09` | `picture → iacp/frontend/public/art/source` | 11 项 | 100% |
| `cb33866` | `.trae/skills → iacp/backend/skills` | 252 项 | 100% |

`iacp/backend/app`、`iacp/frontend/src`、`iacp/ide-frontend/src` 命中为空——**核心源码无重命名级重构**。演化主要通过"在同一文件内新增/替换语义"完成，而非目录级搬迁。

---

## 六、演化规律对比表（≥6 维度）

| 维度 | 演化前 | 演化后 | 证据提交 |
| --- | --- | --- | --- |
| 认证 | 4 个基础端点（登录/注册/刷新/改密） | 设备信誉 + 分级挑战 + TOTP + 恢复码 + 审计链 | `4b6baa3` → `69d783b` |
| 权限 | 无 `permissions.py` 或静态常量 | DB 注册表 + 路径规则 + 项目 ACL + 临时授权 | `3c22ede` → `f11da64` |
| 令牌管理 | 单 `settings.jwt_secret_key` | 密钥环（kid）+ rotate 脚本 + KMS 抽象插槽 | `3c22ede` → `69d783b`（KMS 未落地） |
| 存储 | 本地盘单后端 | 分片上传 + 回收站 + 备份校验 + OSS 双后端 | `0a6d860`/`6d7669e`/`c67849b` |
| 调度 | 静态语义分 | 版本协商 + Beta 平滑成功率 + 竞速冲突台账 + 自动扩缩 | `3c22ede` → `2bbcc2a` |
| 测试/CI | 无门禁 | pytest 覆盖率 ≥55% + vitest 阈值 + E2E + ruff 锁定 + 依赖锁 + 分支保护 | `e6ef98c`/`6d7669e`/`48984c3`/`f7ab02c`/`0f39b81` |
| 配置治理 | 硬编码常量 | DB 规则表 / env / 运行时解析 head | `f11da64`/`297fe82`/`d61ca53` |
| 审计 | 请求日志 | 业务对象字段级 before/after + 哈希链 | `69d783b`/`ac97750` |

### 驱动力量（推断）

1. **范式觉醒**：从"能演示"到"可信系统"——安全、审计、权限治理集中爆发（阶段 C）。
2. **领域需求反向驱动基础层**：MFA/审计需求催生 KMS 抽象、哈希链服务；竞速需求催生调度层重构。
3. **工程化反噬**：CI 七连红、运行产物入库、硬编码端口等问题在收尾阶段被系统性清理（阶段 F）。

---

## 七、结论

IACP 的演化不是"代码越写越多"，而是**三条主轴的持续收敛**：配置真源化、安全纵深化、调度智能化。最值得注意的两点：其一，成对提交是平行分支而非重复，说明项目有"干净历史"归档意识；其二，KMS 抽象、动态权限注册表等"预留插槽"体现了面向演化的设计意图，但 KMS 尚未接入主链路——这是演化未完成的部分，诚实记录于此。架构实现见《IACP架构实现分析》，设计动机的第一性原理深挖见《IACP第一性原理与设计巧思分析》。
