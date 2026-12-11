"""知识污染检测与质量报告。

LLMWiki 整理层的知识条目来自 LLM 对历史执行产物的归纳，可能出现的"污染"
不是恶意攻击，而是工程质量问题：

- ``empty_content`` / ``too_short``：模型返回空壳条目，检索时只能命中标题，
  等于往知识库里掺噪声；
- ``duplicate``：同一份内容被多次整理（内容指纹完全相同），会造成检索结果
  重复占位。空内容不参与重复判定——它们是"空壳"，归 empty_content 一类，
  否则一份没写内容的条目会被同时计成"重复"，把报告数字整体虚高；
- ``suspicious_instruction``：整理结果里出现"忽略以上指令"这类提示词注入
  片段——知识条目会拼进后续任务的 system prompt，这类文本会被当成指令执行；
- ``possible_secret``：条目里出现疑似密钥（``sk-`` / ``AKIA`` / ``ghp_`` 等），
  入库前虽然对证据做过脱敏，但整理层是模型重写，不能假设它一定干净。

检测是只读的：报告只给出问题清单与统计，不自动删除用户数据。

性能口径：报告按创建时间倒序**只扫描上限内的条目**（默认 500，接口可调），
并且每条只检测一次（旧版一次性载入全表、又在统计时重算一遍，条目上万时
内存与 CPU 都随行数放大，而这个 GET 任何登录用户都能反复触发）。
响应里的 ``scanned`` / ``scan_limit`` / ``total`` 三个字段把"扫了多少、
表里共多少"说清楚，避免把窗口内的统计误读成全量结论。
"""
from __future__ import annotations

import hashlib
import re

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import iso_utc, utcnow
from app.models.knowledge import KnowledgeArticle

MIN_CONTENT_CHARS = 30
DEFAULT_SCAN_LIMIT = 500
MAX_SCAN_LIMIT = 5000
MAX_DUPLICATE_GROUPS = 20
MAX_SAMPLES = 20

ISSUE_TYPES = (
    "empty_content",
    "too_short",
    "duplicate",
    "suspicious_instruction",
    "possible_secret",
)

# 提示词注入的典型片段：知识条目会进 system prompt，这类文本必须被标出来
_SUSPICIOUS_PATTERNS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"ignore\s+(all\s+)?(the\s+)?(previous|above)\s+instructions",
        r"disregard\s+(all\s+)?(previous|above)",
        r"忽略(以上|之前|前面|上述)(的)?(所有)?(指令|提示|规则)",
        r"system\s*prompt",
        r"系统提示词",
        r"you\s+are\s+now\s+",
        r"你现在是",
        r"<\s*script",
        r"rm\s+-rf\s+/",
    )
)

# 疑似密钥：与 rag 脱敏规则同源的令牌前缀
_SECRET_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9\-]{10,}"
    r"|AKIA[0-9A-Z]{12,})"
)


def content_fingerprint(content: str | None) -> str:
    """内容指纹：空白折叠后的 sha256（与迁移里的 SQL 回填口径一致）。"""
    normalized = " ".join((content or "").split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def detect_issues(article) -> list[str]:
    """对单条知识条目做确定性检测，返回命中的问题类型列表。"""
    content = (getattr(article, "content", "") or "").strip()
    text = "\n".join(
        [
            (getattr(article, "title", "") or ""),
            (getattr(article, "summary", "") or ""),
            content,
        ]
    )
    issues: list[str] = []
    if not content:
        issues.append("empty_content")
    elif len(content) < MIN_CONTENT_CHARS:
        issues.append("too_short")
    if any(pattern.search(text) for pattern in _SUSPICIOUS_PATTERNS):
        issues.append("suspicious_instruction")
    if _SECRET_RE.search(text):
        issues.append("possible_secret")
    return issues


def _clamp_limit(limit: int | None) -> int:
    if not limit or limit <= 0:
        return DEFAULT_SCAN_LIMIT
    return min(int(limit), MAX_SCAN_LIMIT)


async def quality_report(
    db: AsyncSession, scope, limit: int | None = DEFAULT_SCAN_LIMIT
) -> dict:
    """统计当前可见范围内的知识条目质量问题。

    scope 为 :class:`app.core.knowledge_acl.KnowledgeScope`：管理员看全量，
    普通用户只看自己与被共享的条目，避免通过质量报告反查别人的知识。
    limit 为单次扫描上限（按创建时间倒序），防止一次请求把整张表读进内存。
    """
    scan_limit = _clamp_limit(limit)
    clause = scope.clause() if scope is not None else None

    # 总数只走聚合，不载入任何行
    total_stmt = select(func.count(KnowledgeArticle.id))
    if clause is not None:
        total_stmt = total_stmt.where(clause)
    total = int((await db.execute(total_stmt)).scalar() or 0)

    # 只取检测需要的 5 个标量列，且限制行数：ORM 实体与全表载入都不需要
    stmt = (
        select(
            KnowledgeArticle.id,
            KnowledgeArticle.title,
            KnowledgeArticle.summary,
            KnowledgeArticle.content,
            KnowledgeArticle.content_hash,
        )
        .order_by(KnowledgeArticle.created_at.desc())
        .limit(scan_limit)
    )
    if clause is not None:
        stmt = stmt.where(clause)
    rows = (await db.execute(stmt)).all()

    by_hash: dict[str, list[str]] = {}
    detected: list[dict] = []

    # 单次遍历：每条只跑一次 detect_issues，结果留着后面统一汇总
    for article_id, title, summary, content, content_hash in rows:
        issues = detect_issues(_Row(title=title, summary=summary, content=content))
        body = (content or "").strip()
        # 空内容不参与重复判定：它已经由 empty_content 计过一次
        digest = (content_hash or content_fingerprint(content)) if body else ""
        if digest:
            by_hash.setdefault(digest, []).append(article_id)
        detected.append({"id": article_id, "title": title, "issues": issues})

    duplicates = [
        {"content_hash": digest, "count": len(ids), "article_ids": ids}
        for digest, ids in by_hash.items()
        if len(ids) > 1
    ]
    duplicates.sort(key=lambda item: item["count"], reverse=True)
    duplicates = duplicates[:MAX_DUPLICATE_GROUPS]
    duplicate_ids = {aid for item in duplicates for aid in item["article_ids"]}

    issue_counts = {name: 0 for name in ISSUE_TYPES}
    samples: list[dict] = []
    flagged = 0
    for item in detected:
        issues = item["issues"]
        if item["id"] in duplicate_ids:
            issues.append("duplicate")
        if not issues:
            continue
        flagged += 1
        for name in issues:
            issue_counts[name] = issue_counts.get(name, 0) + 1
        if len(samples) < MAX_SAMPLES:
            samples.append({"id": item["id"], "title": item["title"], "issues": issues})

    return {
        "total": total,
        "scanned": len(rows),
        "scan_limit": scan_limit,
        "flagged": flagged,
        "issue_counts": issue_counts,
        "duplicates": duplicates,
        "samples": samples,
        "generated_at": iso_utc(utcnow()),
    }


class _Row:
    """把查询返回的列元组适配成 detect_issues 需要的对象形状。"""

    __slots__ = ("title", "summary", "content")

    def __init__(self, title="", summary="", content=""):
        self.title = title
        self.summary = summary
        self.content = content
