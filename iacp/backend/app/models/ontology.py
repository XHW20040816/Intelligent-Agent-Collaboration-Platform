from sqlalchemy import JSON, Column, String

from app.models.base import Base, TimestampMixin


class OntologyConcept(Base, TimestampMixin):
    """业务本体概念（术语、定义、同义词与层级关系）。"""
    __tablename__ = "ontology_concepts"

    name = Column(String, unique=True, nullable=False, index=True)
    definition = Column(String, default="")
    synonyms = Column(JSON, default=list)
    domain = Column(String, default="")
    parent_id = Column(String, nullable=True)   # 层级关系
    relations = Column(JSON, default=dict)      # {"related_to": [...]}
