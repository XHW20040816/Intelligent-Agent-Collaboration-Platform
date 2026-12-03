# 分支保护与必需检查配置指南

GitHub 分支保护无法通过代码仓库内的文件声明，需要在仓库设置中手工启用。
本文记录本仓库要求的保护规则，供新克隆者/管理员按清单配置。

## 操作路径

仓库页面 → Settings → Branches → Add branch ruleset（或 Branch protection rules）
→ 分支模式填 `main`。

## 必需配置项

| 配置项 | 值 | 原因 |
| --- | --- | --- |
| Require a pull request before merging | 开启（单人项目可关闭，但保留必需检查） | 避免直接 push 未验证代码 |
| Require status checks to pass | 开启，必需检查见下表 | CI 未过不允许合入 |
| Require branches to be up to date | 开启 | 防止用旧基线通过检查 |
| Do not allow bypassing the above settings | 开启 | 管理员也必须过 CI |
| Require signed commits | 可选 | 提交来源可追溯 |
| Restrict force pushes / deletions | 默认开启 | 保护主分支历史 |

## 必需检查（与 .github/workflows/ci.yml 的 job 名一致）

- `后端 pytest`（job: backend）
- `前端 lint / 组件测试 / 构建`（job: frontend）
- `Playwright 端到端`（job: e2e）

## 覆盖率门禁调节

后端覆盖率阈值默认 `55`，可通过仓库 Variables 调整：

Settings → Secrets and variables → Actions → Variables → New variable
→ Name: `COV_FAIL_UNDER`，Value: 期望阈值（整数）。

阈值只升不降；提升后需同步更新本文档。
