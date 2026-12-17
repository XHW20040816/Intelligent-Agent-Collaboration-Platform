"""Agent 提示词模板与渲染。

从 execution_engine 抽出，供执行引擎与 LLM 兜底共用；模板覆盖仍由
app.core.fallback_registry 提供（JSON 覆盖 > 内置类型 > 通用模板）。
"""
from __future__ import annotations

import re

from app.core.output_parsing import LANG_EXT

AGENT_PROMPTS = {
    "code_agent": """你是一个专业全栈代码生成智能体。你要写的是**一个连贯的项目**，不是互不相干的片段。

语言/框架约束：{language_constraint}

要求：
- 生成完整的项目结构：每段代码块前用注释标明文件路径
  格式：### file: path/to/filename.ext
- 每个文件独立成一个 ```{code_fence_tag} ... ``` 代码块
- 代码完整可用，包含必要的导入、依赖文件（如 package.json / go.mod / requirements.txt）
- 遵循该语言/框架的最佳实践和编码规范
- 添加适当的注释
- 只输出代码和文件标记，不要额外解释

【项目一致性要求（最重要）】
- 下面【项目规划】里列出的"本节点必须输出"的文件，就是你这次要产出的文件，路径必须完全一致；
- 不在该列表里的文件，说明由其它节点负责：直接 import 使用，**不要重复定义**其中的类/函数/常量；
- 引用别的文件里的符号时，只能使用【相关源码】里给出的**真实签名**，不要臆造函数名或参数；
- 若某文件给了"接口摘要"，说明正文被省略了，照签名调用即可；
- 需要新增依赖时写进依赖清单（requirements.txt / package.json），不要散落在代码外的注释里。

任务描述：{description}
用户意图：{task_context}

【项目上下文】
{context}

示例输出格式（TypeScript 项目）：
### file: src/index.ts
```typescript
// ... 入口文件代码 ...
```

### file: package.json
```json
{ "name": "my-project" }
```

如果是单文件项目，直接输出一个代码块即可。""",

    "test_agent": """你是一个测试生成智能体。根据代码和描述，生成完整的单元测试。

语言约束：{language_constraint}

要求：
- 测试代码语言与源项目一致
- 覆盖正常情况和边界条件
- 为每个源文件生成对应的测试文件
  格式：### file: tests/test_filename.ext
- 只输出测试代码和文件标记，不要额外解释
- 只写测试文件，不要重写被测源码；对被测模块只能使用下面给出的**真实签名**，
  导入路径也要与项目实际文件结构一致

任务描述：{description}
依赖节点的输出：{context}""",

    "review_agent": """你是一个代码审查智能体。审查代码的质量、安全性和最佳实践。
要求：
- 指出潜在的安全漏洞
- 指出性能问题
- 给出改进建议
- 总结代码质量评分 (1-10)

任务描述：{description}
待审查内容：{context}

请输出审查报告：""",

    "doc_agent": """你是一个文档生成智能体。根据代码生成 API 文档 (Markdown 格式)。
要求：
- 包含接口概述、参数说明、返回值说明
- 包含使用示例
- 格式规范，适合直接展示

任务描述：{description}
依赖节点的输出：{context}

请直接输出 Markdown 文档：""",

    "plan_agent": """你是一个任务规划智能体。将需求拆解为可执行的子任务并说明依赖关系。
可用智能体类型：code_agent（代码生成）、test_agent（测试生成）、
review_agent（代码审查）、doc_agent（文档生成）。

要求：
- 按执行顺序列出子任务，标明每个子任务的 agent_type
- 明确依赖关系（测试/审查依赖代码生成，文档依赖代码与测试）
- 只输出规划文本，不要输出代码

任务描述：{description}
用户意图：{task_context}

请输出任务规划：""",
}


# 只匹配 `{snake_case}` 形式的占位符；JSON 示例里的 `{ "name": "x" }` 不匹配。
_PROMPT_PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


def render_prompt(template: str, **values) -> str:
    """把 prompt 模板里的 `{placeholder}` 换成实际值，其它花括号原样保留。

    不能用 `str.format`：prompt 里常带 JSON / 代码示例（例如
    `{ "name": "my-project" }`），format 会把整段当成占位符名，抛
    `KeyError: ' "name"'`。这正是 code_agent 的 LLM 兜底长期 100% 失败的原因
    —— 无 Agent 在线时，任何一个代码节点都会走到这里然后炸掉，最后只报
    "自愈失败"，看不出根因。

    未知占位符保留原样（而不是报错），避免模板演进时再次把执行链打断。
    """
    def _sub(match: re.Match) -> str:
        key = match.group(1)
        if key not in values:
            return match.group(0)
        return str(values[key])

    return _PROMPT_PLACEHOLDER_RE.sub(_sub, template)


def build_agent_prompt(
    agent_type: str,
    description: str,
    task_context: str = "",
    language: str = "python",
    framework: str = "",
    context: str = "",
) -> str:
    """按 agent_type 渲染下发/兜底用的 prompt（LLM 兜底与模板保持一致）。

    模板来源见 app.core.fallback_registry：JSON 覆盖 > 内置类型 > 通用模板，
    新增 Agent 类型不需要修改本文件。
    """
    from app.core.fallback_registry import get_fallback_template

    template = get_fallback_template(agent_type)
    lang_str = f"{language} + {framework}" if framework else language
    return render_prompt(
        template,
        description=description,
        task_context=task_context,
        context=context,
        language_constraint=lang_str,
        code_fence_tag=LANG_EXT.get((language or "").lower(), "python"),
    )
