# 招聘岗位解析

[parse_jobs](job_parser.py) 接收[通用 HTML 解析器](../parser/README.md)返回的 `ParsedPage`，提取岗位字段、原文和来源。接口在内存中处理单页数据，不联网、不调用模型、不切分或写入数据库。调用方负责取得页面和判断页面是否加载完成。

## 本地示例

```python
from backend.job_parser import parse_jobs
from backend.parser import parse_html

page = parse_html(
    """
    <script type="application/ld+json">
      {"@type":"JobPosting","title":"实施工程师",
       "jobLocation":{"address":{"addressLocality":"深圳"}}}
    </script>
    <main><h1>实施工程师</h1><p>工作地点：上海</p><p>工作经验：5–10 年</p>
    <h2>岗位职责</h2><ul><li>部署系统</li><li>组织验收</li></ul>
    <h2>任职要求</h2><p>5 年云架构经验</p></main>
    """,
    source_url="https://example.org/jobs/42",
)
result = parse_jobs(page)
assert result.kind == "detail"
(job,) = result.jobs
assert job.experience.value == "5–10 年"
assert job.requirements.value == "5 年云架构经验"
assert job.city.value == "深圳" and job.conflicts == ("city",)
assert job.city.evidence[1].raw == "工作地点：上海"
assert job.salary.value is None and job.description.value == page.text
payload = result.model_dump(mode="json")
```

## 结果与边界

[ParsedJobs](parsed_jobs.py) 的 `source_url` 沿用传入页面的公开来源，页面中的链接不能覆盖它。`jobs` 保持文档顺序，不按职位编号合并。`kind` 区分三类结果。

| kind | 处理方式 |
| --- | --- |
| `detail` | 一个有可用信息的 JobPosting，或正文有相互印证的岗位标签和章节。返回一个候选岗位 |
| `list` | 多个 JobPosting、ItemList 内的 JobPosting，或正文有重复职位编号、名称等列表迹象。只输出可独立读取的结构化岗位，不借用公共正文或页面标题 |
| `unknown` | 空页面、普通文章或证据不足。返回空元组和 `unknown_page`，不能据此认定没有岗位或职位已关闭 |

每个 `ParsedJob` 包含下列 `JobField` 字段。每项的 `value` 取首个有效候选，`evidence` 依次给出来源路径 `source`、原文 `raw` 和读取值 `value`。路径指向输入的 JSON-LD 节点、起始内容块、页面标题或全文。对象和数组的原文按 JSON 重新序列化，章节原文取清洗后的行。缺失或未披露的值为 `None`，明确的「不限」「面议」照原文保留。

| 字段 | 读取规则 |
| --- | --- |
| `job_id`、`title`、`company` | identifier 或其 value、title、hiringOrganization.name，也支持页面的编号、名称和公司标签。缺少明确名称时可使用 h1 或页面标题 |
| `city`、`salary` | 读取 jobLocation 的 addressLocality、baseSalary 的数值或范围及已披露的币种和周期，也保留页面地点和薪资文字。多个结构化地点用顿号分隔，不推算年薪 |
| `experience`、`education` | 读取 experienceRequirements、educationRequirements 或相应标签。正文专项经验保留在要求中，不从总年限推导 |
| `responsibilities`、`requirements`、`benefits` | 读取 responsibilities、qualifications、jobBenefits 及相应章节。列表和段落按顺序换行 |
| `description` | 单岗详情优先保留清洗后的完整可见正文，结构化 description 另存为证据。列表项仅用自身 description |

先读取[标准字段](job_posting.py)，再读取结构化描述和[正文标签、章节](job_sections.py)。当同一字段的有效候选在折叠空白后仍不一致时，`conflicts` 列出待核对字段名。摘要与全文不参与比较。差异可能源于格式，不能据此自动决定哪个来源正确。

`warnings` 保留通用层的 `invalid_json_ld` 和 `no_content`。后者只说明通用层没有正文块，列表仍可能有岗位。`invalid_field` 提示结构化字段部分或全部无法读取，仍保留其他有效字段。`unresolved_list` 提示列表中有空对象或只靠正文无法可靠拆分。非法入参抛出 `ValueError`，解析异常向调用方传播。[统一日志](../logger/README.md)只记录计数、耗时和脱敏异常，请求入口使用 `request_context`。

## 复用与限制

锁定的 LangChain 1.7.0 和 langchain-core 1.9.5 未提供从 ParsedPage 提取招聘字段及核对证据的规则。[检索快照](../retrieval/README.md)要求有效点 ID、标题和摘要，无法表达缺失信息与多份证据。这里使用 Pydantic 校验独立结果，复用 [SourceUrl](../config/settings.py)、[JSON-LD 遍历和类型归一](../parser/json_ld.py)、[正文清洗](../parser/html_content.py)及已有 Beautiful Soup 和 lxml，仅用标准库补充标签匹配、数值检查和原文序列化。无新增依赖或共享页面状态。

首版依赖明确标注，可能漏掉无标签的卡片、自由文本中的地点冲突和站点自定义字段。不会加载动态内容、解析外部引用、判断真伪、审核资格或执行页面中的指令。原文可能含 HTML 或个人信息，展示前需转义，保存前需另行筛选授权字段。

[离线回归](../../tests/test_job_parser.py)只使用虚构页面。运行 `uv run --locked pytest tests/test_job_parser.py tests/test_html_parser.py tests/test_logger.py tests/test_settings.py tests/test_job_retrieval.py`。
