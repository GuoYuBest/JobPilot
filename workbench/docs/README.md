# 工作台文档

[工作台目录](../README.md) · [工作台架构](../ARCHITECTURE.md)

跨模块的接口和设计说明在此维护。各模块的使用方法随模块维护，测试报告写入项目根目录的 `output/tests/`。

[工作台截图](screenshots/README.md)存放项目首页的界面示例。

## 迁移后的入口

| 用途 | 当前入口 |
| --- | --- |
| 工作流命令 | `python -m workbench.workflow`，参见[调用说明](../workflow/README.md) |
| Python 宿主 | 从 [workbench.workflow.entry](../workflow/entry.py) 导入 `run_development`，原任务恢复使用同一入口模块 |
| 角色定义和调用 | [注册表](../agents/role_prompts.py)定义职责，[角色入口](../agents/role_agents.py)提供 `get_agent` |
| 标准工具和检索 | [工具清单](../tools/tool_scope.py)限制文件访问，[快照选择](../tools/retrieval_scope.py)为[检索器](../retrieval/README.md)提供必要源码 |
| 监测服务 | `python -m workbench.monitor`，构建目录见[启动说明](../monitor/README.md#启动) |
| 评测脚本 | 从 [workbench.evaluation](../evaluation/README.md) 运行检索、基准与隔离开发评测 |
| 交付确认 | 仅用于工作台的[已核验原任务](../monitor/README.md#确认交付)，由入口主 Codex 调用 |

工具、上下文和模型独立于工作流入口。历史评测以题目的参考提交为准，保留该版本的文件名和导入路径。当前工作区只使用工作台目录内的实现。
