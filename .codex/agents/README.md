# Pilot 项目经理

本目录保存 Codex 原生子 Agent 配置。[pilot-manager.toml](pilot-manager.toml) 定义 `pilot_manager`，负责把用户目标、明确限制和宿主已核实的资料整理成规划回执。根 Codex 在原聊天与用户交互。

在 JobPilot 的 Codex 项目聊天中，以 `Pilot 规划 ` 开头提交只读规划请求。根 Codex 按项目规则执行以下流程。

1. 为本轮生成一个新的 `uuid4().hex` 作为任务编号，将目标提交给工作台 [Pilot](../../workbench/workflow/entry.py)。只有 `begin_pilot_planning(text, task_id=task_id)` 返回同一任务编号且动作为 `plan`，才继续委派。
2. 核对原生调用环境实际启用只读权限且无对外操作工具，并确认能按名称选择 `pilot_manager`。子 Agent 继承父会话权限，配置另关闭 Shell、应用、插件、记忆和权限请求等工具。权限或角色身份无法核对时暂停。符合条件时只启动这一名子 Agent，记录返回的角色和调用编号，并提供原任务编号、目标、范围和必要的已核实资料。
3. 确认回执来自该调用后，使用 `review_pilot_manager(text, dispatch=dispatch, report=report)`，传入原任务、首个 Pilot 决策对象和子 Agent 最终 JSON 原文。工作台校验回执和任务编号，由 Pilot 给出 `finish`、`clarify` 或 `stop`。将规划及缺口带回原聊天。流程至此结束。

原生角色不可用、回执缺失、身份不符或结果未知时，根 Codex 停止派发、保留已核实状态，以 `report=None` 告知 Pilot。原调用结果未知时禁止重发。本流程由项目指令驱动，只在明确选择的规划请求中运行。

两次 Pilot 调用沿用同一个监测请求编号。桌面宿主用该编号校验规划和复核回执。本流程不创建工作台任务快照。
