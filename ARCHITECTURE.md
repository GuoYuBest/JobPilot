# JobPilot 共享模块架构

[项目首页](README.md) · [工作台架构](workbench/ARCHITECTURE.md) · [验收清单](tests/acceptance.md)

## 模块职责

桌面浏览器使用[监测台前端](workbench/monitor/frontend/README.md)，通过同源 API 访问 [Python 服务](workbench/monitor/backend/README.md)。服务端负责校验、授权和持久化。工作台运行流程、角色隔离、任务恢复和监测约束详见[工作台架构](workbench/ARCHITECTURE.md)。

- [配置](backend/config/README.md)提供按用途隔离的只读快照。工作台通过 `get_development_settings()` 读取开发参数，辅助任务通过 `get_assist_llm()` 选择本机模型。
- [文本嵌入](backend/embedding/README.md)使用本机 BGE 缓存，保留设备、输入长度和向量校验。工作台的[知识检索](workbench/knowledge/README.md)独立管理 Qdrant 集合。
- [本机模型](backend/llm/README.md)通过 LangChain 和 Ollama 提供文本、流式及结构化输出。客户端仅连接受信任的本机服务，调用方校验输出。模型不能改变权限或代替用户确认。
- [后端日志](backend/logger/README.md)负责共享模块的脱敏日志。开发角色、模型及工具事件只经[工作台日志](workbench/logger/README.md)记录，禁止共享处理器、请求上下文和文件。

## 运行与隔离

按进程复用配置、日志器和活动模型。并发初始化受锁保护，最后一个使用者退出时释放资源。请求数据、用户资料和外部内容不得写入共享状态。缺少证据、服务不可用或输出不合规时明确报错。不得记录个人资料、提示词、模型输入输出、工具参数或凭据。

JobHarbor 独立维护求职业务。工作台不读取其工作区、配置、岗位库或日志。历史题库只解析本仓拆分前的固定 Git 版本，不执行其中的代码。
