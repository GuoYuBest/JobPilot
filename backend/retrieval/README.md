# 岗位语义检索

[JobRetriever](job_retriever.py) 负责将岗位快照存为 LangChain 文档，按模型版本和可选城市过滤，返回按余弦相似度降序排列的岗位。它不访问来源链接，不采集、投递或发送消息。当前只做稠密向量检索，未实现混合检索、重排或查询改写。

## 本地示例

准备好[离线模型](../embedding/README.md)后，在仓库根目录用 `uv run --locked python` 运行。示例只使用内存集合，每次运行后丢弃数据。

```python
from contextlib import closing
from qdrant_client import QdrantClient

from backend.config import get_settings
from backend.database import QdrantStore
from backend.embedding import open_embeddings
from backend.logger import request_context
from backend.retrieval import JobDocument, JobRetriever

settings = get_settings()
with (
    request_context(),
    closing(QdrantClient(":memory:")) as client,
    open_embeddings(settings) as embeddings,
):
    store = QdrantStore(client, "jobs_demo", 512, default_limit=settings.retrieval.top_k)
    jobs = JobRetriever(store, embeddings, model=embeddings.MODEL_NAME)
    jobs.add(
        JobDocument(
            id=1,
            title="前沿部署工程师",
            city="深圳",
            description="对接客户现场的生产系统，部署智能助手并协助验收。",
        )
    )
    hits = jobs.search("负责企业 AI 项目落地", city="深圳", limit=3)
    assert [job.id for job in hits] == [1]
```

需要持久化时，先配置本机 `qdrant.path` 和专用 `qdrant.collection`，使用 [open_store(settings)](../database/README.md) 替换内存客户端及手动建库。宿主持有模型和连接的上下文，复用同一检索器。查询条件、结果与岗位正文不保存在检索器中。变更模型或修订时请新建集合并重新嵌入。旧记录缺少版本标识时不会命中当前本机模型。

## 接口与边界

- `JobDocument` 需要无符号 64 位整数或 UUID 形式的 `id`、非空 `title` 和 `description`。可选 `city` 为非空文本，`source_url` 为不含账号、密码、查询参数及片段的公开 HTTP(S) 链接。调用方只传已授权的岗位摘要和字段。
- `add(job)` 将标题、换行和描述合成 `page_content` 参与向量化。来源、城市、标题、记录类型、模型名称和本机模型修订放入 `metadata`，点 ID 用作快照引用。原生 `add_documents` 会覆盖同 ID 记录，因此复用 `QdrantStore.add` 条件新增并回读。成功返回 `None`。重复 ID 抛出 `PointAlreadyExistsError`。超时或回读不符须用 `store.get(job.id)` 核实，不自动重试。
- `search(query, *, city=None, limit=None, score_threshold=None)` 要求非空查询。通过 `QdrantStore.as_retriever` 将过滤和余弦阈值交给 Qdrant，先限定岗位类型、模型和可选的精确城市，再取最多 `limit` 条。`limit` 为严格正整数，使用 `open_store` 时省略取 `retrieval.top_k`，两者皆空报错。阈值范围为 [-1, 1]，默认不设阈值。返回 `list[JobDocument]`，无结果返回 `[]`。相似度排序不能证明岗位符合硬性条件。
- 检索时关闭远程追踪并复用 LangChain 生命周期监听器。字段、过滤条件和返回快照不一致时抛出 `ValueError`。模型或数据库失败向调用方抛出，不能当成无命中。

见[离线回归测试](../../tests/test_job_retrieval.py)和[固定样本检查方法](../../tests/README.md)。
