# 通用开发模块

本目录存放可跨项目复用的开发工具和角色定义。各模块的调用关系和权限边界见[工作台架构](ARCHITECTURE.md)。

- [intent/](intent/README.md) 通过 `get_router(model).route(text)` 识别意图，按注册表校验角色与能力，直接调用匹配的角色。没有合适角色时明确告知用户。
- [roles/](roles/README.md) 提供五个独立的 LangChain Agent 和统一角色注册表。[角色提示词](roles/prompts/README.md)分别维护公共行为、工程要求和专属职责，项目规则和相关说明按当前请求读取。
- [development/](development/README.md) 接收本项目 Codex 对话中的开发需求和必要上文，也支持直接命令行和 Python 调用。通过独立的开发配置调用本机 Codex CLI，识别意图、回答问题，在明确授权时请求执行工作区任务。
- [logger/](logger/README.md) 独立记录开发 LLM 的意图分派、角色创建与复用、模型耗时、工具调用和执行结果。
- [file_snapshot.py](file_snapshot.py) 供题库、评测报告和静态定位复用，核对只读文件身份与大小。
- [monitor/](monitor/README.md) 在本机按请求展示开发日志，提供实时流程图、时间线和节点排查入口。只读事件流与[原任务决策接口](monitor/backend/README.md#原任务人工决策)分开，人工操作由开发入口核验。

从项目根目录运行 `uv sync --locked` 安装依赖。导入模块时不会加载模型、启动后端应用日志或连接数据库。JobPilot 的项目约定统一维护在 [AGENTS.md](../AGENTS.md)，修改后下一次调用生效。
