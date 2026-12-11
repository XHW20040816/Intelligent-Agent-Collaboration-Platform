# 第三方组件与素材声明（THIRD PARTY NOTICES）

本仓库（IACP，Intelligent Agent Collaboration Platform）自身代码以 MIT 许可发布，见根目录 `LICENSE`。
以下列出随仓库一同分发的第三方内容及其许可状态，用于满足 MIT 等许可对「保留版权与许可声明」的要求。

## 1. 运行时依赖

Python 依赖见 `iacp/backend/requirements.txt`，前端依赖见 `iacp/frontend/package.json`。
两者均为通用开源库（FastAPI、SQLAlchemy、Alembic、pydantic、React、Ant Design、Vite、Playwright 等），
以各自原始许可（多为 MIT / Apache-2.0 / BSD）分发，未在本仓库内做修改或再发布，安装时由包管理器按其许可条款拉取。
如需生成完整清单：`iacp/backend` 下 `pip-licenses --format=markdown`、`iacp/frontend` 下 `npx license-checker --summary`。

## 2. 内置技能包（`iacp/backend/skills/`）

这些目录是**第三方技能定义包**（SKILL.md + 参考文档 + 少量脚本），随仓库分发以便开箱可用。
许可原文已随包放在 `iacp/backend/skills/` 下（逐字复制自上游 LICENSE，未改写）：

| 技能目录 | 上游 | 许可 | 许可原文 |
| --- | --- | --- | --- |
| `ui-ux-pro-max`、`ui-styling`、`design`、`design-system`、`brand`、`banner-design`、`slides` | [nextlevelbuilder/ui-ux-pro-max-skill](https://github.com/nextlevelbuilder/ui-ux-pro-max-skill) | MIT（© 2024 Next Level Builder） | `skills/LICENSE-nextlevelbuilder.txt` |
| `brainstorming`、`dispatching-parallel-agents`、`executing-plans`、`finishing-a-development-branch`、`receiving-code-review`、`requesting-code-review`、`subagent-driven-development`、`systematic-debugging`、`test-driven-development`、`using-git-worktrees`、`using-superpowers`、`verification-before-completion`、`writing-plans`、`writing-skills` | [obra/superpowers](https://github.com/obra/superpowers) | MIT（© 2025 Jesse Vincent） | `skills/LICENSE-obra-superpowers.txt` |
| `pptxgenjs` | [gitbrent/PptxGenJS](https://github.com/gitbrent/PptxGenJS) | MIT | 仅含使用说明文档，未内置其 JS 源码；运行时由 npm 安装 |
| `karpathy-guidelines` | 社区整理的 Karpathy 编码建议 | MIT（SKILL.md frontmatter 声明） | 纯文本整理，非官方发布物 |
| `chinese-thesis-workbench` | 本地/课程整理 | 以目录内 LICENSE 为准 | `skills/chinese-thesis-workbench/` 内自带 |

说明：上述技能包在**上游仓库根目录**有 LICENSE，但作者分发时未逐个目录带上许可文件；本仓库因此在
`skills/` 根目录按上游补齐了两份许可原文。若后续新增技能包，请照此把上游许可一并放入。

## 3. 图片、字体与视觉素材

- 登录页/仪表盘背景图为本地生成的 AI 图像，位于 `iacp/frontend/public/art/`，不含第三方版权素材。
- 前端字体使用系统字体栈与 Google Fonts 公共字体（如 `Noto Serif SC`），按其 SIL Open Font License 使用。
- 图标来自 Ant Design Icons（MIT）。

## 4. 论文、文档与图表

`docs/` 下的设计文档、实验结论与图表均由本项目作者撰写/生成；引用的外部数据与论文在正文中给出出处。

---

如发现遗漏或归属错误，请在 issue 中指出，我们会补正。