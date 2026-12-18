# 工作台目录架构

[目录导航](README.md) · [现行架构](../core/ARCHITECTURE.md) · [项目规则](../AGENTS.md)

## 目标分工

[工作流](workflow/README.md)按宿主核准的任务范围安排[角色](agents/README.md)。角色启动前，[代码检索](retrieval/README.md)提供候选位置和缺口，[任务上下文](context/README.md)按权限、版本和预算选择可用资料。角色需要补查时，通过[工具](tools/README.md)核验当前源码。

[模型接入](models/README.md)统一对接供应商。[配置](config/README.md)提供经校验的运行参数，[开发日志](logger/README.md)按请求记录脱敏事件。[监测台](monitor/README.md)展示执行过程和[评测](evaluation/README.md)结果。人工决策由后端在原任务上核验。

## 与现有实现的关系

- 新增工作台能力优先放入本目录。求职业务继续使用根目录的 `backend/` 和 `frontend/`。
- 迁移时按模块核对现有调用方、权限范围、测试和启动入口，复用已有实现，避免新旧两套逻辑同时维护。
- 当前运行入口、配置和工具的文件访问范围保持不变。新增目录本身不授予工作台读取或修改其中内容的权限。

## 已接入的代码检索

[标准工具宿主](../core/development/retrieval_scope.py)负责文件授权、快照核对与调度内复用。[检索模块](retrieval/README.md)仅处理传入的源码快照。它复用 Python 静态索引、排序和本机模型客户端，用宿主 TypeScript 编译器解析前端快照，按 HTTP 方法与路径关联处理器、调用方和相关测试。角色收到坐标、接口与待核实项，点名 Python 文件时保留[原定位流程](../core/roles/code_search.py)的有限片段。

[pytest 与 mypy 配置](../pyproject.toml)和 [Ruff 检查命令](../tests/README.md)覆盖新目录。[标准工具](../core/development/tool_scope.py)仍按原清单读取项目，未向角色开放 `workbench/` 中的实现、题库或答案。
