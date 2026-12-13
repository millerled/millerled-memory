from __future__ import annotations
import math
from threading import Lock
from array import array
from typing import Callable, Sequence

EmbedFn = Callable[[list[str]], list[list[float]]]


def pack_vector(vec: Sequence[float]) -> bytes:
    """将 float 向量紧凑编码为 float32 BLOB 存入 SQLite。"""
    arr = array("f", (float(x) for x in vec))
    return arr.tobytes()


def unpack_vector(blob: bytes | None) -> list[float] | None:
    if not blob:
        return None
    arr = array("f")
    arr.frombytes(blob)
    return arr.tolist()


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class LocalEmbedder:
    """
    轻量级本地 CPU 文本嵌入封装（基于 fastembed / ONNX Runtime）。
    - 若未安装 fastembed 或未开启 vector_enabled，自动平滑降级为不可用状态（不报错）。
    - 支持通过 embed_fn 注入自定义或测试用编码器。
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        model_name: str = "BAAI/bge-small-zh-v1.5",
        query_prefix: str = "",
        embed_fn: EmbedFn | None = None,
    ):
        self.enabled = enabled
        self.model_name = model_name
        self.query_prefix = query_prefix
        self._embed_fn = embed_fn
        self._model = None
        self._init_failed = False
        self._model_lock = Lock()

    @property
    def available(self) -> bool:
        if not self.enabled:
            return False
        if self._embed_fn is not None:
            return True
        return self._ensure_model() is not None

    def _ensure_model(self):
        if self._model is not None or self._init_failed:
            return self._model
        with self._model_lock:
            return self._load_model()

    def _load_model(self):
        if self._model is not None or self._init_failed:
            return self._model
        try:
            from fastembed import TextEmbedding  # type: ignore
            self._model = TextEmbedding(model_name=self.model_name)
        except Exception:
            self._init_failed = True
            self._model = None
        return self._model

    def embed_texts(self, texts: list[str]) -> list[list[float]] | None:
        if not texts or not self.enabled:
            return None
        if self._embed_fn is not None:
            return self._embed_fn(texts)
        model = self._ensure_model()
        if model is None:
            return None
        return [vec.tolist() if hasattr(vec, "tolist") else list(vec) for vec in model.embed(texts)]

    def embed_one(self, text: str, *, is_query: bool = False) -> list[float] | None:
        inp = f"{self.query_prefix}{text}" if (is_query and self.query_prefix) else text
        vecs = self.embed_texts([inp])
        return vecs[0] if vecs else None
