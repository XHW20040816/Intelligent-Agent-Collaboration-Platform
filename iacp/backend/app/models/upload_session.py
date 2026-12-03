from sqlalchemy import JSON, BigInteger, Column, Index, Integer, String

from app.models.base import Base, TimestampMixin


class UploadSession(Base, TimestampMixin):
    """大文件分片上传会话（断点续传）。

    客户端先 init 拿到 session_id，再按 index 逐片 PUT，中断后可通过
    GET /uploads/{id} 查询已收分片并从缺片处续传；complete 时服务端
    重新拼装并做总量/哈希/病毒三重校验。分片落在 uploads/chunks/{id}/。
    """
    __tablename__ = "upload_sessions"
    owner_id = Column(String, nullable=False, index=True)
    filename = Column(String(255), nullable=False)
    total_size = Column(BigInteger, nullable=False, default=0)
    total_chunks = Column(Integer, nullable=False, default=0)
    chunk_size = Column(BigInteger, nullable=False, default=0)
    # 客户端声明的整文件 sha256（可选；complete 时强校验）
    expected_sha256 = Column(String(64), nullable=False, default="")
    # 已成功落盘的分片索引列表，如 [0, 1, 3]
    received_chunks = Column(JSON, nullable=False, default=list)
    # uploading / completed / aborted
    status = Column(String(20), nullable=False, default="uploading", index=True)
    # complete 成功后关联创建的项目
    project_id = Column(String(64), nullable=False, default="")
    last_error = Column(String(500), nullable=False, default="")

    __table_args__ = (
        Index("ix_upload_sessions_owner_status", "owner_id", "status"),
    )
