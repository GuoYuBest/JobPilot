# Python 后端

本目录存放 Python 后端代码，为 [Web 前端](../frontend/README.md)提供 API，负责输入校验、授权、业务处理、存储和外部服务接入。

AI 功能基于 LangChain 开发。模型只能生成建议或草稿，投递和发送问候须经用户确认。模块分工见[系统架构](../ARCHITECTURE.md)。

所有模块须遵守[强制复用规则](../AGENTS.md#强制复用规则)。先核对 LangChain 和官方集成，再检查 Python 标准库与现有依赖。各模块说明列出仍需由项目处理的约束。

## 已实现模块

- [config/](config/README.md) 通过 `get_settings()` 获取进程内共享的只读配置。统一填写 [settings.json](config/settings.json)。
- [logger/](logger/README.md) 管理日志等级、控制台及文件输出、请求追踪、脱敏和按天归档。通过 `get_logger` 复用模块日志器。
- [parser/](parser/README.md) 通过 `parse_html` 将已取得的 HTML 转为纯文本、Markdown、内容块和 JSON-LD 证据，不访问来源或写入数据库。
- [job_parser/](job_parser/README.md) 通过 `parse_jobs` 从 `ParsedPage` 提取岗位字段、原文和来源，区分详情页、列表页与无法识别的页面。
- [jobs/](jobs/README.md) 通过 `open_job_store(settings)` 共享本地 SQLite 连接。使用 `import_job` 关联岗位、保留来源快照并标记疑似重复，使用 `compare_snapshots` 对比历史字段。`split_job` 按选定入口拆分误合并岗位并保留归属变更。事务接口保存各来源核验记录，`get_job_availability` 根据明确证据判断岗位状态。
- [database/](database/README.md) 提供 Qdrant 向量数据读写、过滤分页、相似度检索和 LangChain 文档接口，可通过 `open_store(settings)` 打开。
- [embedding/](embedding/README.md) 通过 `open_embeddings(settings)` 共享本机中文 BGE 模型，为文档和查询生成向量。
- [llm/](llm/README.md) 通过 `open_llm(settings)` 共享本机 Ollama 客户端，支持文本、流式和 Pydantic 结构化输出。
- [retrieval/](retrieval/README.md) 提供 `JobDocument` 和 `JobRetriever`，支持短岗位入库、解析岗位按章节分段入库、城市过滤和按快照检索。
- [vector_validation.py](vector_validation.py) 统一校验向量维度、实数元素和有限正范数，供模型与数据库复用。

## 开发环境

后端和测试共用项目根目录的 `.venv`。在根目录运行 `uv sync --locked`，然后运行 `uv run pytest`。依赖由根目录的 `pyproject.toml` 和 `uv.lock` 管理。
