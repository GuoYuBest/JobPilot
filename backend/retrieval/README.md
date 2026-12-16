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

## 解析岗位分段入库

使用[招聘岗位解析](../job_parser/README.md)的结果，调用方为每份已授权快照分配稳定且唯一的点 ID。下面的示例需要已准备好的本机 BGE，使用独立内存集合。该集合在退出时释放。

```python
from contextlib import closing
from qdrant_client import QdrantClient

from backend.config import get_settings
from backend.database import QdrantStore
from backend.embedding import open_embeddings
from backend.job_parser import parse_jobs
from backend.logger import request_context
from backend.parser import parse_html
from backend.retrieval import JobRetriever

with (
    request_context(),
    closing(QdrantClient(":memory:")) as client,
    open_embeddings(get_settings()) as embeddings,
):
    page = parse_html(
        "<main><h1>交付工程师</h1><p>城市：深圳</p><h2>岗位职责</h2>"
        f"<p>{'部署业务系统。' * 120}组织现场验收。</p><h2>任职要求</h2><p>云架构经验</p></main>",
        source_url="https://example.org/jobs/42",
    )
    parsed = parse_jobs(page)
    store = QdrantStore(client, "parsed_jobs_demo", 512, is_multivector=True)
    jobs = JobRetriever(store, embeddings, model=embeddings.MODEL_NAME)
    count = jobs.add_parsed(parsed, snapshot_id=42)
    assert count >= 3
    (hit,) = jobs.search("现场验收", city="深圳")
    assert hit.id == 42 and "组织现场验收" in hit.description
```

- `add_parsed(parsed, *, snapshot_id, job_index=None)` 一次只处理选定的一岗。详情默认序号 0，列表必须显式给出从 0 起的 `job_index`。页面内的职位编号只作元数据。无岗位、序号或快照 ID 非法、标题缺失、职责和要求同时缺失、标题或索引章节有冲突时抛出 `ValueError`，不会调用推理或写库。整页正文、福利和其他岗位不自动用作补充。
- 每个章节按[当前 BGE 的分词预算](../embedding/README.md#文档切分)独立切分。`embedding.chunk_size` 和 `embedding.chunk_overlap` 默认分别为 384 和 48 个正文 token，章节之间不重叠。每段仅嵌入标题、章节名和正文。按序批量调用 LangChain `Embeddings.embed_documents`。用 `Document` 直接保存授权标题和各章节原文各一次。搜索仍返回 `JobDocument`，描述包含所有已索引章节，原始快照由调用方管理。
- `store.get(snapshot_id)` 的载荷中，`metadata` 保存来源链接、岗位序号、职位编号、公司、城市、薪资、学历、经验、冲突字段名及模型版本。发生冲突的结构化字段置空，城市冲突不命中精确城市筛选。`metadata.chunks` 按向量顺序记录字段名 `field`、证据路径 `source`、在该字段读取值中的字符区间 `[start, end)`。区间起点来自 `split_document_with_offsets`，相邻区间允许重叠。可用 `value[start:end]` 核对正文。修改切分配置后重启进程，对新入库的快照生效，已有快照不会自动重写。
- 使用[多向量集合](../database/README.md#多向量集合)将所有段作为同一点新增，回读核对成功后返回分段数。同一快照只占一个召回名额，按最相关片段的余弦相似度排序。重复 ID 抛出 `PointAlreadyExistsError`，超时或回读异常先按 ID 核实，禁止盲目重写。不同快照 ID 分开检索，不自动合并跨来源或不同版本的岗位。
- 持久化时配置 `qdrant.is_multivector=true` 和专用新集合名，通过 `open_store(settings)` 打开。默认单向量集合和原有 `add(job)` 的超长拒绝规则保持不变。分段入口只接受本机 BGE 和多向量集合。它复用解析阶段的字段证据，不重新加载 HTML 或调用生成模型。

## 接口与边界

- `JobDocument` 需要无符号 64 位整数或 UUID 形式的 `id`、非空 `title` 和 `description`。可选 `city` 为非空文本，`source_url` 为不含账号、密码、查询参数及片段的公开 HTTP(S) 链接。调用方只传已授权的岗位摘要和字段。
- `add(job)` 将标题、换行和描述合成 `page_content` 参与向量化。来源、城市、标题、记录类型、模型名称和本机模型修订放入 `metadata`，点 ID 用作快照引用。原生 `add_documents` 会覆盖同 ID 记录，因此复用 `QdrantStore.add_vectors` 条件新增并回读。成功返回 `None`。重复 ID 抛出 `PointAlreadyExistsError`。超时或回读不符须用 `store.get(job.id)` 核实，不自动重试。
- `search(query, *, city=None, limit=None, score_threshold=None)` 要求非空查询。通过 `QdrantStore.as_retriever` 将过滤和余弦阈值交给 Qdrant，先限定岗位类型、模型和可选的精确城市，再取最多 `limit` 条。`limit` 为严格正整数，使用 `open_store` 时省略取 `retrieval.top_k`，两者皆空报错。阈值范围为 [-1, 1]，默认不设阈值。返回 `list[JobDocument]`，无结果返回 `[]`。相似度排序不能证明岗位符合硬性条件。
- 检索时关闭远程追踪并复用 LangChain 生命周期监听器。字段、过滤条件和返回快照不一致时抛出 `ValueError`。模型或数据库失败向调用方抛出，不能当成无命中。

见[离线回归测试](../../tests/test_job_retrieval.py)和[固定样本检查方法](../../tests/README.md)。
