"""
技能加载器 — 从数据库加载已启用的技能，按智能体类型过滤后注入 system prompt。

技能调用方式：**显式触发词**。用户在需求文本里写 `@技能名`（也接受 `#技能名`），
该技能就会被注入到这条需求拆出的所有子任务的 prompt 中。没写触发词时只注入
该角色的核心技能（CORE_SKILLS），不再靠关键词猜用户想要什么。

为什么不做关键词猜测：技能正文里"包含""可以""一个"这类通用词到处都是，
按词频/共现打分会让无关技能排到前面（实测"写登录页"曾命中 banner-design）。
让用户显式点名，行为可预期、可解释，排查时也能说清"这条技能为什么被注入"。

预算仍然必须遵守：技能库是人工沉淀的长文档（单个 skill 上万字符），全量拼接
会让每次子任务调用背上十几万字符。因此单条技能截断到 SKILL_CONTENT_MAX_CHARS，
总量控制在 SKILLS_PROMPT_MAX_CHARS，超出的技能只列名字。
"""

import base64
import os
import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.skill import SkillConfig

# 注入预算（字符数）。默认 12000 字符 ≈ 6k tokens，给任务描述、上游产物、
# 输出留足空间；可通过环境变量调整，设 0 表示不限制。
SKILLS_PROMPT_MAX_CHARS = int(os.environ.get("SKILLS_PROMPT_MAX_CHARS", "12000"))
# 单个技能最多注入的字符数，避免一个超大技能吃掉全部预算
SKILL_CONTENT_MAX_CHARS = int(os.environ.get("SKILL_CONTENT_MAX_CHARS", "3000"))
# 末尾"触发词索引"（可用技能清单）的长度上限，防止索引本身挤占正文预算
SKILL_INDEX_MAX_CHARS = int(os.environ.get("SKILL_INDEX_MAX_CHARS", "900"))
# 索引里每个技能说明截断到多少字符（只够判断"这个技能是干什么的"）
_INDEX_DESC_CHARS = 24
# 技能附属文件（`config.files`）的落盘位置：表是唯一真源，磁盘只是执行期投影，
# 因此这个目录是缓存而非数据源，删掉会在下次加载时按表重建。
SKILL_RUNTIME_DIR = Path(
    os.environ.get("SKILL_RUNTIME_DIR") or (Path(__file__).resolve().parents[2] / ".skill_runtime")
)


# 触发词语法：@技能名 / #技能名（兼容全角＠＃）。
# 前置断言排除邮箱：`user@example.com` 里 @ 前面是字母，不会被当成触发词。
TRIGGER_RE = re.compile(r"(?<![0-9A-Za-z_])[@＠＃#]([0-9A-Za-z_\-.:]+)")


# 技能 → 适用智能体的默认映射（可被数据库 config.agent_types 覆盖）
# 未出现在此表中的技能视为通用技能，注入所有智能体
DEFAULT_AGENT_TYPES: dict[str, list[str]] = {
    # 规划与协作
    # plan-writing = 中文"分阶段方案写作契约"（交付契约型技能，与一次性交付同向）
    "plan-writing": ["plan_agent"],
    # brainstorming / writing-plans 是交互式对话与代码级 TDD 计划技能，只对
    # code_agent 的探索型任务有意义；对 plan_agent 见 CONTRACT_CONFLICT_RULES
    "brainstorming": ["plan_agent", "code_agent"],
    "writing-plans": ["plan_agent"],
    "dispatching-parallel-agents": ["plan_agent"],
    "using-superpowers": ["plan_agent"],
    # 编码
    "executing-plans": ["code_agent"],
    "subagent-driven-development": ["code_agent"],
    "using-git-worktrees": ["code_agent"],
    "finishing-a-development-branch": ["code_agent", "review_agent"],
    "receiving-code-review": ["code_agent"],
    "requesting-code-review": ["code_agent", "review_agent"],
    "karpathy-guidelines": ["code_agent", "review_agent"],
    # 测试与质量
    "test-driven-development": ["code_agent", "test_agent"],
    "systematic-debugging": ["code_agent", "test_agent"],
    "verification-before-completion": ["test_agent", "review_agent"],
    # 设计与前端
    "ui-ux-pro-max": ["code_agent"],
    "ckm:design": ["code_agent"],
    "ckm:design-system": ["code_agent"],
    "ckm:ui-styling": ["code_agent"],
    "ckm:brand": ["code_agent"],
    "ckm:banner-design": ["code_agent"],
    # 文档与内容
    "ckm:slides": ["doc_agent"],
    "pptxgenjs": ["doc_agent"],
    "writing-skills": ["doc_agent"],
}


# 每个智能体的"核心技能"：不论需求里写没写触发词都注入（按此顺序），
# 因为它们是该角色的通用行为约束（如编码规范、测试先行）。
#
# 2026-12-15 修正：plan_agent 的核心技能原先写的是 brainstorming / writing-plans，
# 这两个是从 superpowers 导入的**交互式**技能——brainstorming 有 HARD-GATE"未获
# 用户批准前不得给出方案"，writing-plans 要求先声明"I'm using the writing-plans
# skill"、结尾反问"Which approach?"。它们与"一次性直接交付分阶段方案"的契约正相反，
# 实测（planning-v5-ladder-qwen）注入后规划通过率从 1.000 掉到 0.000。
# 核心技能必须与角色交付契约同向，故改为同向的 plan-writing（方案写作契约）；
# 交互式技能保留为"需 @显式触发"，见 build_skills_prompt 的冲突守卫。
CORE_SKILLS: dict[str, list[str]] = {
    "plan_agent": ["plan-writing"],
    "code_agent": ["karpathy-guidelines"],
    "test_agent": ["test-driven-development", "verification-before-completion"],
    "review_agent": ["requesting-code-review"],
}


# 交付契约冲突规则：命中这些模式的技能，在"一次性交付"场景里不能展开正文。
# 依据是实测归因——把交互式流程技能塞进单次调用，模型会真的去反问澄清、
# 声明技能名、把方案写成待办勾选清单，四维机制反而写不全（qwen 上 0/30）。
# 冲突不等于技能没价值，只表示"它需要的交互轮次在当前交付形态里不存在"，
# 因此做法是降级为索引（可被 @显式点名），而不是从技能库里删掉。
CONTRACT_CONFLICT_RULES: tuple[tuple[str, str], ...] = (
    (r"HARD-GATE|Do NOT [^\n]{0,60}until [^\n]{0,60}approved", "硬闸门：要求获批后才允许交付"),
    (r"one at a time|one question per message|一次(?:只)?问一个(?:问题)?", "交互式澄清：要求逐个反问"),
    (
        r"Wait for the user|ask the user to review|get user approval|等待用户(?:回复|确认)",
        "人工确认门：要求等待用户回话",
    ),
    (r"Announce at start|(?:必须|请)先声明[^\n]{0,20}将使用", "自我声明：要求先声明'我将使用某技能'"),
    (r"Which approach\?|offer execution choice", "交付后反问：把选择权交回用户"),
)


def skill_contract_conflicts(content: str) -> list[str]:
    """返回技能正文与"一次性交付契约"冲突的原因（空列表表示不冲突）。

    只做规则匹配，不调用模型：判定依据可审计，改动可追溯。
    """
    text = str(content or "")
    if not text:
        return []
    reasons: list[str] = []
    for pattern, label in CONTRACT_CONFLICT_RULES:
        if re.search(pattern, text, flags=re.IGNORECASE):
            reasons.append(label)
    return reasons


# ─── 触发词解析 ─────────────────────────────────────────────────────


def extract_trigger_tokens(text: str) -> list[str]:
    """提取文本里出现的 `@技能名` 触发词（按出现顺序去重，保留原写法）。

    只做语法提取，不校验技能是否存在——调用方（前端展示、日志）无需查库。
    """
    if not text:
        return []
    tokens: list[str] = []
    seen: set[str] = set()
    for match in TRIGGER_RE.finditer(text):
        token = match.group(1).strip(".:-_ ")
        if not token:
            continue
        key = token.lower()
        if key in seen:
            continue
        seen.add(key)
        tokens.append(token)
    return tokens


def strip_skill_triggers(text: str) -> str:
    """去掉触发词，得到"纯任务描述"。

    触发词是给调度层看的指令，不该污染送进 LLM 的需求文本——否则模型会把
    `@ui-ux-pro-max` 当成任务内容写进子任务描述里。
    """
    if not text:
        return ""
    cleaned = TRIGGER_RE.sub(" ", text)
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip() for line in cleaned.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _skill_aliases(skill: dict) -> set[str]:
    """技能可被触发的名字：技能名、展示名、config.triggers 里的别名。"""
    names = {str(skill.get("name") or "").strip().lower()}
    display = str(skill.get("display_name") or "").strip().lower()
    if display:
        names.add(display)
    for alias in skill.get("aliases") or []:
        alias = str(alias).strip().lower()
        if alias:
            names.add(alias)
    names.discard("")
    return names


def resolve_triggers(text: str, skills: list[dict]) -> tuple[list[str], list[str]]:
    """把需求里的触发词解析为技能名。

    返回 (命中技能名列表, 未识别的触发词)。别名冲突时按技能名排序先到先得。
    """
    tokens = extract_trigger_tokens(text)
    if not tokens:
        return [], []

    lookup: dict[str, str] = {}
    for skill in skills:
        for alias in _skill_aliases(skill):
            lookup.setdefault(alias, skill["name"])

    matched: list[str] = []
    unknown: list[str] = []
    for token in tokens:
        name = lookup.get(token.lower())
        if name is None:
            unknown.append(token)
            continue
        if name not in matched:
            matched.append(name)
    return matched, unknown


# ─── 加载与拼装 ─────────────────────────────────────────────────────


def _resolve_agent_types(skill: SkillConfig) -> list[str] | None:
    """返回技能适用的 agent_type 列表；None 表示通用技能。

    数据库 config.agent_types 优先于内置默认映射，便于运行时调整。
    """
    config = skill.config or {}
    if not isinstance(config, dict) or "agent_types" not in config:
        return DEFAULT_AGENT_TYPES.get(skill.name)
    configured = config.get("agent_types")
    # 容错：数据库里可能存成字符串（"code_agent"）而非列表。
    # 若不归一化，"agent" in "code_agent" 会变成子串匹配，导致技能误注入。
    if isinstance(configured, str):
        configured = [configured] if configured.strip() else None
    elif isinstance(configured, (list, tuple, set)):
        configured = list(configured)
    else:
        configured = None
    return configured if configured else None


def _resolve_core_roles(skill: SkillConfig) -> list[str] | None:
    """返回"该技能是哪些角色的核心技能"；None 表示表里没配（走内置常量）。

    核心技能原来是纯代码常量（CORE_SKILLS），意味着"哪个技能是某个角色的必需项"
    只能改代码发版。现在改成表字段 `config.core_for` 优先：前端技能管理页把角色
    勾上就等于改了这一行，和 agent_types 同一套语义（表配了就以表为准）。
    """
    config = skill.config or {}
    if not isinstance(config, dict) or "core_for" not in config:
        return None
    configured = config.get("core_for")
    if isinstance(configured, str):
        configured = [configured] if configured.strip() else []
    elif isinstance(configured, (list, tuple, set)):
        configured = list(configured)
    else:
        configured = []
    return [str(item).strip() for item in configured if str(item).strip()]


def _resolve_aliases(skill: SkillConfig) -> list[str]:
    """从 config.triggers / config.aliases 读取技能别名。"""
    config = skill.config or {}
    if not isinstance(config, dict):
        return []
    raw = config.get("triggers")
    if raw is None:
        raw = config.get("aliases")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _decode_file_value(value: object) -> bytes:
    """`config.files` 的值：`b64:` 前缀是二进制，其余按 UTF-8 文本处理。"""
    text = value if isinstance(value, str) else ""
    if text.startswith("b64:"):
        return base64.b64decode(text[4:])
    return text.encode("utf-8")


def materialize_skill_files(name: str, files: dict) -> Path:
    """把技能附属文件从表里还原到运行时目录，返回该技能的资源根。

    表是唯一真源，这里是"表的执行期投影"：内容没变就不重写（幂等），
    路径做了穿越防护，`..` / 绝对路径一律跳过。
    """
    root = (SKILL_RUNTIME_DIR / name).resolve()
    root.mkdir(parents=True, exist_ok=True)
    for rel, value in files.items():
        rel_path = str(rel).replace("\\", "/").lstrip("/")
        if not rel_path or ".." in rel_path.split("/"):
            continue
        target = (root / rel_path).resolve()
        if root not in target.parents and target != root:
            continue
        data = _decode_file_value(value)
        if target.is_file() and target.read_bytes() == data:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return root


async def load_enabled_skills(
    db: AsyncSession,
    agent_type: str | None = None,
    materialize: bool = False,
) -> list[dict]:
    """加载已启用技能，可按 agent_type 过滤。

    - agent_type=None：返回全部启用技能
    - 技能配置了 agent_types 且不含目标类型时跳过
    - 未配置 agent_types 的技能视为通用技能，始终返回
    - materialize=True：把 `config.files` 落盘到 `SKILL_RUNTIME_DIR`，并在返回项
      里给出 `root`，供拼提示词时声明"脚本与参考文件相对此目录"
    """
    result = await db.execute(select(SkillConfig).where(SkillConfig.enabled.is_(True)).order_by(SkillConfig.name))
    skills = result.scalars().all()

    selected: list[dict] = []
    for s in skills:
        if not s.content or not s.content.strip():
            continue
        if agent_type:
            allowed = _resolve_agent_types(s)
            if allowed and agent_type not in allowed:
                continue
        item = {
            "name": s.name,
            "content": s.content,
            "display_name": s.display_name or s.name,
            # 索引里要出现一句话说明：否则 20+ 个技能包只有名字，
            # 用户和模型都不知道该点哪个（默认只注入 CORE_SKILLS）
            "description": (getattr(s, "description", "") or "").strip(),
            "aliases": _resolve_aliases(s),
            # None 表示表里没配过 core_for，由 core_skill_names 回退到内置常量
            "core_for": _resolve_core_roles(s),
        }
        config = getattr(s, "config", None) or {}
        files = config.get("files") if isinstance(config, dict) else None
        if materialize and isinstance(files, dict) and files:
            item["root"] = str(materialize_skill_files(s.name, files))
        selected.append(item)
    return selected


def _truncate(content: str, limit: int) -> str:
    if limit <= 0 or len(content) <= limit:
        return content
    return content[:limit] + "\n……（技能内容超出单条上限，已截断）"


def _trigger_index(skills: list[dict]) -> str:
    """可用技能清单（`@名字` + 一句话说明），只占索引预算、不占正文预算。

    默认只注入 CORE_SKILLS，其余技能包必须靠用户写 `@技能名` 才会进来；
    如果索引只有名字，用户根本不知道 20+ 个包里哪个能解决眼前的问题。
    因此这里带上一句 description（截到 `_INDEX_DESC_CHARS`），
    并且按"整条丢弃"的方式裁剪，避免把一条技能说明切成半句。
    """
    head = "触发词索引（写 @名字 即可注入全文）："
    entries = []
    for s in skills:
        desc = re.sub(r"\s+", " ", str(s.get("description") or "")).strip()
        label = f"@{s['name']}"
        if desc:
            if len(desc) > _INDEX_DESC_CHARS:
                desc = desc[:_INDEX_DESC_CHARS] + "…"
            label = f"{label}（{desc}）"
        entries.append(label)

    text = head + "；".join(entries)
    if len(text) <= SKILL_INDEX_MAX_CHARS:
        return text

    # 超预算：保留表头，从尾部整条丢弃，最后补一个"其余 N 项"的提示
    kept: list[str] = []
    used = len(head)
    dropped = 0
    for entry in entries:
        if used + len(entry) + 1 > SKILL_INDEX_MAX_CHARS - 12:
            dropped += 1
            continue
        kept.append(entry)
        used += len(entry) + 1
    if not kept:
        # 连一条都放不下（索引预算被调得极小）：退回纯截断，至少给个开头
        return (head + "；".join(entries))[:SKILL_INDEX_MAX_CHARS] + "…"
    tail = f"；其余 {dropped} 项见技能库" if dropped else ""
    return head + "；".join(kept) + tail


def build_skills_prompt(
    skills: list[dict],
    query: str = "",
    max_chars: int | None = None,
    per_skill_max: int | None = None,
    priority: tuple[str, ...] | list[str] = (),
    enforce_contract: bool = True,
) -> str:
    """将技能列表拼装为 system prompt 前缀。

    注入内容 = 需求里 `@` 点名的技能 + priority（角色核心技能）。
    两者都为空时退回旧行为（按预算尽量全量注入），避免直接调用本函数时
    拿到一个只有标题的空 prompt。

    `enforce_contract=False` 可关闭交付契约守卫（消融实验需要"原样注入"时用）。
    """
    if not skills:
        return ""

    budget = SKILLS_PROMPT_MAX_CHARS if max_chars is None else max_chars
    per_skill = SKILL_CONTENT_MAX_CHARS if per_skill_max is None else per_skill_max

    # 单条上限始终生效：即使总量不设限，也不允许一个超大技能独占上下文
    capped = [
        {
            "name": s["name"],
            "content": _truncate(s.get("content", ""), per_skill),
            "display_name": s.get("display_name") or s["name"],
            "description": s.get("description") or "",
            "aliases": s.get("aliases") or [],
            "root": s.get("root") or "",
        }
        for s in skills
    ]
    by_name = {s["name"]: s for s in capped}

    triggered, unknown = resolve_triggers(query, capped)
    core = [name for name in priority if name in by_name]

    # 交付契约守卫：交互式技能（要求先获批、逐个反问、等待用户回话）在一次性
    # 交付里不展开正文，只留在触发词索引中；用户显式 @ 点名时尊重用户意图。
    # 这一步是归因修正：注入这类技能会让模型去反问而不是交付（实测 1.000→0.000）。
    conflicted: dict[str, list[str]] = {}
    injectable = dict(by_name)
    if enforce_contract:
        for name, skill in by_name.items():
            if name in triggered:
                continue
            reasons = skill_contract_conflicts(skill.get("content", ""))
            if reasons:
                conflicted[name] = reasons
                injectable.pop(name, None)
    # 核心技能里被守卫拦下的，不再声称"会被注入"，元信息与正文必须一致
    core = [name for name in core if name in injectable]

    ordered: list[str] = []
    for name in list(triggered) + core:
        if name in injectable and name not in ordered:
            ordered.append(name)

    def _block(skill: dict) -> str:
        """单个技能块；带附属文件时声明资源根，避免正文里的相对路径无处可寻。"""
        root = skill.get("root")
        head = f"### {skill['name']}\n"
        if root:
            head += (
                f"（本技能的脚本与参考资料在 {root}；正文里的 scripts/、references/、"
                f"templates/ 等相对路径都以该目录为根）\n"
            )
        return head + f"{skill.get('content', '')}\n"

    full = "\n".join(["## 可用技能 (Skills)\n"] + [_block(s) for s in capped if s["name"] in injectable])
    # 需求里写了触发词却一个都没命中时，同样按"显式调用"处理：不退回全量注入，
    # 否则用户拼错技能名会得到与预期完全相反的结果（整库全塞）。
    if not ordered and not unknown:
        # 既没显式触发词也没核心技能：保持旧行为，交给预算裁剪
        if budget <= 0 or len(full) <= budget:
            if injectable:
                return full
        ordered = [s["name"] for s in capped if s["name"] in injectable]

    header_lines = [
        "## 可用技能 (Skills)",
        f"（技能库共 {len(skills)} 项。需求中用 @技能名 显式指定的技能、以及本角色"
        f"的核心技能会被注入；其余技能未展开，需要时在需求里写 @技能名）",
    ]
    if triggered:
        header_lines.append("需求显式指定：" + "、".join(f"@{n}" for n in triggered))
    if core:
        header_lines.append("角色核心技能：" + "、".join(f"@{n}" for n in core))
    if conflicted:
        # 冲突不等于技能无效：它需要交互轮次才能生效，本形态下只能用索引暴露
        header_lines.append(
            "未展开（与一次性交付契约冲突，需交互轮次才能生效，可按需 @ 显式指定）："
            + "；".join(f"@{n}（{reasons[0]}）" for n, reasons in conflicted.items())
        )
    if unknown:
        header_lines.append(
            "未识别或当前角色不适用：" + "、".join(f"@{u}" for u in unknown) + "（请从下方触发词索引中选择）"
        )
    header = "\n".join(header_lines) + "\n"

    parts: list[str] = [header]
    used = len(header)
    omitted: list[str] = []

    # 先算索引并**预留它的预算**：索引是"其余技能怎么被发现"的唯一途径，
    # 若先让正文吃满预算再追加索引，预算一紧张索引就被挤掉，结果又回到
    # "只认识 CORE_SKILLS"的老问题（实测 12000 预算下正文常把索引挤走）。
    index = _trigger_index(capped)
    reserved = len(index) if budget > 0 else 0
    doc_budget = budget - reserved if budget > 0 else budget

    for name in ordered:
        skill = by_name[name]
        # 已按单条上限裁剪过，这里不能再截断（会把省略号又切一刀）
        block = _block(skill)
        # 至少要注入一个技能，否则 system prompt 里只剩标题
        if used + len(block) > doc_budget and len(parts) > 1:
            omitted.append(name)
            continue
        parts.append(block)
        used += len(block)

    if omitted:
        tail = "未展开（超出预算）：" + "、".join(f"@{n}" for n in omitted)
        if used + len(tail) <= doc_budget + 200:
            parts.append(tail)
            used += len(tail)

    # 索引放在最后：让模型知道还有哪些技能可以点名
    if index and used + len(index) <= budget + 200:
        parts.append(index)

    return "\n".join(parts)


def describe_skills(skills: list[dict]) -> list[dict]:
    """给前端用的触发词清单（技能名 + 别名），用于需求输入框的快捷插入。"""
    described: list[dict] = []
    for skill in skills:
        described.append(
            {
                "name": skill["name"],
                "trigger": f"@{skill['name']}",
                "display_name": skill.get("display_name") or skill["name"],
                "aliases": [f"@{a}" for a in skill.get("aliases") or []],
            }
        )
    return described


def core_skill_names(skills: list[dict], agent_type: str | None) -> list[str]:
    """该角色的核心技能名：表里配了 `config.core_for` 就以表为准，否则用内置常量。

    表优先是为了让"核心技能"变成可运营的数据而不是代码：前端把某技能勾成
    planner 的核心技能后立即生效；一格都没勾（表为空或没配 core_for）时才回退
    CORE_SKILLS，保证空库/离线场景（实验、CI）行为不变。
    """
    if not agent_type:
        return []
    configured = [s["name"] for s in skills if isinstance(s.get("core_for"), list) and agent_type in s["core_for"]]
    if configured:
        return configured
    return list(CORE_SKILLS.get(agent_type, ()))


async def get_skills_system_prompt(
    db: AsyncSession,
    agent_type: str | None = None,
    query: str = "",
) -> str:
    """便捷方法：加载已启用技能（可按 agent_type 过滤）并返回 system prompt 片段。

    query 通常是需求原文——里面的 `@技能名` 就是本次要显式调用的技能。
    该角色的核心技能（表里 `config.core_for` 优先，未配置时用 CORE_SKILLS）始终注入。
    """
    skills = await load_enabled_skills(db, agent_type=agent_type, materialize=True)
    return build_skills_prompt(skills, query=query, priority=core_skill_names(skills, agent_type))
