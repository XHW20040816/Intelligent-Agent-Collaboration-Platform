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
