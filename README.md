# JobPilot

JobPilot 是本机开发工作台，提供任务编排、代码检索、Agent 监测、开发知识库与离线评测。求职产品已拆分为独立项目 **JobHarbor**，原有岗位数据库与日志未迁移或删除。两个项目独立安装、运行和提交。

## 开发入口

请先阅读[项目规则](AGENTS.md)与[工作台架构](workbench/ARCHITECTURE.md)。后端的[共享模块](backend/README.md)负责配置、日志、向量编码和本机大模型访问。工作台的实际前端位于[监测台](workbench/monitor/frontend/README.md)。

[workbench/](workbench/README.md) 提供五个 [LangChain 开发 Agent](workbench/agents/README.md)。[开发入口](workbench/workflow/README.md)复用本机已登录的 Codex CLI，先[识别意图](workbench/workflow/intent/README.md)，再由匹配的角色调用 Codex。模型默认跟随本机设置，开发配置与求职业务模型分开。

工作台建设期间，所有项目开发由 Codex 直接完成，原生子 Agent 按[协作流程](.agents/README.md)核对需求、预审方案、实施和验收。[自动分派](backend/config/README.md#开发专用-codex)已关闭。工作台完成后按用户指示切换，详见[项目规则](AGENTS.md#开发-agent-入口)。

[Agent 监测台](workbench/monitor/README.md)提供本地 Web 页面，能查看意图识别、角色创建与复用、Codex 工具调用及最终结果。服务支持在[原任务下补充、确认及取消](workbench/monitor/backend/README.md#原任务人工决策)。按说明首次构建后，运行 `uv run --locked python -m workbench.monitor`，访问 [127.0.0.1:8765](http://127.0.0.1:8765/)。

## 验证

[测试说明](tests/README.md)列出了离线检查，业务拆分后的历史代码定位题通过[本仓固定的 Git 版本](workbench/evaluation/README.md#本地代码理解与定位评测)读取。其他工作台验收见[验收清单](tests/acceptance.md)。
