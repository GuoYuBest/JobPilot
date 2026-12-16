# 岗位管理

本模块按来源和官方身份导入单个岗位，保存历史证据、重复关系和核验记录，支持跨来源对比、误合并拆分和岗位状态判断。调用方负责授权、选择单个岗位并确认编号、链接和核验结论的含义。模块不采集页面、不调用模型、不写向量库。业务定义见[岗位收集](../../docs/01-job-collection.md)和[数据设计](../../docs/04-data-model.md)。

## 导入与历史对比

[import_job](job_import.py) 在单次事务中写入标准岗位、入口、快照和新增疑似关系，提交后返回 `JobImportResult(job, source, snapshot)`。以下示例假定已按下节打开 `store`。每次采集新建一个 `JobImport`，保存其 `snapshot_id` 以备回查。示例会写入两次虚构采集结果。

```python
from datetime import UTC, datetime

from backend.job_parser import parse_jobs
from backend.jobs import JobImport, compare_snapshots, import_job
from backend.parser import parse_html

ids = []
for day, salary in [(1, "20K"), (2, "25K")]:
    page = parse_html(
        f"<main><p>岗位名称：工程师</p><p>公司：示例公司</p><p>薪资：{salary}</p></main>",
        source_url="https://example.org/jobs/42",
    )
    (parsed,) = parse_jobs(page).jobs
    item = JobImport(
        kind="platform",
        platform="示例渠道",
        platform_job_id="P42",
        employer_job_id="E7",
        source_url=page.source_url,
        collected_at=datetime(2026, 12, day, tzinfo=UTC),
        raw_text=page.text,
        parsed=parsed,
    )
    ids.append(item.snapshot_id)
    result = import_job(store, item)

salary_change = compare_snapshots(store, ids[0], ids[1])["salary"]
assert (salary_change.before.value, salary_change.after.value) == ("20K", "25K")
```

- `parsed` 来自[岗位解析](../job_parser/README.md)，要求标题非空、招聘主体没有相互冲突的候选。列表页只传已选岗位的材料。`parsed.job_id` 仅作为原文证据保存，不自动充当平台或企业编号。
- 同一 `platform` 和非空 `platform_job_id` 优先复用原入口。缺少平台编号时单独保存入口。新入口只有在招聘主体和 `employer_job_id` 均相同，或已确认的 `official_url` 相同时才可关联同一标准岗位。文字去除首尾空白后精确比较。普通 `source_url` 不作身份依据。官方详情链接拒绝首页路径，调用方还须确认链接确实指向该岗位，导入时不联网核验。
- 入口类型、招聘主体、企业编号或官方链接互相矛盾，或指向多个已有岗位时抛出 `JobConflictError`，整次回滚，交由调用方核对。只有公司、标题、城市均非空且相同的其他岗位才会新增 `suspected` 关系。已有关系不重复写入，人工确认的 `distinct` 不被覆盖。
- 重新发布会追加快照，保留原入口和历史，不据此认定是新招聘需求或已重新开放。标题和已披露的城市按采集时间更新，同一时刻以后写入为准。迟到的快照可以补齐缺失的身份信息，不回退当前标题和城市。薪资等字段随快照读取，`tx.get_latest_snapshot(job_id)` 返回该岗位当前所有入口中最近的快照。
- [compare_snapshots](job_history.py) 按参数顺序比较同一岗位两个快照的解析字段，包括候选值的变化。返回按字段名索引的 `FieldChange`，其 `before` 和 `after` 均保留完整 `JobField` 证据。相同值的重复证据或来源位置改变不单独算差异。无差异返回空字典，快照缺失抛出 `LookupError`，不同岗位抛出 `JobConflictError`。链接和发布、更新时间可直接查询快照。导入和对比均自行开启事务，在外层事务之外调用。

## 拆分误合并岗位

用户核对后，调用方将当前岗位编号、版本、要拆出的入口编号和脱敏后的依据交给 [split_job](job_split.py)。在外层事务之外调用。下面假设 `job` 是核对时读取的标准岗位，`source` 是用户选定的一个入口，原岗位还有其他入口。

```python
from backend.jobs import JobSplit, split_job

request = JobSplit(
    job_id=job.job_id,
    revision=job.revision,
    source_ids=(source.source_id,),
    evidence="已确认同一编号下有两支团队分别招聘",
)
result = split_job(store, request)
with store.transaction() as tx:
    kept = tx.list_sources(result.original.job_id)
    moved = tx.list_sources(result.created.job_id)
    snapshots = tx.list_job_snapshots(result.created.job_id)
    moves = tx.list_source_moves(source.source_id)
    checks = tx.list_verifications(source.source_id)
```

- 一次拆出一个新岗位，可同时选择多个入口。入口编号须非空、不重复、均属原岗位，原岗位至少留下一个入口。两边各需有可用于生成岗位的快照。依据不能为空。原岗位版本过期、归属不符、目标编号已占用或任一侧缺少快照时抛出 `JobConflictError`，不保存部分结果。
- 两侧按采集时间和同一时刻的写入顺序分别重建标准字段。团队只记录在标准岗位上，保留给原岗位。新岗位的团队留空。原岗位版本递增，新岗位版本为 1。提交后返回 `JobSplitResult(original, created, relation)`，双方均可查到带依据的 `distinct` 关系。
- 原入口编号和链接、快照、解析字段证据及核验记录不变。通过 `list_source_moves` 按写入顺序查看入口每次变更的原岗位、目标岗位和时间。用 `list_relations` 对照同一对岗位和时间查询拆分依据。状态和快照对比按当前归属判断。
- 已有平台编号仍定位到自己的入口。若两侧快照仍有相同的官方身份，新入口仅凭这项身份无法唯一定位时会报冲突，须先核实。
- 写入前保留 `request.new_job_id`。遇到 `JobCommitUnknownError` 时重新打开岗位库，按该编号回查岗位、入口变更和关系，禁止直接重试。

## 连接与事务

[配置](../config/README.md)中的 `jobs.path` 指定本机专用 SQLite 文件。缺省或为 `null` 时使用 `~/.jobpilot/jobs.sqlite3`。相对路径以配置文件目录为基准。空库在一次事务内执行[基础建表](job-schema.sql)和[入口变更记录升级](source-moves.sql)。版本 1 首次打开时自动升级为版本 2，保留已有记录，无法补录升级前的入口归属变更。旧版程序不支持版本 2。拒绝未识别的非空库及不支持的版本。请勿与 Qdrant 共用文件，原文以明文保存在本机，仅传入已获授权且已剔除凭据的岗位材料。

服务在生命周期内通过 [open_job_store](job_store.py) 持有外层连接。相同路径共享一个实例，使用期间切换文件会报冲突，最后一次退出关闭连接。以下示例会写入配置指定的库，重复运行只复用已有的示例入口。

```python
from backend.config import get_settings
from backend.jobs import Job, JobSource, open_job_store
from backend.logger import request_context

with request_context(), open_job_store(get_settings()) as store:
    with store.transaction() as tx:
        source = tx.find_source("示例平台", "P42")
        if source is None:
            job = tx.save_job(Job(title="实施工程师", city="深圳"))
            source = JobSource(
                job_id=job.job_id, kind="platform", platform="示例平台", platform_job_id="P42"
            )
            tx.add_source(source)
    with store.transaction() as tx:
        assert tx.get_source(source.source_id) == source
```

事务使用 `BEGIN IMMEDIATE` 和进程内锁，读写串行，适合本机单用户。一次事务内可先查再写，不可嵌套、跨线程或在退出后使用事务对象。耗时的解析和外部操作留在事务外。同一线程内同步完成事务，不要跨越 `await`。仅在正常退出 `with store.transaction()` 后确认写入成功。在事务外捕获异常，避免截断回滚。

## 记录与接口

[数据模型](job_records.py)和[事务接口](job_transaction.py)均使用内部 UUID。标准岗位、入口、快照和核验记录各有独立编号，在写入前即可保留这些编号用于核对。时间需含时区，存储使用 UTC 和微秒精度。查询单条缺失返回 `None`，列表无结果返回 `[]`。历史按对应业务时间升序，同一时间按插入顺序排列。

| 记录 | 写入和读取 | 约束 |
| --- | --- | --- |
| `Job` | `save_job`、`get_job`、`list_jobs` | `revision=0` 表示新增。更新须保留读取时的版本号，保存返回递增后的版本。企业编号和官方详情链接由调用方确认，不从页面编号自动推断 |
| `JobSource` | `add_source`、`get_source`、`find_source`、`list_sources(job_id)`、`reassign_source` | 平台及非空平台职位编号联合唯一，平台名应标识具体编号空间。入口可为官网、平台或手工。修改归属须提供原岗位和目标岗位编号，快照与核验仍指向原入口 |
| `SourceMove` | `reassign_source` 自动追加、`list_source_moves(source_id)` | 保留原岗位、目标岗位和变更时间，按写入顺序返回 |
| `JobSnapshot` | `add_snapshot`、`get_snapshot`、`list_snapshots(source_id)`、`list_job_snapshots(job_id)` | 只追加。保存原文、当次链接、单岗解析结果、抓取时间及可选的发布和更新时间。薪资、经验、地点等字段保留所有原始证据 |
| `SourceVerification` | `add_verification`、`list_verifications(source_id)` | 只追加，保存核验时间、状态和非空证据。引用快照时必须属于该入口。登录过期、访问失败、解析失败、本轮未找到等可无新快照，分别记录，不能代替明确关闭证据 |
| `DuplicateRelation` | `add_relation`、`list_relations(job_id)` | 记录两个不同岗位之间的疑似重复或核实为不同岗位的历史。双方均可查，同一对岗位在同一时刻只允许一条记录 |

只有当前标准字段和入口归属可变。直接调用底层事务时，需自行保证字段变动和来源快照在同一事务保存。导入使用 `find_identity_match` 排查官方身份歧义，使用 `list_duplicate_candidates` 排除已有关系的双方。

## 来源核验与失效判断

沿用上方导入示例中的 `store` 和 `result`。可信调用方只有拿到明确开放或关闭证据时才能写入 `open` 或 `closed`。模块校验状态、非空证据、带时区的核验时间和快照归属，无法核实证据文字的真实性。证据须剔除凭据和个人信息。

```python
from backend.jobs import SourceVerification, get_job_availability

check = SourceVerification(
    source_id=result.source.source_id,
    checked_at=datetime(2026, 12, 3, tzinfo=UTC),
    status="login_expired",
    evidence="平台提示重新登录",
)
with store.transaction() as tx:
    tx.add_verification(check)
    history = tx.list_verifications(check.source_id)

availability = get_job_availability(store, result.job.job_id)
```

[get_job_availability](job_availability.py) 在外层事务之外调用，按当前归属读取所有入口。岗位不存在抛出 `LookupError`。已有岗位没有入口时，`sources` 为空元组，`status` 为 `unverified`。每个入口返回 `source`、最近一次核验 `latest` 和仍生效的关闭证据 `closed_by`。未核验时两条证据均为 `None`。按 `checked_at` 判断先后，同一时刻以后写入为准。

| 最近一次核验 | `result_count` 的含义 |
| --- | --- |
| `open`、`closed`、`stale` | 1，查到了这条记录。关闭或旧记录不能证明仍在招聘 |
| `not_found` | 0，本次明确未找到这条记录，不能推断关闭 |
| `login_expired`、`access_failed`、`parse_failed`、`unverified` 或未核验 | `None`，无法确认，不能按零条统计 |

该计数仅描述单个入口最近一次核验，不代表整个渠道的本轮搜索总数。各入口的核验时间可以不同。

- 同一入口的明确关闭仅由后续明确开放解除。失败、未找到、旧记录和待核实均不能解除关闭，也不沿用以前的开放结论。重新导入快照不会改变核验记录。
- 官网入口仍有明确关闭证据，或所有入口均已明确关闭时，岗位为 `closed`。前者优先于平台的开放记录。其余情况下，有入口最近一次明确开放才返回 `open`，否则返回 `unverified`。岗位状态不授予投递权限。

## 失败处理与复用选择

- 输入不合规抛出 `ValueError` 或其子类。重复编号、外键冲突、过期版本或入口归属不符抛出 `JobConflictError`。读写故障向外传播 `sqlite3.Error`，损坏的记录在回读校验时抛错。异常离开事务时回滚，不覆盖旧历史。
- 提交中断且不能确认回滚时抛出 `JobCommitUnknownError`。释放连接后按原编号、版本和来源历史核实，禁止盲目重试。使用[业务日志](../logger/README.md)的 `get_logger`、`log_operation` 记录连接和事务耗时、变更数与脱敏异常，沿用入口的 `request_context`。
- 标准库 `sqlite3` 支持本地持久化、唯一键、外键和跨表事务。锁定的 langchain-core 1.9.5 的 `BaseStore.mset`、`RecordManager.update` 只约定键值写入或索引跟踪。langchain-qdrant 1.1.0 的 `QdrantVectorStore.add_texts` 使用 upsert。[原始向量接口](../database/README.md)和[检索入口](../retrieval/README.md)也不提供上述跨表约束。此处不新增依赖、不改变检索语义。
- 直接复用 [ParsedJob](../job_parser/parsed_jobs.py) 和 Pydantic 的 `model_dump_json(round_trip=True)`、`model_validate_json` 保留字段证据，回读时重算派生值和冲突。公开链接沿用 [SourceUrl](../config/settings.py)。输入已是单岗解析结果，无需 LangChain 加载、转换、切分、检索、推理或运行监听。

- [岗位检索](../retrieval/job_retriever.py)的 `JobRetriever.search` 和 LangChain `BaseRetriever.invoke` 返回相关文档，不能证明是同一招聘需求。导入复用 `JobStore.transaction` 和 `JobTransaction.find_source`，只补充官方身份、疑似关系和最新快照的精确查询。历史对比直接读取 `ParsedJob.model_fields` 与 `JobField.evidence`，无需重复解析原文。

- 核验复用 `JobStore.transaction`、`JobTransaction.list_sources` 和 `list_verifications`，按核验时间读取结构化证据。LangChain 的 `BaseRetriever.invoke` 和 `QdrantVectorStore.similarity_search` 返回相关文档，无法保证完整的入口归属、核验顺序或官网优先规则。仅补充状态汇总，不重复保存派生状态。事务已有日志计时，无 LangChain 运行记录可绑定 `Runnable.with_listeners`。

- 拆分复用 `JobStore.transaction`、`save_job`、`reassign_source` 和 `add_relation`，与导入共用 [apply_snapshot](job_import.py) 的身份和字段规则。原入口仅保存当前归属，单入口历史不能判定不同入口同一时刻的写入顺序，因此补充归属变更表及按岗位合并的快照查询。上述 LangChain 存储和检索接口均无法在同一 SQLite 事务内校验版本、调整归属和记录依据。

运行 `uv run --locked pytest tests/test_job_split.py tests/test_job_availability.py tests/test_job_import.py tests/test_job_store.py` 验证[误合并拆分](../../tests/test_job_split.py)、[核验与失效判断](../../tests/test_job_availability.py)、[导入和对比](../../tests/test_job_import.py)与[事务存储](../../tests/test_job_store.py)。独立解释器回读使用本地真实 SQLite 文件，提交故障由测试模拟。
