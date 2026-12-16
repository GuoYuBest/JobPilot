"""在进程内共享 Qdrant 连接，最后一个使用者退出时释放客户端。"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from threading import RLock

from qdrant_client import QdrantClient

from backend.config import Settings
from backend.config.settings import QdrantSettings
from backend.logger import get_logger, log_operation

from .qdrant_store import QdrantStore

_logger = get_logger("database")

type _Identity = tuple[QdrantSettings, int | None, int | None, bytes | None]


@dataclass(slots=True, repr=False)
class _SharedStore:
    identity: _Identity
    client: QdrantClient
    store: QdrantStore
    users: int = 0


_lock = RLock()
_active: _SharedStore | None = None


def _connect(identity: _Identity, api_key: str | None) -> _SharedStore:
    db, size, limit, _ = identity
    with log_operation(_logger, "Qdrant 客户端初始化", expected=(ValueError,)):
        if db.path is None and db.url is None:
            raise ValueError("请配置 qdrant.path 或 qdrant.url")
        if db.collection is None:
            raise ValueError("请配置 qdrant.collection")
        if size is None:
            raise ValueError("请配置 embedding.dimension")

        if db.path is not None:
            client = QdrantClient(path=str(db.path))
        else:
            client = QdrantClient(url=str(db.url), api_key=api_key)
    try:
        store = QdrantStore(
            client, db.collection, size, default_limit=limit, is_multivector=db.is_multivector
        )
    except BaseException:
        client.close()
        raise
    return _SharedStore(identity, client, store)


@contextmanager
def open_store(settings: Settings, *, api_key: str | None = None) -> Iterator[QdrantStore]:
    """共享相同配置的活动实例，拒绝在连接使用期间切换配置或凭据。"""
    global _active
    db = settings.qdrant
    # 本地模式不使用密钥。远程模式仅用摘要比较凭据，不额外保存密钥原文。
    digest = sha256(api_key.encode()).digest() if db.url and api_key is not None else None
    identity = (db, settings.embedding.dimension, settings.retrieval.top_k, digest)
    with _lock:
        if _active is None:
            _active = _connect(identity, api_key)
        elif _active.identity != identity:
            _logger.warning("Qdrant 配置或凭据冲突，拒绝复用活动连接")
            raise RuntimeError("Qdrant 配置或凭据与活动连接不同，请在所有使用者退出后切换")
        else:
            _logger.debug("复用 Qdrant 连接")
        shared = _active
        shared.users += 1

    try:
        yield shared.store
    finally:
        with _lock:
            shared.users -= 1
            if shared.users == 0:
                try:
                    with log_operation(_logger, "关闭 Qdrant 连接", level=logging.DEBUG):
                        shared.client.close()
                finally:
                    _active = None
