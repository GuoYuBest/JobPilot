# 通用开发模块

本目录存放可跨项目复用的开发工具和角色定义。JobPilot 的招聘业务由[后端](../backend/README.md)和[前端](../frontend/README.md)负责。

- [roles/](roles/README.md) 提供五个独立的 LangChain Agent。[角色提示词](roles/prompts/README.md)分别维护公共行为、工程要求和专属职责，项目规则和相关说明按当前请求读取。

从项目根目录运行 `uv sync --locked` 安装依赖。角色模块复用[项目日志](../backend/logger/README.md)，导入模块时不会加载模型或连接数据库。JobPilot 的项目约定统一维护在 [AGENTS.md](../AGENTS.md)，修改后下一次调用生效。
