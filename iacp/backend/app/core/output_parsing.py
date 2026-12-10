"""LLM 输出解析：把 Agent 返回的文本/JSON/多代码块解析成结构化产物。

从 execution_engine 抽出（原文件 2500+ 行），便于独立测试与复用。
"""
from __future__ import annotations

import json

from app.core.observability import log_swallowed


class MalformedAgentOutput(ValueError):
    """模型声称返回 JSON 契约，但内容无法解析。"""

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


FILE_MARKER_PREFIXES = ("### file:", "// file:", "-- file:", "# file:")


def _file_marker_from_text(text: str) -> str:
    """从紧邻代码块前的文本中提取 `### file: path` 标记。

    LLM 常按示例把标记写在围栏外（而不是代码块内首行），两种都要兼容。
    """
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if not line:  # pragma: no cover - strip 后不会出现内部空行
            continue
        for prefix in FILE_MARKER_PREFIXES:
            if line.lower().startswith(prefix):
                return line.split(":", 1)[1].strip()
        break  # 只看紧挨代码块的最后一个非空行
    return ""


def _split_by_file_marker(raw: str) -> dict[str, str]:
    """按 `### file: path` 标记把整段输出切成多文件（适用于没有代码围栏的情况）。

    模型经常不写 ``` 围栏，只用标记分段；不切分的话整段会被当成一个文件，
    项目里就会出现一个塞满 tests/ 全部内容的 `4.py`。
    """
    files: dict[str, str] = {}
    current = ""
    buf: list[str] = []

    def flush() -> None:
        nonlocal current, buf
        if current and buf:
            text = "\n".join(buf).strip()
            if text:
                files[current] = text
        current, buf = "", []

    for line in raw.splitlines():
        stripped = line.strip()
        marker_path = ""
        for prefix in FILE_MARKER_PREFIXES:
            if stripped.lower().startswith(prefix):
                marker_path = stripped.split(":", 1)[1].strip()
                break
        if marker_path:
            flush()
            current = marker_path
            continue
        if current:
            buf.append(line)
    flush()
    return files


def _json_output(raw: str) -> dict | None:
    """从 LLM 响应里提出 `{"files": ...}` / `{"code": ...}` 形式的 JSON 产物。

    只认「整段是 JSON」是不够的：模型经常把 JSON 包在 ```json 围栏里、前后再
    加一句"以下是代码"。原来的实现遇到这种情况会一路走到代码块解析，把整段
    JSON 当成代码，最后写成 `1.py` —— 项目里躺着一段 JSON。

    这里依次尝试：围栏内 json 块 → 原文整体 → 首尾花括号之间的片段。
    响应里出现 `### file:` 标记时直接放弃 JSON 解析，交给文件标记解析器
    （否则项目里的 package.json 代码块可能被误当成整个响应的信封）。
    """
    if "### file:" in raw:
        return None

    candidates: list[str] = []
    if "```" in raw:
        blocks = raw.split("```")
        for i in range(1, len(blocks), 2):
            header, sep, body = blocks[i].partition("\n")
            if not sep:
                continue
            if header.strip().lower() not in ("json", ""):
                continue
            candidates.append(body)
    candidates.append(raw.strip())
    if "{" in raw and "}" in raw:
        candidates.append(raw[raw.index("{"): raw.rindex("}") + 1])

    for candidate in candidates:
        candidate = candidate.strip()
        if not candidate.startswith("{"):
            continue
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(data, dict):  # pragma: no cover - JSON 数组/标量契约
            continue
        if isinstance(data.get("files"), dict) or isinstance(data.get("code"), str):
            return data
    return None


def _looks_like_json_contract(raw: str) -> bool:
    """是否明确声称自己是 files/code JSON 契约。

    只认强信号：```json 围栏，或未加围栏但以 {"files" / {"code" 开头。
    """
    stripped = raw.lstrip()
    if stripped.startswith("```"):
        header = stripped.split("\n", 1)[0].lower()
        if "json" not in header:
            return False
        body = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        stripped = body.lstrip()
    compact = stripped[:80].replace(" ", "").replace("\t", "")
    return compact.startswith('{"files"') or compact.startswith('{"code"')


def _parse_output(raw: str, agent_type: str, fallback_language: str = "python") -> dict:
    """解析 LLM 输出，支持多文件代码块。

    格式:
    1. LLM 在一个响应中使用多个 ``` 代码块，每个块开头可标注语言
    2. LLM 返回 JSON 格式的文件映射: {"files": {"path/to/file": "content", ...}, "language": "..."}
    3. LLM 在代码块前使用注释标注文件路径: // file: path/to/main.go

    Returns:
        - code_agent: {"files": {"main.py": "...", "utils.py": "..."}, "language": "python"}
        - 或兼容旧格式: {"code": "...", "language": "python"}
    """
    raw = raw.strip()

    # 评审/文档/规划类 Agent 只产出文本，不产出 files（否则校验器必然失败）
    if agent_type not in ("code_agent", "test_agent"):
        if agent_type == "review_agent":
            return {"review": raw}
        if agent_type == "doc_agent":
            return {"documentation": raw}
        if agent_type == "plan_agent":
            return {"plan": raw}

    # 尝试 JSON 格式（兼容 ```json 围栏与前后夹带解释文字）
    data = _json_output(raw)
    if data is not None:
        if isinstance(data.get("files"), dict):
            return {"files": data["files"], "language": data.get("language", fallback_language)}
        return {"code": data["code"], "language": data.get("language", fallback_language)}

    # 声称是 JSON 契约却解析失败：绝不能把半截 JSON 当代码写盘后判成功。
    # 这里只对"明确的契约信号"生效（```json 围栏 / 开头的 {"files" / {"code"），
    # 避免把合法代码中出现的花括号误判为畸形 JSON。
    if _looks_like_json_contract(raw):
        log_swallowed(
            __name__,
            "parse_agent_output",
            ValueError("malformed JSON contract"),
            level="warning",
        )
        raise MalformedAgentOutput(
            f"{agent_type} 输出疑似 JSON 契约但解析失败（长度 {len(raw)}）；"
            "已拒绝按代码写入，避免畸形产物被当作成功"
        )

    # 没有代码围栏、只用 `### file: path` 分段的输出：按标记切成多文件，
    # 否则整段会被当成单个文件写出（tests/ 的内容全塞进一个 4.py）
    if "```" not in raw:
        segments = _split_by_file_marker(raw)
        if segments:
            segments["_language"] = fallback_language
            return {"files": segments, "language": fallback_language}

    # 解析多代码块
    if "```" in raw:
        blocks = raw.split("```")
        files_output: dict[str, str] = {}
        primary_code = ""
        detected_lang = fallback_language
        current_file = ""

        for i in range(1, len(blocks), 2):
            if i >= len(blocks):  # pragma: no cover - range 步长保证不会越界
                break
            header_line, *code_lines = blocks[i].split("\n", 1)
            header = header_line.strip().lower()
            code = code_lines[0] if code_lines else ""

            # 检测语言
            if header and header in LANG_EXT:
                detected_lang = header

            # 优先取代码块外部的文件标记（如示例中的 `### file: path` 写在围栏前）
            if not current_file:
                current_file = _file_marker_from_text(blocks[i - 1])

            # 检测代码块内部的文件路径标记: ### file: path/to/x.py 或 // file: path/to/x.py
            lines = code.split("\n")
            if lines:
                first_line = lines[0].strip()
                if first_line.startswith("### file:") or first_line.startswith("// file:") or first_line.startswith("-- file:") or first_line.startswith("# file:"):
                    current_file = first_line.split("file:", 1)[1].strip()
                    code = "\n".join(lines[1:]).strip()
                elif first_line.startswith("// "):
                    parts = first_line[3:].strip()
                    if not parts.startswith("file:") and "/" in parts and "." in parts and len(parts) < 80:
                        current_file = parts
                        code = "\n".join(lines[1:]).strip()

            code = code.strip()
            if code:
                if current_file:
                    files_output[current_file] = code
                    current_file = ""
                elif not primary_code:
                    primary_code = code
                else:
                    # 没有文件标记的额外代码块 → 用序号命名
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

    # 无代码块
    if agent_type == "code_agent":
        return {"code": raw, "language": fallback_language}
    elif agent_type == "test_agent":
        return {"tests": raw, "language": fallback_language}
    # review/doc/plan 在函数入口已提前返回，以下分支仅为防御未来调用方
    elif agent_type == "review_agent":  # pragma: no cover
        return {"review": raw}
    elif agent_type == "doc_agent":  # pragma: no cover
        return {"documentation": raw}
    elif agent_type == "plan_agent":  # pragma: no cover
        return {"plan": raw}
    return {"code": raw, "language": fallback_language}
