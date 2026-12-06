"""共享的 sentence-transformers 模型单例。

RAG 与 Agent 语义发现共用同一份模型，避免内存占用翻倍、
也避免重复从镜像下载模型。
"""
from __future__ import annotations

import threading

# HF_ENDPOINT / HF_HOME 统一由 app.config 设定（单一来源，避免与 rag.py 的
# setdefault 因导入顺序互相覆盖）。这里若需要单独覆盖，请在部署环境设置
# 环境变量，而不是在本模块里再写一份 setdefault。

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
