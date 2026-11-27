"""共享的 sentence-transformers 模型单例。

RAG 与 Agent 语义发现共用同一份模型，避免内存占用翻倍、
也避免重复从镜像下载模型。
"""
from __future__ import annotations

import os
import threading

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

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
