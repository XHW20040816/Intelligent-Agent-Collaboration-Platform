"""
统一的智能体 HTTP 服务端。
- 接收编排器发送的 IoA 协议信封 (REQUEST)
- 调用 LLM 执行任务
- 返回 IoA 协议信封 (INFORM / REJECT)
"""
import json
import os
import secrets
import sys

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import uvicorn


# ─── 智能体 Prompt 库 ───────────────────────────────────────────────

AGENT_PROMPTS = {
    "code_agent": """你是一个专业全栈代码生成智能体。根据任务描述，生成一个完整的、结构化的工程项目。

语言/框架约束：{language_constraint}

要求：
- 生成完整的项目结构：如果项目需要多个文件，每段代码块前用注释标明文件路径
  格式：### file: path/to/filename.ext
- 每个文件独立成一个 ```{code_fence_tag} ... ``` 代码块
- 代码完整可用，包含必要的导入、依赖文件（如 package.json / go.mod / requirements.txt）
- 遵循该语言/框架的最佳实践和编码规范
- 添加适当的注释
- 只输出代码和文件标记，不要额外解释

任务描述：{description}
用户意图：{task_context}

示例输出格式（TypeScript 项目）：
### file: src/index.ts
```typescript
// ... 入口文件代码 ...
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

    "plan_agent": """你是一个任务规划智能体。负责将用户需求拆解为可执行的子任务并构建 DAG 依赖图。

可用智能体类型：
- code_agent: 代码生成
- test_agent: 测试生成
- review_agent: 代码审查
- doc_agent: 文档生成

要求：
- 将需求拆解为清晰、粒度适中的子任务
- 合理指定每个子任务的 agent_type
- 明确子任务之间的依赖关系（如测试依赖代码生成、审查依赖代码生成）
- 典型的执行流程: code_agent → test_agent + review_agent → doc_agent
- 以 JSON 格式输出，包含 subtasks 数组，每个 subtask 含 node_id、agent_type、description、dependencies

任务描述：{description}
用户意图上下文：{task_context}

请输出 JSON 格式的任务规划：""",
}


# ─── LLM 客户端 (智能体侧) — 支持多模型 ─────────────────────────────

# 支持的 API 格式
OPENAI_COMPATIBLE = "openai_chat"
ANTHROPIC_MESSAGES = "anthropic_messages"

_llm_client = None
_llm_config = None


_openai_client_cache: dict[tuple[str, str], "AsyncOpenAI"] = {}


def _get_or_create_openai_client(api_key: str, base_url: str) -> "AsyncOpenAI":
    """获取或创建 OpenAI 兼容客户端（按 base_url + key 指纹缓存，避免每次请求新建连接池）。"""
    from openai import AsyncOpenAI

    fingerprint = (base_url, f"{api_key[:8]}:{len(api_key)}")
    client = _openai_client_cache.get(fingerprint)
    if client is None:
        kwargs = {"api_key": api_key}
        if base_url:
            kwargs["base_url"] = base_url
        client = AsyncOpenAI(**kwargs)
        _openai_client_cache[fingerprint] = client
    return client


def _load_agent_model_config():
    """从环境变量加载当前 Agent 的模型配置。

    配置: LLM_PROVIDER 指定提供商 → 读取 {PROVIDER}_API_KEY / {PROVIDER}_MODEL

    Raises:
        RuntimeError: 未配置 LLM_PROVIDER 或缺少 API_KEY / MODEL
    """
    provider = os.environ.get("LLM_PROVIDER", "").strip().lower()

    if provider:
        prefix = provider.upper()
        api_key = os.environ.get(f"{prefix}_API_KEY", "")
        base_url = os.environ.get(f"{prefix}_BASE_URL", "")
        model = os.environ.get(f"{prefix}_MODEL", "")
        api_format = os.environ.get(f"{prefix}_API_FORMAT", OPENAI_COMPATIBLE)
        if api_key and model:
            return {
                "provider": provider,
                "api_key": api_key,
                "base_url": base_url,
                "model": model,
                "api_format": api_format,
            }
        raise RuntimeError(
            f"Agent 模型配置不完整: LLM_PROVIDER={provider}, "
            f"{prefix}_API_KEY={'已设置' if api_key else '未设置'}, "
            f"{prefix}_MODEL={'已设置' if model else '未设置'}"
        )

    raise RuntimeError(
        "LLM_PROVIDER 未设置。请在 Agent 本地 .env 中配置 LLM_PROVIDER、\n"
        "*_API_KEY 与 *_MODEL（后端不再向 Agent 下发模型密钥）。"
    )


def _get_llm_client():
    global _llm_client, _llm_config
    if _llm_client is None:
        _llm_config = _load_agent_model_config()

        if _llm_config["api_format"] == OPENAI_COMPATIBLE:
            from openai import AsyncOpenAI
            kwargs = {"api_key": _llm_config["api_key"]}
            if _llm_config.get("base_url"):
                kwargs["base_url"] = _llm_config["base_url"]
            _llm_client = AsyncOpenAI(**kwargs)
        else:
            # Anthropic 等非 OpenAI 格式不缓存 client
            _llm_client = None
    return _llm_client


async def _call_llm(messages: list[dict], temperature: float = 0.3, override_config: dict | None = None) -> str:
    """调用 LLM。

    override_config: 兼容旧版编排器传入的模型配置（当前版本不再下发）。
    正常情况下配置来自 Agent 本地 .env（LLM_PROVIDER / *_API_KEY / *_MODEL）。
    """
    if override_config and override_config.get("api_key") and override_config.get("model"):
        cfg = override_config
    else:
        global _llm_config
        if _llm_config is None:
            _llm_config = _load_agent_model_config()
        cfg = _llm_config

    if cfg["api_format"] == OPENAI_COMPATIBLE:
        return await _call_openai_compatible(cfg, messages, temperature)
    elif cfg["api_format"] == ANTHROPIC_MESSAGES:
        return await _call_anthropic(cfg, messages, temperature)
    else:
        raise ValueError(f"不支持的 API 格式: {cfg['api_format']}")


async def _call_openai_compatible(cfg: dict, messages: list[dict], temperature: float) -> str:
    client = _get_or_create_openai_client(cfg["api_key"], cfg["base_url"])
    response = await client.chat.completions.create(
        model=cfg["model"],
        messages=messages,
        temperature=temperature,
    )
    return response.choices[0].message.content


async def _call_anthropic(cfg: dict, messages: list[dict], temperature: float) -> str:
    """Anthropic Messages API 调用。"""
    import httpx

    base_url = (cfg.get("base_url") or "").strip()
    if not base_url:
        raise ValueError("Anthropic 格式需要配置 base_url（如 https://api.anthropic.com）")

    system_prompt = ""
    anthropic_messages: list[dict] = []

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system":
            system_prompt = content
        elif role in ("user", "assistant"):
            anthropic_messages.append({"role": role, "content": content})

    headers = {
        "x-api-key": cfg["api_key"],
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }

    body: dict = {
        "model": cfg["model"],
        "max_tokens": 64000,
        "temperature": temperature,
        "messages": anthropic_messages,
    }
    if system_prompt:
        body["system"] = system_prompt

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(
            f"{cfg['base_url'].rstrip('/')}/v1/messages",
            headers=headers,
            json=body,
        )
        resp.raise_for_status()
        data = resp.json()
        for block in data.get("content", []):
            if block.get("type") == "text":
                return block["text"]
        return ""


# ─── 输出解析 ──────────────────────────────────────────────────────

LANG_EXT = {
    "python": "py", "py": "py",
    "typescript": "ts", "ts": "ts", "tsx": "tsx",
    "javascript": "js", "js": "js", "jsx": "jsx",
    "go": "go", "golang": "go",
    "rust": "rs", "rs": "rs",
    "java": "java",
    "kotlin": "kt", "kt": "kt",
    "swift": "swift",
    "ruby": "rb", "rb": "rb",
    "php": "php",
    "c": "c", "cpp": "cpp", "c++": "cpp",
    "csharp": "cs", "cs": "cs", "c#": "cs",
    "sh": "sh", "bash": "sh",
    "yaml": "yaml", "yml": "yml",
    "json": "json",
    "sql": "sql",
    "html": "html", "css": "css",
    "dockerfile": "dockerfile",
    "markdown": "md", "md": "md",
}


def _parse_output(raw: str, agent_type: str, fallback_language: str = "python") -> dict:
    """解析 LLM 输出，支持多文件代码块和多语言。"""
    raw = raw.strip()

    # 规划产物是纯文本计划，不解析成代码文件
    if agent_type == "plan_agent":
        return {"plan": raw}

    # 尝试 JSON 格式
    if raw.startswith("{") and raw.endswith("}"):
        try:
            data = json.loads(raw)
            if "files" in data:
                return {"files": data["files"], "language": data.get("language", fallback_language)}
            if "code" in data:
                return {"code": data["code"], "language": data.get("language", fallback_language)}
        except (json.JSONDecodeError, TypeError):
            pass

    # 评审/文档类 Agent 不产出可写入文件系统的 files，避免被文档校验器拒绝
    if agent_type not in ("code_agent", "test_agent"):
        if agent_type == "review_agent":
            return {"review": raw}
        if agent_type == "doc_agent":
            return {"documentation": raw}

    # 解析多代码块
    if "```" in raw:
        blocks = raw.split("```")
        files_output: dict[str, str] = {}
        primary_code = ""
        detected_lang = fallback_language
        current_file = ""

        for i in range(1, len(blocks), 2):
            if i >= len(blocks):
                break
            header_line, *code_lines = blocks[i].split("\n", 1)
            header = header_line.strip().lower()
            code = code_lines[0] if code_lines else ""

            if header and header in LANG_EXT:
                detected_lang = header

            # 检测文件路径标记
            lines = code.split("\n")
            if lines:
                first_line = lines[0].strip()
                if any(first_line.startswith(p) for p in ("### file:", "// file:", "-- file:", "# file:")):
                    current_file = first_line.split("file:", 1)[1].strip()
                    code = "\n".join(lines[1:]).strip()

            code = code.strip()
            if code:
                if current_file:
                    files_output[current_file] = code
                    current_file = ""
                elif not primary_code:
                    primary_code = code
                else:
                    ext = LANG_EXT.get(detected_lang, "txt")
                    files_output[f"code_{len(files_output) + 1}.{ext}"] = code

        if files_output:
            files_output["_language"] = detected_lang
            if primary_code and not any(k.startswith("main.") for k in files_output):
                ext = LANG_EXT.get(detected_lang, "txt")
                files_output[f"main.{ext}"] = primary_code
            return {"files": files_output, "language": detected_lang}

        if agent_type == "code_agent":
            return {"code": primary_code or raw, "language": detected_lang}
        elif agent_type == "test_agent":
            return {"tests": primary_code or raw, "language": detected_lang}
        else:
            return {"code": primary_code or raw}

    if agent_type == "code_agent":
        return {"code": raw, "language": fallback_language}
    elif agent_type == "test_agent":
        return {"tests": raw, "language": fallback_language}
    elif agent_type == "review_agent":
        return {"review": raw}
    elif agent_type == "doc_agent":
        return {"documentation": raw}
    elif agent_type == "plan_agent":
        return {"plan": raw}
    return {"code": raw, "language": fallback_language}


# ─── IoA 信封处理 ──────────────────────────────────────────────────
# IoAEnvelope 定义与 backend/app/schemas/message.py:IoAEnvelope 完全一致。
# Agent 侧因独立部署无法直接 import backend 包，故此处保留本地副本。
# 修改时需同步更新 backend 侧对应 Schema。

class IoAEnvelope(BaseModel):
    msg_id: str
    session_id: str
    sender_id: str
    receiver_id: str
    performative: str
    content: dict
    in_reply_to: str | None = None
    timestamp: str


def _build_response_envelope(
    original: IoAEnvelope,
    performative: str,
    content: dict,
) -> dict:
    import uuid
    from datetime import datetime, timezone
    return {
        "msg_id": str(uuid.uuid4()),
        "session_id": original.session_id,
        "sender_id": original.receiver_id,
        "receiver_id": original.sender_id,
        "performative": performative,
        "content": content,
        "in_reply_to": original.msg_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ─── 平台注册/心跳鉴权 ────────────────────────────────────────────

# 后端在注册响应中下发的专属令牌；为空表示沿用共享 AGENT_TOKEN
_self_token = ""


def set_self_token(token: str) -> None:
    global _self_token
    _self_token = (token or "").strip()


def agent_auth_headers() -> dict:
    """Agent 访问平台注册/心跳接口时携带的令牌头。

    优先使用注册响应下发的专属令牌，其次 AGENT_TOKEN / AGENT_API_TOKEN。
    平台未配置 AGENT_TOKEN 时会拒绝匿名自注册，此时需使用管理员账号注册。
    """
    token = (
        _self_token
        or os.environ.get("AGENT_TOKEN")
        or os.environ.get("AGENT_API_TOKEN")
        or ""
    ).strip()
    return {"X-Agent-Token": token} if token else {}


# ─── FastAPI 应用工厂 ──────────────────────────────────────────────

def create_agent_app(agent_type: str, agent_name: str) -> FastAPI:
    app = FastAPI(title=f"IACP {agent_name}", version="1.0.0")

    cors_origins = [
        o.strip() for o in os.environ.get(
            "AGENT_CORS_ORIGINS",
            "http://localhost:5173,http://127.0.0.1:5173",
        ).split(",") if o.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    @app.post("/task")
    async def handle_task(
        envelope: IoAEnvelope,
        x_agent_token: str | None = Header(default=None, alias="X-Agent-Token"),
    ):
        """接收 IoA REQUEST 信封，执行任务，返回 INFORM 或 REJECT。"""
        accepted_tokens = [
            _self_token,
            (os.environ.get("AGENT_TASK_TOKEN") or "").strip(),
            (os.environ.get("AGENT_TOKEN") or "").strip(),
            (os.environ.get("AGENT_API_TOKEN") or "").strip(),
        ]
        accepted_tokens = [t for t in accepted_tokens if t]
        provided = (x_agent_token or "").strip()
        if accepted_tokens:
            if not provided or not any(secrets.compare_digest(provided, t) for t in accepted_tokens):
                raise HTTPException(status_code=401, detail="invalid agent token")
        else:
            # fail-closed：未配置令牌时只允许回环地址访问，避免对外暴露后
            # 任何人都能驱动 Agent 消耗 LLM 额度
            bind_host = (os.environ.get("AGENT_HOST", "127.0.0.1") or "127.0.0.1").strip()
            if bind_host not in ("127.0.0.1", "localhost", "::1"):
                raise HTTPException(
                    status_code=503,
                    detail="agent 未配置 AGENT_TASK_TOKEN，拒绝非回环地址的请求",
                )

        content = envelope.content or {}

        description = content.get("description", "")
        task_context = content.get("task_context", "")
        dependency_context = content.get("context", "")
        language = content.get("language", "python")
        framework = content.get("framework", "")
        lang_str = language
        if framework:
            lang_str = f"{language} + {framework}"
        code_fence_tag = LANG_EXT.get(language.lower(), "python")

        prompt_template = AGENT_PROMPTS.get(agent_type, AGENT_PROMPTS["code_agent"])
        prompt = prompt_template.format(
            description=description,
            task_context=task_context,
            context=dependency_context,
            language_constraint=lang_str,
            code_fence_tag=code_fence_tag,
        )

        # 编排器随信封下发的已启用技能，作为 system prompt 前缀注入
        skills_prompt = content.get("_skills", "")
        if skills_prompt:
            prompt = skills_prompt + "\n" + prompt

        messages = [
            {"role": "system", "content": prompt},
            {"role": "user", "content": f"请执行: {description}"},
        ]

        try:
            # 模型配置由 Agent 本地 .env 提供；编排器不再下发明文密钥
            raw = await _call_llm(messages)
            output = _parse_output(raw, agent_type, fallback_language=language)

            resp = _build_response_envelope(
                envelope,
                performative="INFORM",
                content={"result": output},
            )
            return resp

        except Exception as exc:
            resp = _build_response_envelope(
                envelope,
                performative="REJECT",
                content={"error": str(exc)},
            )
            return resp

    @app.get("/health")
    async def health():
        return {"status": "ok", "agent": agent_name, "type": agent_type}

    return app


def run_agent_server(agent_type: str, agent_name: str, port: int):
    """启动智能体 HTTP 服务端 (阻塞调用)。

    默认只监听回环地址；跨机部署时显式设置 AGENT_HOST=0.0.0.0。
    """
    app = create_agent_app(agent_type, agent_name)
    host = os.environ.get("AGENT_HOST", "127.0.0.1").strip() or "127.0.0.1"
    uvicorn.run(app, host=host, port=port, log_level="info")
