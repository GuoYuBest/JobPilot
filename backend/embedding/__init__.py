"""供后端复用的离线嵌入模型。"""

from .bge_embeddings import BgeEmbeddings, open_embeddings

__all__ = ["BgeEmbeddings", "open_embeddings"]
