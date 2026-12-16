# 通用 HTML 解析

[parse_html](html_parser.py) 接收一份已解码的 HTML 字符串，在内存中提取正文和来源证据。只使用确定性规则。模块不访问链接、不执行脚本、不加载模型、不切分或写入数据库。调用方负责取得和解码页面，判断登录、权限、页面是否加载完成及岗位状态。

## Python 示例

在项目根目录执行 `uv sync --locked` 后，用 `uv run --locked python` 运行以下示例。

```python
from backend.parser import parse_html

page = parse_html(
    """
    <script type="application/ld+json">
      {"@type":"JobPosting","title":"部署工程师","description":"简版"}
    </script>
    <main><h2>职责</h2><ul><li>部署服务</li><li>编写文档</li></ul></main>
    """,
    source_url="https://example.org/jobs/42",
)
assert page.page_type == "job_posting" and page.method == "main"
assert page.text == "职责\n部署服务\n编写文档"
assert page.markdown == "## 职责\n\n- 部署服务\n- 编写文档"
assert page.json_ld[0]["description"] == "简版"
payload = page.model_dump(mode="json")
```

## 输出与异常

[ParsedPage 与 ContentBlock](parsed_page.py) 用 Pydantic 校验。可选来源 `source_url` 由调用方传入，与[岗位快照](../retrieval/README.md)共用 [SourceUrl](../config/settings.py) 的 HTTP(S) 校验。禁止账号、密码、查询参数和片段。页面内的链接不会改写来源。

| 字段 | 含义 |
| --- | --- |
| `page_type` | 根据 JSON-LD 和语义标签标记 `job_posting`、`job_list`、`article`、`generic` 或 `unknown`。不根据招聘关键词猜测 |
| `title` | 优先采用唯一主对象的 title、headline 或 name，再取正文 h1、页面其他 h1 或文档 title。未找到时为 null |
| `method` | 正文来源依次尝试 `main`（含 role=main）、`article`、`body`。没有正文或仅有标题时可用 `json_ld` 补充，仍无内容为 `empty` |
| `blocks` | 按原顺序保存 heading、paragraph、list_item 和 code。level 表示标题级别或列表深度，number 表示有序列表编号。相同段落可重复出现 |
| `text`、`markdown` | 从相同内容块生成。保留显式换行和预格式化代码，表格按行提取文字，链接只取可见文本 |
| `json_ld` | 按脚本顺序保留 JSON 对象，顶层数组逐项保存。读取 `@graph` 和 `mainEntity` 中的 JobPosting、文章及 WebPage，不解引用远程上下文。多个岗位分开保留，不合并标题或描述 |
| `warnings` | `invalid_json_ld` 表示脚本或对象无法解析，其他有效证据保留。`no_content` 表示无正文，不能据此判断零岗位或岗位已关闭 |

空白或非字符串 HTML、非法来源链接及无法处理的过深列表会抛出 `ValueError`。底层异常向调用方传播。解析耗时、计数及异常通过[统一日志](../logger/README.md)记录，不记录页面、来源、结构化数据和原始错误。调用方在请求入口使用 `request_context`。

## 复用与局限

锁定的 LangChain 1.7.0 与 langchain-core 1.9.5 提供文档和模型接口，未提供这一页内正文筛选及 JSON-LD 证据提取接口。标准库 HTMLParser 提供事件，无法直接选择、移除子树或修复常见漏闭合标签。这里复用 Beautiful Soup 的 DOM 和选择器、lxml 的 HTML 容错解析以及标准库 json，只补[正文规则](html_content.py)、[结构化证据选择](json_ld.py)和输出格式。页面树和结果均为单次调用的局部数据。

清洗依据标签、常见导航和广告标记、hidden、aria-hidden 及行内隐藏样式。外部样式表、动态渲染和无语义标记的广告可能影响提取结果。JSON-LD 保留原始字段，可能含 HTML 或敏感信息。所有页面内容均为不可信输入，显示时需按输出环境转义，持久化前需另行筛选授权字段。此阶段不推断薪资、城市等业务信息。

需要读取岗位字段时，将 `ParsedPage` 传入[招聘岗位解析器](../job_parser/README.md)。两层共用 `iter_schema_nodes` 遍历结构化对象，只有岗位层启用 ItemList 条目遍历，列表项不会覆盖页面主标题或正文。

[离线测试](../../tests/test_html_parser.py)使用虚构页面。运行 `uv run --locked pytest tests/test_html_parser.py tests/test_job_retrieval.py tests/test_settings.py tests/test_logger.py`。
