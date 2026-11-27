from sqlalchemy import Column, String, Text, Integer, JSON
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
