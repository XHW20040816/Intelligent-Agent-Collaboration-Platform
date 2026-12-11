# 第三方组件与素材声明（THIRD PARTY NOTICES）

本仓库（IACP，Intelligent Agent Collaboration Platform）自身代码以 MIT 许可发布，见根目录 `LICENSE`。
以下列出随仓库一同分发的第三方内容及其许可状态，用于满足 MIT / Apache-2.0 等许可对「保留版权与许可声明」的要求。

## 1. 运行时依赖

Python 依赖见 `iacp/backend/requirements.txt`，前端依赖见 `iacp/frontend/package.json`。
两者均为通用开源库（FastAPI、SQLAlchemy、Alembic、pydantic、React、Ant Design、Vite、Playwright 等），
以各自原始许可（多为 MIT / Apache-2.0 / BSD）分发，未在本仓库内做修改或再发布，安装时由包管理器按其许可条款拉取。
如需生成完整清单，可在 `iacp/backend` 下执行 `pip-licenses --format=markdown`、在 `iacp/frontend` 下执行 `npx license-checker --summary`。

## 2. 内置技能包（`iacp/backend/skills/`）

这些目录是**第三方技能定义包**（SKILL.md + 参考文档 + 少量脚本），随仓库分发以便开箱可用。逐个来源与许可如下：

| 技能目录 | 来源 | 声明的许可 | 说明 |
| --- | --- | --- | --- |
| `brainstorming`、`dispatching-parallel-agents`、`executing-plans`、`finishing-a-development-branch`、`receiving-code-review`、`requesting-code-review`、`subagent-driven-development`、`systematic-debugging`、`test-driven-development`、`using-git-worktrees`、`using-superpowers`、`verification-before-completion`、`writing-plans`、`writing-skills` | obra/superpowers（社区技能集） | MIT | 沿用上游 MIT 条款，版权归原作者 |
| `karpathy-guidelines` | 社区整理（源自 Andrej Karpathy 的编码建议） | MIT（frontmatter 声明） | 文本整理，非官方发布物 |
| `pptxgenjs` | https://github.com/gitbrent/PptxGenJS | MIT | 仅包含使用说明文档，未内置其 JS 源码；运行时通过 npm 安装 |
| `ui-ux-pro-max`、`ui-styling`、`design`、`design-system`、`brand`、`banner-design`、`slides` | 社区 UI/UX 技能集 | 部分 frontmatter 标注 MIT，`ui-ux-pro-max`、`brand`、`banner-design`、`slides` 未标注 | 若用于公开发布，需按上游仓库逐项确认许可 |
| `chinese-thesis-workbench` | 本地/课程整理 | 目录内含 LICENSE 文件 | 以该 LICENSE 为准 |

**已知限制（需在公开发布前处理，不影响本机演示与答辩使用）**：
`ui-ux-pro-max`、`brand`、`banner-design`、`slides` 四个目录在包内没有 LICENSE 文件、frontmatter 也未声明许可，
其上游仓库与授权条款无法从包内自证。若本项目要公开发布或商用，应二选一：
① 找到上游仓库补齐 LICENSE 与版权声明；② 从 `iacp/backend/skills/` 移除这四个目录
（移除后技能中心仍可用，仅少四项设计类技能，`scripts/seed_skills.py` 会自动跳过缺失目录）。

## 3. 图片、字体与视觉素材

- 登录页/仪表盘背景图为本地生成的 AI 图像，位于 `iacp/frontend/public/art/`，不含第三方版权素材。
- 前端字体使用系统字体栈与 Google Fonts 公共字体（如 `Noto Serif SC`），按其 SIL Open Font License 使用。
- 图标来自 Ant Design Icons（MIT）。

## 4. 论文、文档与图表

`docs/` 下的设计文档、实验结论与图表均由本项目作者撰写/生成；引用的外部数据与论文在正文中给出出处。

---

如发现遗漏或归属错误，请在 issue 中指出，我们会补正。