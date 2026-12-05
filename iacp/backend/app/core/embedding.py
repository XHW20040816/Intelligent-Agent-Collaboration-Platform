"""共享的 sentence-transformers 模型单例。

RAG 与 Agent 语义发现共用同一份模型，避免内存占用翻倍、
也避免重复从镜像下载模型。
"""
from __future__ import annotations

import os
import threading

# 官方端点：hf-mirror.com 在当前锁定的 huggingface_hub 版本下会因元数据校验
# （FileMetadataError）拒绝下载，导致 RAG 首次加载 embedding 模型失败。
# 若部署网络到 huggingface.co 不通，可在部署环境显式设置 HF_ENDPOINT 覆盖
# （setdefault 不会覆盖已有值），或预先离线放置模型缓存。
os.environ.setdefault("HF_ENDPOINT", "https://huggingface.co")

MODEL_NAME = "paraphrase-multilingual-MiniLM-L12-v2"

_model = None
_lock = threading.Lock()


def get_embedding_model():
    global _model
    if _model is None:
        with _lock:
            if _model is None:
                from sentence_transformers import SentenceTransformer
                _model = SentenceTransformer(MODEL_NAME)
    return _model
