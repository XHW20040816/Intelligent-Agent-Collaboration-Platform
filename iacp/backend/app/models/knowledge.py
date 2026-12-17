from sqlalchemy import JSON, Column, Integer, String, Text

from app.models.base import Base, TimestampMixin


class KnowledgeArticle(Base, TimestampMixin):
    """LLMWiki 整理后的结构化知识条目。"""
    __tablename__ = "knowledge_articles"

    title = Column(String, nullable=False)
    summary = Column(String, default="")
    content = Column(Text, default="")
    tags = Column(JSON, default=list)
    domain = Column(String, default="")
    evidence_ids = Column(JSON, default=list)   # 关联的 RAG 证据 doc id 列表
    concept_ids = Column(JSON, default=list)    # 对齐到的 Ontology 概念 id 列表
    source_count = Column(Integer, default=0)
    # 知识条目的归属用户：用于按用户隔离，避免 A 的整理结果被 B 读到。
    # NULL 表示全局条目（仅管理员整理/可见）。
    owner_id = Column(String, nullable=True, index=True)
    # ── 可见性 ACL（在归属隔离之上的共享维度）────────────────────────
    # private：仅 owner（与 NULL 归属的全局条目仅管理员）；project：项目成员；
    # team：所属团队成员；public：全部登录用户。默认私有，显式共享才放开。
    visibility = Column(
        String, nullable=False, default="private", server_default="private", index=True
    )
    # 归属项目：visibility=project 时按项目所有权 + project_acls 判定成员
    project_id = Column(String, nullable=True, index=True)
    # 归属团队：visibility=team 时按 users.team_id 判定成员。
    # 早期版本存的是"所有者角色名"，角色一改可见范围就漂移，已由迁移换成 team_id。
    team_id = Column(String, nullable=True, index=True)
    # 内容指纹（规范化内容的 sha256）：用于重复/污染检测，写入时计算
    content_hash = Column(String(64), nullable=True, index=True)
