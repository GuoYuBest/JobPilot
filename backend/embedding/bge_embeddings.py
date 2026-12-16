"""固定版本的本机中文 BGE，使用 LangChain 的 Hugging Face 集成执行推理。"""

import logging
import math
from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock
from typing import override

from langchain_core.embeddings import Embeddings
from langchain_text_splitters.base import Tokenizer as WindowTokenizer
from langchain_text_splitters.base import split_text_on_tokens
from tokenizers import Encoding, Tokenizer

from backend.config import Settings
from backend.config.settings import EmbeddingSettings
from backend.logger import get_logger, log_operation
from backend.vector_validation import measure_vector_norm

_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
_DIMENSION = 512
_MAX_TOKENS = 512
_logger = get_logger("embedding")


@dataclass(frozen=True, slots=True)
class _Encoder:
    model: Embeddings
    tokenizer: Tokenizer

    def count_tokens(self, text: str) -> int:
        # HuggingFaceEmbeddings 先将换行换成空格。分段和推理预检共用同一规则。
        return len(self.tokenizer.encode(text.replace("\n", " "), add_special_tokens=True))


def _split_body(text: str, encoded: Encoding, size: int, overlap: int) -> list[tuple[int, str]]:
    """用 token 位置代替词表 ID，让解码保留原文及准确的字符起点。"""
    ends = [0, *(end for _, end in encoded.offsets)]
    words = encoded.word_ids
    count = len(words)
    if not count:
        raise ValueError("正文缺少可嵌入的 token")
    ends[-1] = len(text)
    # 只有完整词的两侧可以切分，避免续词在新段开头重新分词。
    boundaries = [0, *(i for i in range(1, count) if words[i - 1] != words[i]), count]
    starts: list[int] = []
    covered = 0
    shift = 0

    def encode_positions(_: str) -> list[int]:
        return list(range(max(0, covered - overlap), count))

    def decode_window(positions: list[int]) -> str:
        nonlocal covered, shift
        if covered == count:
            return ""
        # 收窄重叠，确保本段至少容纳一个尚未覆盖的完整词。
        next_end = boundaries[bisect_right(boundaries, covered)]
        if next_end - covered > size:
            raise ValueError("正文 token 空间不足以容纳一个完整单词")
        left = max(positions[0] + shift, next_end - size)
        first = boundaries[bisect_left(boundaries, left)]
        right = min(first + size, count)
        last = boundaries[bisect_right(boundaries, right) - 1]
        if last < count:
            # 优先换行、句末，不能只切出上一段的重叠部分。
            lower = ends[max(covered, first + overlap)]
            upper = ends[last]
            boundary = text.rfind("\n", lower, upper)
            if boundary < 0:
                boundary = max(text.rfind(mark, lower, upper) for mark in "。！？；")
            if boundary >= 0 and text[lower : boundary + 1].strip():
                candidate = bisect_right(ends, boundary + 1) - 1
                if candidate > max(covered, first + overlap) and (
                    words[candidate - 1] != words[candidate]
                ):
                    last = candidate
        starts.append(ends[first])
        # 整词对齐后，同步平移后续窗口，避免漏词或多计重叠。
        covered = last
        shift = last - (positions[-1] + 1)
        return text[ends[first] : ends[last]]

    chunks: list[str] = []
    tokenizer = WindowTokenizer(
        tokens_per_chunk=size,
        chunk_overlap=overlap,
        encode=encode_positions,
        decode=decode_window,
    )
    # 整词收边可能使最后一个窗口提前结束，仅对未覆盖的尾部继续切分。
    while covered < count:
        shift = 0
        chunks.extend(split_text_on_tokens(text=text, tokenizer=tokenizer))
    return list(zip(starts, chunks, strict=True))


def _require_cuda() -> None:
    try:
        from torch import cuda

        has_cuda = cuda.is_available()
    except Exception as exc:
        raise RuntimeError("无法检测 CUDA，请检查 PyTorch 安装和显卡驱动") from exc
    if not has_cuda:
        raise RuntimeError(
            "CUDA 不可用，请检查显卡驱动和 CUDA 版 PyTorch，或显式设置 embedding.device=cpu"
        )


def _load_encoder(settings: EmbeddingSettings) -> _Encoder:
    if settings.model != BgeEmbeddings.MODEL_NAME or settings.dimension != _DIMENSION:
        raise ValueError(
            f"请配置 embedding.model={BgeEmbeddings.MODEL_NAME} 和 embedding.dimension={_DIMENSION}"
        )
    if settings.base_url is not None:
        raise ValueError("离线嵌入不支持 embedding.base_url")
    if settings.device == "cuda":
        _require_cuda()
    try:
        from huggingface_hub import snapshot_download
        from langchain_huggingface import HuggingFaceEmbeddings

        snapshot = snapshot_download(
            repo_id=BgeEmbeddings.MODEL_NAME,
            revision=BgeEmbeddings.REVISION,
            cache_dir=settings.path,
            local_files_only=True,
            allow_patterns=["*.json", "model.safetensors", "vocab.txt"],
        )
        model = HuggingFaceEmbeddings(
            model_name=snapshot,
            model_kwargs={
                "device": settings.device,
                "local_files_only": True,
                "trust_remote_code": False,
                "model_kwargs": {"use_safetensors": True},
            },
            encode_kwargs={"normalize_embeddings": True},
            query_encode_kwargs={"normalize_embeddings": True, "prompt": _QUERY_PREFIX},
        )
        # 官方集成只通过 _client 暴露模型实际使用的设备和分词器。
        client = model._client
        device_type = client.device.type
        if client.get_embedding_dimension() != _DIMENSION or client.max_seq_length != _MAX_TOKENS:
            raise RuntimeError("本机模型与预期维度或序列上限不符")
        # 保留加载后的大小写规则，独立关闭截断和填充，避免预检改变模型本身。
        tokenizer = Tokenizer.from_str(client.tokenizer.backend_tokenizer.to_str())
        tokenizer.no_truncation()
        tokenizer.no_padding()
    except Exception as exc:
        raise RuntimeError(
            f"无法加载本机 BGE，请检查 {settings.device} 设备、离线缓存、固定版本和依赖"
        ) from exc
    if device_type != settings.device:
        raise RuntimeError(f"本机 BGE 未加载到指定的 {settings.device} 设备，已停止推理")
    return _Encoder(model, tokenizer)


class BgeEmbeddings(Embeddings):
    """通过 open_embeddings 借用。只保存加载后的模型，不缓存输入或向量。"""

    MODEL_NAME = "BAAI/bge-small-zh-v1.5"
    REVISION = "7999e1d3359715c523056ef9478215996d62a620"

    def __init__(self, settings: EmbeddingSettings) -> None:
        self._settings = settings
        self._lock = Lock()
        self._encoder: _Encoder | None = _load_encoder(settings)

    def _release(self) -> None:
        with self._lock:
            # 单进程模式没有 close 接口，清空引用使持有旧句柄的调用方也释放模型。
            self._encoder = None

    def split_document(self, text: str, *, prefix: str) -> list[str]:
        """返回不含前缀的正文片段，相邻片段可重叠。"""
        return [part for _, part in self.split_document_with_offsets(text, prefix=prefix)]

    def split_document_with_offsets(self, text: str, *, prefix: str) -> list[tuple[int, str]]:
        """返回各段在原始正文中的字符起点和原文，偏移按章节独立计算。"""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("待切分正文不能为空")
        if not isinstance(prefix, str) or not prefix.strip() or not prefix.endswith("\n"):
            raise ValueError("文档前缀须以换行分隔正文")
        with self._lock:
            encoder = self._encoder
            if encoder is None:
                raise RuntimeError("嵌入模型已释放，请重新打开")
            budget = min(self._settings.chunk_size, _MAX_TOKENS - encoder.count_tokens(prefix))
            if budget <= 0:
                raise ValueError("文档前缀未给正文留出 token 空间")
            # 直接按原文偏移切片，避免 decode 将大小写、空白和未知词改写。
            encoded = encoder.tokenizer.encode(text.replace("\n", " "), add_special_tokens=False)
            return _split_body(text, encoded, budget, min(self._settings.chunk_overlap, budget - 1))

    @override
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._encode(texts, is_query=False)

    @override
    def embed_query(self, text: str) -> list[float]:
        return self._encode([text], is_query=True)[0]

    def _encode(self, texts: list[str], *, is_query: bool) -> list[list[float]]:
        action = "查询嵌入" if is_query else "文档嵌入"
        with self._lock, log_operation(_logger, action, expected=(ValueError,)) as stats:
            encoder = self._encoder
            if encoder is None:
                raise RuntimeError("嵌入模型已释放，请重新打开")
            if not isinstance(texts, list):
                raise ValueError("文档批次必须是列表")
            stats["文本数"] = len(texts)
            if not texts:
                return []
            prefix = _QUERY_PREFIX if is_query else ""
            for text in texts:
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("嵌入文本必须是非空字符串")
                if encoder.count_tokens(prefix + text) > _MAX_TOKENS:
                    raise ValueError("文本含查询指令和特殊符号后不能超过 512 个 token")
            try:
                if is_query:
                    vectors = [encoder.model.embed_query(texts[0])]
                else:
                    vectors = encoder.model.embed_documents(texts)
                if len(vectors) != len(texts):
                    raise ValueError("向量条数与输入不符")
                for vector in vectors:
                    norm = measure_vector_norm(vector, _DIMENSION)
                    if not math.isclose(norm, 1.0, rel_tol=1e-5):
                        raise ValueError("模型未返回单位向量")
                return vectors
            except Exception as exc:
                raise RuntimeError("本机嵌入推理失败或输出无效") from exc


_lock = Lock()
_active: BgeEmbeddings | None = None
_users = 0


@contextmanager
def open_embeddings(settings: Settings) -> Iterator[BgeEmbeddings]:
    """相同嵌入配置共享一份模型，最后一个使用者退出时释放。"""
    global _active, _users
    with _lock:
        if _active is None:
            with log_operation(_logger, "嵌入模型加载", expected=(ValueError,)) as stats:
                _active = BgeEmbeddings(settings.embedding)
                stats["CUDA"] = settings.embedding.device == "cuda"
        elif _active._settings != settings.embedding:
            _logger.warning("嵌入配置冲突，拒绝复用活动模型")
            raise RuntimeError("嵌入配置与活动模型不同，请在所有使用者退出后切换")
        else:
            _logger.debug("复用嵌入模型")
        shared = _active
        _users += 1
    try:
        yield shared
    finally:
        with _lock:
            _users -= 1
            if _users == 0:
                with log_operation(_logger, "释放嵌入模型", level=logging.DEBUG):
                    shared._release()
                    _active = None
