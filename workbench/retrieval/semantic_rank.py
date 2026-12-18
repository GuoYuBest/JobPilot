"""开发角色共用的离线 CPU 语义检索与精排。仅在借用期间缓存文段哈希及向量。"""

import math
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from threading import Lock
from time import perf_counter
from typing import override

from langchain_core.cross_encoders import BaseCrossEncoder

from backend.config.settings import EmbeddingSettings
from backend.embedding.bge_embeddings import (
    _DIMENSION,
    _MAX_TOKENS,
    _QUERY_PREFIX,
    BgeEmbeddings,
    _Encoder,
    _load_encoder,
)
from backend.vector_validation import measure_vector_norm
from workbench.logger import log_event

_CACHE_SIZE = 512
_RERANKER = "BAAI/bge-reranker-base"
_REVISION = "2cfc18c9415c912f9d8155881c133215df768a70"


class _LocalCrossEncoder(BaseCrossEncoder):
    def __init__(self) -> None:
        from huggingface_hub import snapshot_download
        from sentence_transformers import CrossEncoder

        snapshot = snapshot_download(
            repo_id=_RERANKER,
            revision=_REVISION,
            local_files_only=True,
            allow_patterns=["*.json", "model.safetensors", "sentencepiece.bpe.model"],
        )
        self._model = CrossEncoder(
            snapshot,
            device="cpu",
            local_files_only=True,
            trust_remote_code=False,
            model_kwargs={"use_safetensors": True},
            max_length=_MAX_TOKENS,
        )
        if self._model.device.type != "cpu":
            raise RuntimeError("精排模型未加载到 CPU")

    @override
    def score(self, text_pairs: list[tuple[str, str]]) -> list[float]:
        # 按实际模型的成对分词结果预检，避免 predict 静默截去尾部。
        tokens = self._model.tokenizer(text_pairs, truncation=False, padding=False, verbose=False)
        if any(len(ids) > _MAX_TOKENS for ids in tokens["input_ids"]):
            raise ValueError("精排输入超长")
        predictions: list[float] = self._model.predict(
            text_pairs, show_progress_bar=False, batch_size=8
        ).tolist()
        return predictions


def _validate_input(query: str, texts: list[str]) -> None:
    if not isinstance(texts, list) or (
        texts and any(not isinstance(text, str) or not text.strip() for text in (query, *texts))
    ):
        raise ValueError("查询及候选文段必须为非空文本")


def _normalize(vector: list[float]) -> tuple[float, ...]:
    norm = measure_vector_norm(vector, _DIMENSION)
    if not math.isclose(norm, 1.0, rel_tol=1e-5):
        raise ValueError("语义模型未返回单位向量")
    return tuple(x / norm for x in vector)


class SemanticRanker:
    """通过 open_ranker 借用。文段向量按内容复用，查询始终独立编码。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._closed = False
        self._encoder: _Encoder | None = None
        self._cross: BaseCrossEncoder | None = None
        self._vectors: OrderedDict[bytes, tuple[float, ...]] = OrderedDict()

    def _release(self) -> None:
        with self._lock:
            self._closed = True
            self._encoder = None
            self._cross = None
            self._vectors.clear()

    def _score_vectors(self, encoder: _Encoder, query: str, texts: list[str]) -> list[float]:
        keys = [sha256(text.encode()).digest() for text in texts]
        missing = {
            key: text for key, text in zip(keys, texts, strict=True) if key not in self._vectors
        }
        if encoder.count_tokens(_QUERY_PREFIX + query) > _MAX_TOKENS or any(
            encoder.count_tokens(text) > _MAX_TOKENS for text in missing.values()
        ):
            raise ValueError("语义输入超长")
        target = _normalize(encoder.model.embed_query(query))
        if missing:
            batch = encoder.model.embed_documents(list(missing.values()))
            added = {key: _normalize(v) for key, v in zip(missing, batch, strict=True)}
            self._vectors.update(added)
        scores = []
        for key in keys:
            self._vectors.move_to_end(key)
            scores.append(max(-1.0, min(1.0, math.sumprod(target, self._vectors[key]))))
        while len(self._vectors) > _CACHE_SIZE:
            self._vectors.popitem(last=False)
        return scores

    def scores(self, query: str, texts: list[str]) -> list[float]:
        """按原候选顺序返回 BGE 余弦相似度，不引入业务日志或远程追踪。"""
        _validate_input(query, texts)
        with self._lock:
            if self._closed:
                raise RuntimeError("模型已释放")
            if not texts:
                return []
            try:
                if self._encoder is None:
                    start = perf_counter()
                    self._encoder = _load_encoder(
                        EmbeddingSettings(
                            model=BgeEmbeddings.MODEL_NAME, dimension=_DIMENSION, device="cpu"
                        )
                    )
                    log_event(
                        "semantic.loaded",
                        "语义模型已加载",
                        elapsed_ms=(perf_counter() - start) * 1000,
                    )
                start = perf_counter()
                result = self._score_vectors(self._encoder, query, texts)
            except Exception:
                raise RuntimeError("本机语义检索失败") from None
            log_event("semantic.scored", "语义评分完成", elapsed_ms=(perf_counter() - start) * 1000)
            return result

    def rerank(self, query: str, texts: list[str]) -> list[float]:
        """按原候选顺序返回交叉编码器分数。"""
        _validate_input(query, texts)
        with self._lock:
            if self._closed:
                raise RuntimeError("模型已释放")
            if not texts:
                return []
            try:
                if self._cross is None:
                    start = perf_counter()
                    self._cross = _LocalCrossEncoder()
                    log_event(
                        "rerank.loaded",
                        "精排模型已加载",
                        elapsed_ms=(perf_counter() - start) * 1000,
                    )
                start = perf_counter()
                result = self._cross.score([(query, text) for text in texts])
                if len(result) != len(texts) or not all(
                    type(x) is float and math.isfinite(x) for x in result
                ):
                    raise ValueError("精排分数无效")
            except Exception:
                raise RuntimeError("本机精排失败") from None
            log_event("rerank.scored", "精排评分完成", elapsed_ms=(perf_counter() - start) * 1000)
            return result


_lock = Lock()
_active: SemanticRanker | None = None
_users = 0


@contextmanager
def open_ranker() -> Iterator[SemanticRanker]:
    """整个请求共享同一份本地模型，最后一位使用者退出时清空缓存并释放模型。"""
    global _active, _users
    with _lock:
        if _active is None:
            _active = SemanticRanker()
        shared = _active
        _users += 1
    try:
        yield shared
    finally:
        with _lock:
            _users -= 1
            if not _users:
                _active = None
                shared._release()
