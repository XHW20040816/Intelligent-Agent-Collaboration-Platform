import json

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.knowledge_base import get_context_for_intent
from app.core.llm_client import (
    ModelConfig,
    chat_completion_with_config,
    resolve_first_agent_config,
)
from app.core.project_manifest import (
    conflict_files,
    normalize_node_files,
    normalize_project_spec,
    undecided_files,
)
from app.core.skill_loader import get_skills_system_prompt, strip_skill_triggers
from app.pro.plan_audit import (
    audit_project_plan,
    format_audit_issues,
    repair_project_plan,
)
from app.schemas.intent import IntentType

# 有效的 intent_type 值集合，用于校验和回退
VALID_INTENT_TYPES = frozenset(t.value for t in IntentType)

# 模型漏写 acceptance 时的按类型兜底：仍然要落库、仍然会进入执行提示词，
# 不能因为模型偷懒就让“验证条件”退化成空字段。
_DEFAULT_ACCEPTANCE = {
    "code_agent": ["负责的文件存在且通过语法检查", "对外接口与项目清单一致"],
    "test_agent": ["测试文件可运行且全部通过"],
    "review_agent": ["审查报告包含风险、性能与改进建议"],
    "doc_agent": ["文档包含接口、参数、返回值与使用示例"],
    "plan_agent": ["输出包含可执行子任务与依赖关系"],
}

INTENT_SYSTEM_PROMPT = """你是一个意图解析引擎。用户会用自然语言描述一个软件开发任务。
你需要将用户的自然语言输入解析为结构化的 JSON。

解析时遵循意图转译五元组，每个字段都必须显式出现在 JSON 里：
- 目标：target_description（最终产出）+ requirements（功能要求）
- 约束：constraints（技术栈/框架/编码规范）+ semantic_context.constraints（非功能约束）
- 资源：可用智能体类型 (code_agent, test_agent, review_agent, doc_agent) + project_spec 的语言/框架
- 优先级：每个子任务的 priority（1-5，5 最高；同一拓扑层按此排序）
- 验证条件：每个子任务的 acceptance（可逐条检查的验收标准，不能为空）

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
    {"node_id": "1", "agent_type": "code_agent", "description": "...", "dependencies": [], "files": ["app/models/user.py", "requirements.txt"], "priority": 5, "acceptance": ["User 模型可导入", "requirements.txt 包含全部运行依赖"]},
    {"node_id": "2", "agent_type": "code_agent", "description": "...", "dependencies": ["1"], "files": ["app/api/users.py", "app/main.py"], "priority": 4, "acceptance": ["注册/登录接口返回预期状态码", "入口 app/main.py 可启动"]},
    {"node_id": "3", "agent_type": "test_agent", "description": "...", "dependencies": ["2"], "files": ["tests/test_users.py"], "priority": 3, "acceptance": ["测试文件可运行且全部通过"]}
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
    except json.JSONDecodeError as _exc:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("LLM 输出中未找到 JSON 对象") from _exc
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
        # 优先级是显式字段：拓扑层只决定“能不能并行”，层内谁先拿到并发槽
        # 由 priority 决定。模型不写时给中间值 3。
        try:
            priority = int(st.get("priority", 3))
        except (TypeError, ValueError):
            priority = 3
        st["priority"] = max(1, min(5, priority))
        # 验证条件必须是字符串列表：模型可能写成单条字符串或直接省略。
        raw_acceptance = st.get("acceptance")
        if isinstance(raw_acceptance, str):
            raw_acceptance = [raw_acceptance]
        if isinstance(raw_acceptance, list):
            acceptance = [
                str(item).strip() for item in raw_acceptance if str(item).strip()
            ]
        else:
            acceptance = []
        st["acceptance"] = acceptance or list(
            _DEFAULT_ACCEPTANCE.get(
                st["agent_type"], [f"完成子任务：{st['description']}"]
            )
        )
        normalized.append(st)

    for st, raw in zip(normalized, [r for r in subtasks if isinstance(r, dict)], strict=False):
        deps = raw.get("dependencies", [])
        if not isinstance(deps, list):
            deps = []
        mapped = [old_to_new.get(str(d), None) for d in deps]
        st["dependencies"] = [d for d in mapped if d and d in valid_ids]

    return normalized


# 这些缺陷会让“多个节点写同一个文件”或“文件没人写”变成执行期的静默覆盖，
# 必须在规划阶段闭合；入口点缺失属于可降级警告（执行期还有缺件检查兜底）。
_AUDIT_BLOCKING_CODES = {
    "duplicate_file_owner",
    "unowned_file",
    "file_not_in_tree",
    "unknown_dependency",
    "dependency_cycle",
    "subtask_no_files",
    "subtask_missing_acceptance",
}


def _audit_spec(parsed: dict) -> dict:
    """把意图解析结果适配成 audit_project_plan 需要的 spec 结构。"""
    spec = dict(parsed.get("project_spec") or {})
    spec["subtasks"] = [
        {
            "id": str(st.get("node_id") or ""),
            "files": list(st.get("files") or []),
            "acceptance": list(st.get("acceptance") or []),
            "depends_on": list(st.get("dependencies") or []),
        }
        for st in parsed.get("subtasks") or []
        if isinstance(st, dict)
    ]
    return spec


def _apply_audit_repair(parsed: dict, repaired: dict) -> None:
    """把参考修复器的结果写回意图解析结构（子任务 + project_spec）。"""
    project = parsed.get("project_spec")
    if not isinstance(project, dict):
        project = {}
        parsed["project_spec"] = project
    for key in ("language", "framework", "file_tree", "entry_points", "layout"):
        if key in repaired:
            project[key] = repaired[key]

    by_id = {
        str(task.get("id")): task
        for task in repaired.get("subtasks") or []
        if isinstance(task, dict)
    }
    for st in parsed.get("subtasks") or []:
        if not isinstance(st, dict):
            continue
        fixed = by_id.get(str(st.get("node_id") or ""))
        if not fixed:
            continue
        st["files"] = list(fixed.get("files") or [])
        st["acceptance"] = list(fixed.get("acceptance") or [])
        st["dependencies"] = list(fixed.get("depends_on") or [])


def _enforce_project_plan(parsed: dict) -> None:
    """项目级审计—修复：结构性缺陷先修，修不掉的直接阻断解析。

    旧行为只 logger.warning 后继续，执行期两个节点写同一文件时后者覆盖前者。
    现在把“重复归属 / 孤儿文件 / 未知依赖 / 依赖环 / 缺验收”当作规划阻断项：
    先跑确定性修复器闭合；仍有阻断项就抛 ValueError，让意图解析失败并留下
    明确原因，而不是把问题拖到落盘阶段。
    """
    spec = _audit_spec(parsed)
    has_file_plan = bool(
        spec.get("file_tree")
        or spec.get("entry_points")
        or any(task.get("files") for task in spec.get("subtasks") or [])
    )
    project = parsed.get("project_spec")
    if not isinstance(project, dict):
        project = {}
        parsed["project_spec"] = project
    if not has_file_plan:
        # 兼容旧模型/旧测试：完全没有文件级规划时不强行阻断，但把“未执行
        # 项目级审计”记录在案，避免把降级路径说成已经审计通过。
        project["audit"] = {
            "passed": False,
            "enforced": False,
            "issues": [
                {
                    "code": "project_spec_missing",
                    "detail": "模型未提供项目级文件规划，按旧路径执行",
                    "severity": "warning",
                }
            ],
        }
        return

    first = audit_project_plan(spec)
    project["audit"] = {
        "passed": first["passed"],
        "enforced": True,
        "repaired": False,
        "issues": first["issues"],
    }
    if first["passed"]:
        return

    repaired = repair_project_plan(spec, first)
    _apply_audit_repair(parsed, repaired)
    second = audit_project_plan(_audit_spec(parsed))
    blocking = [
        issue
        for issue in second["issues"]
        if issue.get("code") in _AUDIT_BLOCKING_CODES
    ]
    project["audit"] = {
        "passed": not blocking,
        "enforced": True,
        "repaired": True,
        "issues_before": first["issues"],
        "issues_after": second["issues"],
    }
    if blocking:
        raise ValueError(
            "项目级规划审计未通过，已阻断任务创建：\n"
            + format_audit_issues({"issues": blocking})
        )


async def _knowledge_scope(db: AsyncSession, owner_id: str | None):
    """按意图创建者解析知识可见范围；解析失败返回 None（退回严格归属隔离）。"""
    if not owner_id:
        return None
    try:
        from app.core.knowledge_acl import build_scope
        from app.models.user import User

        user = await db.get(User, owner_id)
        if user is None:
            return None
        return await build_scope(db, {"id": user.id, "role": user.role})
    except Exception as exc:  # noqa: BLE001 - 只影响共享知识的可见范围
        logger.warning(f"[IntentParser] 知识可见范围解析失败（退回本人知识）: {exc}")
        return None


async def parse_intent(
    user_input: str, db: AsyncSession, owner_id: str | None = None,
    runtime_profile: str = "flash", model_config: ModelConfig | None = None,
) -> dict:
    """解析用户意图。

    ``model_config`` 显式指定本次解析使用的模型（多模型评测用）；不传时
    仍走 ``resolve_first_agent_config`` 的既有优先级，生产调用行为不变。
    注意：显式传入的配置会清空 fallbacks，避免某个模型失败后静默切换到
    另一个模型，导致评测结果无法归因到被测模型。
    """
    # 触发词（@技能名）是给调度层的指令，不属于任务内容：剔除后再送进 LLM，
    # 否则模型会把 "@ui-ux-pro-max" 当成任务描述抄进子任务里。
    task_text = strip_skill_triggers(user_input) or user_input

    # 从知识库检索四层上下文（Ontology → LLMWiki → RAG → Neo4j 图关联），增强意图解析。
    # owner_id 用于把检索范围限定在发起者自己的证据，避免把其他用户任务的代码/凭据
    # 拼进本次 LLM 提示词；知识条目则按 ACL 放开项目/团队共享（见 knowledge_acl）。
    #
    # 这里再包一层 try：知识库是增强项，它出问题（模型下载失败、向量库锁住）
    # 不该让用户连需求都提交不了。knowledge_base.query 内部已按层降级，
    # 这一层兜的是意料之外的异常。
    try:
        scope = await _knowledge_scope(db, owner_id)
        rag_context = await get_context_for_intent(
            task_text, db, owner_id=owner_id, scope=scope
        )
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
    # 显式传入 model_config 时（多模型评测）以它为准，并清空兜底候选，保证
    # 每次解析可精确归因到被测模型；生产路径不受影响。
    if model_config is None:
        model_config = await resolve_first_agent_config(db, owner_id=owner_id)
    else:
        from dataclasses import replace

        model_config = replace(model_config, fallbacks=[])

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

    # 项目级审计—修复：重复文件归属/孤儿文件/未知依赖/依赖环先修，
    # 修不掉的直接让本次解析失败，避免执行期静默覆盖。
    _enforce_project_plan(result)

    conflicts = conflict_files(result["subtasks"])
    if conflicts:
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
