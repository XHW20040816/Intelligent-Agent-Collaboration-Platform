import json

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.knowledge_base import get_context_for_intent
from app.core.llm_client import chat_completion_with_config, resolve_first_agent_config
from app.core.project_manifest import (
    conflict_files,
    normalize_node_files,
    normalize_project_spec,
    undecided_files,
)
from app.core.skill_loader import get_skills_system_prompt, strip_skill_triggers
from app.schemas.intent import IntentType

# 有效的 intent_type 值集合，用于校验和回退
VALID_INTENT_TYPES = frozenset(t.value for t in IntentType)

INTENT_SYSTEM_PROMPT = """你是一个意图解析引擎。用户会用自然语言描述一个软件开发任务。
你需要将用户的自然语言输入解析为结构化的 JSON。

解析时遵循意图转译五元组：
- 目标：用户想要实现的最终产出
- 约束：技术栈、框架、编码规范等限制
- 资源：可用的智能体类型 (code_agent, test_agent, review_agent, doc_agent)
- 优先级：各子任务的执行优先级
- 验证条件：每个子任务的验收标准

同时提取语义上下文 (semantic_context)，帮助后续智能体理解领域术语和隐含约束：
- domain: 软件开发子领域 (如 web_backend, data_engineering, mobile_app, devops, api_design 等)
- terms: 关键术语及解释 (如 {"JWT": "JSON Web Token 用于无状态身份认证", "CRUD": "Create/Read/Update/Delete 标准操作"})
- constraints: 非功能性约束列表 (如 ["响应时间 < 200ms", "需要单元测试覆盖率 > 80%", "支持 1000 并发"])
- confidence: 上下文提取的置信度 (0-1)

**必须做文件级规划**（project_spec），让多个子任务写出来的代码能拼成一个真正可运行的项目：
- file_tree: 项目将生成的全部文件相对路径（含入口文件、依赖清单、源码、测试）
- entry_points: 可运行入口文件，必须出现在 file_tree 中
- 每个子任务必须用 "files" 声明它负责创建的文件，路径必须取自 file_tree
- 同一个文件只能由一个子任务负责；共享的模型/常量/schema 交由一个子任务定义，
  其它子任务 import 使用，不要各自重复定义
- 依赖清单（requirements.txt / package.json 等）只交给一个子任务，避免互相覆盖

返回格式 (严格JSON，不要包含markdown标记):
{
  "intent_type": "code_generation|code_review|test_generation|doc_generation|full_cycle",
  "target_description": "...",
  "requirements": ["...", "..."],
  "constraints": {"language": "...", "framework": "..."},
  "project_spec": {
    "language": "python",
    "framework": "fastapi",
    "entry_points": ["app/main.py"],
    "file_tree": ["app/main.py", "app/models/user.py", "app/api/users.py", "requirements.txt", "tests/test_users.py"]
  },
  "subtasks": [
    {"node_id": "1", "agent_type": "code_agent", "description": "...", "dependencies": [], "files": ["app/models/user.py", "requirements.txt"]},
    {"node_id": "2", "agent_type": "code_agent", "description": "...", "dependencies": ["1"], "files": ["app/api/users.py", "app/main.py"]},
    {"node_id": "3", "agent_type": "test_agent", "description": "...", "dependencies": ["2"], "files": ["tests/test_users.py"]}
  ],
  "confidence": 0.92,
  "semantic_context": {
    "domain": "web_backend",
    "terms": {"JWT": "JSON Web Token 无状态认证", "CRUD": "Create Read Update Delete"},
    "constraints": ["响应时间 < 200ms", "支持 Bearer Token 认证"],
    "confidence": 0.90
  }
}
"""


def _extract_json(raw: str) -> dict:
    """从 LLM 输出中提取 JSON，容忍前后多余文本与 markdown 代码围栏。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if "```" in text:
            text = text.rsplit("```", 1)[0]
        text = text.strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("LLM 输出中未找到 JSON 对象")
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError as e:
            raise ValueError(f"JSON 解析失败: {e}") from e

    if not isinstance(data, dict):
        raise ValueError("LLM 输出的 JSON 不是对象")
    return data


def _normalize_subtasks(subtasks) -> list[dict]:
    """规范化子任务：补齐缺失字段、去重 node_id、清理无效依赖。"""
    if not isinstance(subtasks, list):
        return []

    normalized: list[dict] = []
    old_to_new: dict[str, str] = {}
    valid_ids: set[str] = set()

    for i, raw in enumerate(subtasks):
        if not isinstance(raw, dict):
            continue
        st = dict(raw)
        old_id = str(st.get("node_id") or f"__auto_{i}")
        new_id = str(i + 1)
        # 重复 node_id 不再覆盖映射，保留首个引用关系
        old_to_new.setdefault(old_id, new_id)
        valid_ids.add(new_id)
        st["node_id"] = new_id
        atype = st.get("agent_type")
        st["agent_type"] = atype if isinstance(atype, str) and atype else "code_agent"
        desc = st.get("description")
        st["description"] = desc if isinstance(desc, str) else ""
        # 文件归属是项目级生成的前提：规范化路径、去重，非法路径直接丢弃
        st["files"] = normalize_node_files(st.get("files"))
        normalized.append(st)

    for st, raw in zip(normalized, [r for r in subtasks if isinstance(r, dict)]):
        deps = raw.get("dependencies", [])
        if not isinstance(deps, list):
            deps = []
        mapped = [old_to_new.get(str(d), None) for d in deps]
        st["dependencies"] = [d for d in mapped if d and d in valid_ids]

    return normalized


async def parse_intent(
    user_input: str, db: AsyncSession, owner_id: str | None = None,
    runtime_profile: str = "flash",
) -> dict:
    # 触发词（@技能名）是给调度层的指令，不属于任务内容：剔除后再送进 LLM，
    # 否则模型会把 "@ui-ux-pro-max" 当成任务描述抄进子任务里。
    task_text = strip_skill_triggers(user_input) or user_input

    # 从知识库检索三层上下文（Ontology 对齐 → LLMWiki 取知识 → RAG 找依据），增强意图解析。
    # owner_id 用于把检索范围限定在发起者自己的证据，避免把其他用户任务的代码/凭据
    # 拼进本次 LLM 提示词。
    #
    # 这里再包一层 try：知识库是增强项，它出问题（模型下载失败、向量库锁住）
    # 不该让用户连需求都提交不了。knowledge_base.query 内部已按层降级，
    # 这一层兜的是意料之外的异常。
    try:
        rag_context = await get_context_for_intent(task_text, db, owner_id=owner_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[IntentParser] 知识库上下文检索失败（按无上下文解析）: {exc}")
        rag_context = ""

    user_content = task_text
    if rag_context:
        user_content = f"{rag_context}\n\n---\n当前用户输入: {task_text}"

    # 加载已启用的技能作为 system prompt 前缀。
    # query 必须传原始 user_input：触发词在里面，技能靠它来点名。
    skills_prompt = await get_skills_system_prompt(
        db, agent_type="plan_agent", query=user_input
    )

    full_system_prompt = skills_prompt + "\n" + INTENT_SYSTEM_PROMPT if skills_prompt else INTENT_SYSTEM_PROMPT

    messages = [
        {"role": "system", "content": full_system_prompt},
        {"role": "user", "content": user_content},
    ]
    # 意图解析：只用发起者自己配置的智能体模型（严格按 owner 取，不借用他人密钥）
    model_config = await resolve_first_agent_config(db, owner_id=owner_id)

    # 只读检索到此结束。此处显式结束事务，把连接还给连接池：
    # 后面是一次几十秒的 LLM 调用，若让读事务一直挂着，这个同步接口在
    # 并发提交时会占满 DB 池（8+12/worker），连健康检查和执行会话都拿不到连接。
    if db is not None:
        try:
            await db.commit()
        except Exception as exc:  # pragma: no cover - 仅影响连接复用，不该中断解析
            logger.debug(f"[IntentParser] 结束只读事务失败（不影响解析）: {exc}")

    raw = await chat_completion_with_config(
        model_config, messages, temperature=0.3, profile=runtime_profile
    )
    result = _extract_json(raw)
    result["subtasks"] = _normalize_subtasks(result.get("subtasks", []))
    # 文件级规划：project_spec 缺字段时从子任务反推，保证下游拿到稳定结构
    result["project_spec"] = normalize_project_spec(result)

    conflicts = conflict_files(result["subtasks"])
    if conflicts:
        # 两个节点声明写同一文件，后写的会覆盖先写的 —— 规划阶段就暴露出来
        logger.warning(
            f"[IntentParser] 文件归属冲突: "
            f"{'; '.join(f'{p} <- {nodes}' for p, nodes in list(conflicts.items())[:5])}"
        )
        result["project_spec"]["conflicts"] = conflicts
    undecided = undecided_files(result["project_spec"], result["subtasks"])
    if undecided:
        logger.warning(f"[IntentParser] 清单中无人负责的文件: {undecided[:5]}")
        result["project_spec"]["undecided"] = undecided

    # 校验 intent_type，LLM 返回非法值时回退到默认
    raw_type = result.get("intent_type", "")
    if raw_type not in VALID_INTENT_TYPES:
        raw_type = IntentType.CODE_GENERATION.value
        result["intent_type"] = raw_type

    # 规范化 semantic_context，LLM 未返回时提供合理默认值
    semantic_context = _normalize_semantic_context(
        result.get("semantic_context"),
        user_input,
        result.get("intent_type", "code_generation"),
    )
    result["semantic_context"] = semantic_context

    # 顶层 confidence 兜底：LLM 漏返时前端不显示置信度，
    # 从已规范化的 semantic_context 回填（保证 0-1 浮点）。
    result["confidence"] = semantic_context["confidence"]

    return result


def _normalize_semantic_context(
    raw_ctx: dict | None,
    user_input: str,
    intent_type: str,
) -> dict:
    """规范化 semantic_context，确保字段齐全且类型正确。

    LLM 可能返回不完整或格式错误的 semantic_context，
    此函数做兜底补全，避免下游 schema 校验失败。
    """
    if not isinstance(raw_ctx, dict):
        raw_ctx = {}

    domain = raw_ctx.get("domain", "")
    if not isinstance(domain, str) or not domain:
        # 根据 intent_type 推断默认 domain
        domain_map = {
            "code_generation": "software_development",
            "code_review": "code_quality",
            "test_generation": "software_testing",
            "doc_generation": "technical_writing",
            "full_cycle": "software_engineering",
        }
        domain = domain_map.get(intent_type, "software_development")

    terms = raw_ctx.get("terms", {})
    if not isinstance(terms, dict):
        terms = {}

    constraints = raw_ctx.get("constraints", [])
    if not isinstance(constraints, list):
        constraints = []

    confidence = raw_ctx.get("confidence", 0.7)
    if not isinstance(confidence, (int, float)):
        confidence = 0.7
    confidence = max(0.0, min(1.0, float(confidence)))

    return {
        "domain": domain,
        "terms": terms,
        "constraints": constraints,
        "confidence": round(confidence, 2),
    }
