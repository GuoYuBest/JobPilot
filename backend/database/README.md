# Qdrant 向量数据库

[QdrantStore](qdrant_store.py) 管理一个向量集合，支持按 ID 增删改查、按字段过滤、分页和余弦相似度检索。使用 [open_store](qdrant_connection.py) 自动管理连接，或自行传入并关闭 `QdrantClient`。导入模块不会连接数据库、创建集合或请求模型。

## 本地试用

在项目根目录执行 `uv sync --locked` 后，用 `uv run python` 运行以下示例。数据只存在于本次进程中。

```python
from contextlib import closing

from qdrant_client import QdrantClient

from backend.database import QdrantStore

with closing(QdrantClient(":memory:")) as client:
    jobs = QdrantStore(client, "jobpilot_demo", vector_size=3)
    jobs.add(1, [1.0, 0.0, 0.0], {"title": "FDE", "city": "深圳"})
    print(jobs.get(1))
    jobs.update(1, [0.8, 0.6, 0.0], {"title": "AI 交付工程师", "city": "深圳"})
    print(jobs.search([1.0, 0.0, 0.0], limit=5, score_threshold=0.7))
    print(jobs.scroll(limit=10))
    jobs.delete(1)
    assert jobs.get(1) is None
```

三维向量仅用于演示。实际维度由嵌入模型决定。同一集合必须使用同一模型及版本，切换模型时新建集合并重新生成向量。

## 按配置连接

先在 [settings.json](../config/settings.json) 中填写 `qdrant.collection`、`embedding.dimension`，再按部署方式填写 `qdrant.path` 或 `qdrant.url`。本地数据目录同一时间只打开一个客户端。多进程部署使用独立的 Qdrant 服务。下例从运行环境读取可选密钥。

```python
import os

from backend.config import get_settings
from backend.database import open_store

settings = get_settings()
with open_store(settings, api_key=os.getenv("QDRANT_API_KEY")) as jobs:
    print(jobs.scroll(limit=5))
```

应用通过 `open_store` 共享进程内唯一的活动连接。重叠使用相同配置和凭据时返回同一实例，最后一个使用者退出时关闭连接。使用期间切换连接、集合、维度、召回数量或服务凭据会被拒绝。Web 服务应在应用生命周期内持有外层连接。直接构造 `QdrantStore` 供使用隔离客户端的测试和独立示例使用。

通过 `open_store` 打开时，`search` 和 `as_retriever` 优先使用调用方指定的 `limit`，其次使用 `retrieval.top_k`。两者都为空时提示补充。直接构造 `QdrantStore` 保留原有默认值 10。分页大小由 `scroll` 单独控制。

服务端版本由 Qdrant SDK 的 `parse_version` 解析。项目依赖[条件写入模式](https://qdrant.tech/documentation/manage-data/points/#update-mode)，因此在创建集合前检查服务端版本是否达到 1.17。集合不存在时创建。已有集合必须使用相同维度的无名 float32 余弦向量，单向量或多向量模式也必须一致。配置冲突时抛出异常，保留原数据。

## 多向量集合

默认保持单向量模式。新建[解析岗位专用集合](../retrieval/README.md#解析岗位分段入库)时，在配置中指定新的集合名和 `qdrant.is_multivector=true`，直接构造时使用 `QdrantStore(client, "parsed_jobs", 512, is_multivector=True)`。模式参与活动连接的配置比对。两类集合不能互相覆盖或原地切换。

多向量模式使用 Qdrant 的 `MultiVectorComparator.MAX_SIM`。每次查询只传一行向量，点分数取其与各行向量的最高余弦相似度。过滤、阈值和数量都针对点。一次新增只写一个点，所有行共用该点的 ID 和载荷。写前逐行校验及归一化，条件写入后按顺序回读核对全部向量和载荷。`get` 读到的向量是二维列表。调用原有 `add` 或 `update` 时写入单行矩阵，更新仍会整体替换已有内容。

锁定的 langchain-qdrant 1.1.0 稠密检索发送一维向量，无法直接查询多向量集合。该模式下 `as_langchain` 拒绝调用，`as_retriever` 复用 LangChain `BaseRetriever`、`Embeddings.embed_query`、`with_listeners` 及 Qdrant 客户端的 `query_points`，补充单行查询矩阵。结果复用官方集成的 `QdrantVectorStore._document_from_point` 还原文档和点 ID，升级集成时需复核该内部接口。

## 接口约定

点 ID 使用无符号 64 位整数或 UUID 字符串。载荷使用 JSON 对象。向量必须维度匹配、数值有限且非全零，存储和检索前统一归一化。

| 方法 | 行为 |
| --- | --- |
| `add(id, vector, payload)` | 只新增，已存在时抛出 `PointAlreadyExistsError` |
| `add_vectors(id, vectors, payload)` | 一次严格新增一个点，至少一行，单向量集合只允许一行 |
| `get(id)` | 返回含向量和载荷的记录，未找到返回 `None` |
| `update(id, vector, payload)` | 整体替换向量和载荷，未传入的旧字段会移除。记录不存在时抛出 `KeyError` |
| `delete(id)` | 删除指定点，可重复执行 |
| `scroll(limit=20, offset=None, query_filter=None)` | 返回记录列表与下一页游标，游标为 `None` 表示结束 |
| `search(vector, limit=None, query_filter=None, score_threshold=None)` | 以相似度降序返回带分数的记录，支持 Qdrant 的 `models.Filter` |

新增与修改会回读核对。同一实例的新增操作在进程内串行执行，避免同时写入同 ID 同内容时都报告新增成功。超时或核对不一致时，先按 ID 查询再决定如何处理。回读只能确认读取时的状态，无法保证跨进程事务。同一记录的并发修改由业务层协调。投递防重及回执事务另行设计。

## LangChain 文档

业务文档检索优先使用 `store.as_retriever(embeddings).invoke(query)`。它复用 LangChain 原生检索器并绑定召回数量和[日志监听器](../logger/README.md)。可选参数 `query_filter`、`score_threshold`、`limit` 与 `search` 共用过滤、余弦阈值和数量语义。检索正文、向量、元数据和过滤条件不进入日志。按岗位类型和城市检索见[岗位检索器](../retrieval/README.md)。

单向量集合调用 `store.as_langchain(embeddings)` 获得原生 [QdrantVectorStore](https://docs.langchain.com/oss/python/integrations/vectorstores/qdrant)。由调用方提供已配置的 LangChain `Embeddings`。文档集合使用 `page_content` 和 `metadata` 字段，避免与任意格式的向量记录混存。

需要返回原始向量、完整载荷、分页游标和写入回执时，直接使用 Qdrant 客户端接口。文档接口的返回类型和覆盖行为无法满足这些约束。删除时将校验过的 ID 列表传给 `QdrantClient.delete`，由客户端构建选择器，项目检查完成状态。向量相似度计算和过滤均由数据库执行。

**原生 `add_documents` 会覆盖同 ID 的文档。** 需要严格区分新增和修改时，用 `embeddings.embed_documents([text])[0]` 生成向量，使用上述 `add` 或 `update` 写入对应的文档载荷，再通过 LangChain 的 `similarity_search` 或 `as_retriever` 检索。

仅写入经授权的必要文本及字段。测试示例见[自动化测试](../../tests/test_qdrant_store.py)。
