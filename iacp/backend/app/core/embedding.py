"""共享的 sentence-transformers 模型单例。

RAG 与 Agent 语义发现共用同一份模型，避免内存占用翻倍、
也避免重复从镜像下载模型。

加载策略（单飞 + 有界等待）：模型加载要向 HuggingFace 拉几百 MB 权重，
网络受限时可能挂到分钟级甚至永不返回。因此加载只在一条守护线程里做，
所有调用方等同一个就绪信号，最多等 ``timeout`` 秒后抛 ``TimeoutError``。
这样"下载卡住"最多占住一个线程，不会每次调用都新开线程把默认线程池
（RAG 索引、文件 IO 都在用）耗尽。
"""
from __future__ import annotations

import threading

from loguru import logger

# HF_ENDPOINT / HF_HOME 统一由 app.config 设定（单一来源，避免与 rag.py 的
# setdefault 因导入顺序互相覆盖）。这里若需要单独覆盖，请在部署环境设置
# 环境变量，而不是在本模块里再写一份 setdefault。

MODEL_NAME = "paraphrase-multilingual-MiniLM-L12-v2"

# 默认等待上限：超出即视为"增强项不可用"，由调用方降级。
DEFAULT_LOAD_TIMEOUT = 20.0

_model = None
_error: BaseException | None = None
_ready = threading.Event()
_start_lock = threading.Lock()
_started = False


def _load() -> None:
    global _model, _error
    try:
        from sentence_transformers import SentenceTransformer

        _model = SentenceTransformer(MODEL_NAME)
    except BaseException as exc:  # noqa: BLE001 - 交给调用方统一抛出
        _error = exc
    finally:
        _ready.set()


def get_embedding_model(timeout: float | None = DEFAULT_LOAD_TIMEOUT):
    """返回共享模型；未就绪时最多等 ``timeout`` 秒（None = 无限等）。

    加载失败抛原始异常，加载超时抛 ``TimeoutError``。失败不重试：后续
    调用直接拿到同一个异常，避免网络受限环境下无限重试。
    """
    global _started
    if _model is not None:
        return _model

    with _start_lock:
        if not _started:
            _started = True
            threading.Thread(target=_load, name="embedding-loader", daemon=True).start()

    if timeout is None:
        _ready.wait()
    elif not _ready.wait(timeout):
        raise TimeoutError(
            f"嵌入模型 {MODEL_NAME} 在 {timeout}s 内未就绪（缓存缺失且下载受限）"
        )

    if _model is None:
        logger.warning(f"[Embedding] 模型加载失败: {_error}")
        raise _error if _error is not None else RuntimeError("嵌入模型不可用")
    return _model
