# AI 开发工作台

[工作台架构](ARCHITECTURE.md) · [项目规则](../AGENTS.md) · [离线测试](tests/README.md)

在项目根目录运行 `uv sync --locked` 同步 Python 依赖。按[启动说明](monitor/README.md#启动)构建桌面页面并启动 `uv run --locked python -m workbench.monitor`，浏览器访问 [本机工作台](http://127.0.0.1:8765/)。启动页面不会分派开发任务。

[工作流入口](workflow/README.md#在-codex-中使用)使用 `python -m workbench.workflow`，只在明确授权的范围内调用。日常开发由 Codex 直接完成，保留 `development.auto_route=false`。

| 目录 | 职责 |
| --- | --- |
| [knowledge/](knowledge/README.md) | 汇总经验证的开发经验，维护本机检索索引和使用回执。 |
| [agents/](agents/README.md) | 开发角色。维护项目经理、前端开发、后端开发、测试工程师和代码审查员的职责、提示词与注册信息。 |
| [retrieval/](retrieval/README.md) | 代码检索。在授权范围内定位实现、接口、直接调用方和相关测试，标出同名定义和缺失证据。 |
| [context/](context/README.md) | 任务上下文。按任务、角色权限和文件版本组织检索结果与交接资料，控制输入预算。 |
| [tools/](tools/README.md) | 工具管理。定义工具参数、授权检查、执行与结果校验，合并可独立完成的只读查询。 |
| [workflow/](workflow/README.md) | 工作流编排。管理任务路由、角色顺序、人工决策、取消和恢复。 |
| [models/](models/README.md) | 模型接入。集中管理工作台的模型客户端、调用和结构化输出，区分模型不可用、响应无效和有效空结果。 |
| [monitor/](monitor/README.md) | 监测台。提供桌面浏览器界面和配套 API，展示任务进度、工具事件和评测结果。 |
| [evaluation/](evaluation/README.md) | 评测系统。管理评测数据、运行和判分，比较代码检索质量、任务通过率、耗时与 Token 用量。 |
| [config/](config/README.md) | 工作台配置。说明模型、检索、工具、监测及日志的配置来源和校验入口。 |
| [logger/](logger/README.md) | 开发日志。按请求关联角色、模型与工具事件，记录结果类别、耗时和脱敏异常。 |
| [capture/](capture/README.md) | 默认开启的本机 Gemma 决策采集，关联补读、回执和返修，保留原文并支持逐条纠正和独立核验。 |
| [tests/](tests/README.md) | 工作台测试。存放检索和模型等模块的离线测试。流程、日志和监测等回归见[项目测试](../tests/README.md)。 |
| [docs/](docs/README.md) | 工作台文档。存放跨模块设计、接口约定与迁移说明。 |

[返回项目首页](../README.md)
