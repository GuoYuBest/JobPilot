# Python 共享模块

[开发工作台](../workbench/README.md)使用本目录中的配置、日志、嵌入和本机模型接口。Web API 在[监测台后端](../workbench/monitor/backend/README.md)。模块分工见[系统架构](../ARCHITECTURE.md)。

所有模块须遵守[强制复用规则](../AGENTS.md#强制复用规则)。先核对 LangChain 和官方集成，再检查 Python 标准库与现有依赖。各模块说明列出仍需由项目处理的约束。

## 已实现模块

- [config/](config/README.md) 通过 `get_settings()` 获取进程内共享的只读配置。统一填写 [settings.json](config/settings.json)。
- [logger/](logger/README.md) 管理日志等级、控制台及文件输出、请求追踪、脱敏和按天归档。通过 `get_logger` 复用模块日志器。
- [embedding/](embedding/README.md) 通过 `open_embeddings(settings)` 共享本机中文 BGE 模型，为文档和查询生成向量。
- [llm/](llm/README.md) 通过 `open_llm(settings)` 共享本机 Ollama 客户端，支持文本、流式和 Pydantic 结构化输出。
- [vector_validation.py](vector_validation.py) 统一校验向量维度、实数元素和有限正范数，供模型与代码检索复用。

## 开发环境

后端和测试共用项目根目录的 `.venv`。在根目录运行 `uv sync --locked`，然后运行 `uv run pytest`。依赖由根目录的 `pyproject.toml` 和 `uv.lock` 管理。
