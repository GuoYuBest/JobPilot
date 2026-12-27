# 工作台 Agent

本目录维护 Pilot 的运行角色、原生项目经理定义和回执契约。项目经理、前后端开发、测试与审查五个旧工作台角色已退役。

## 角色注册

`ROLE_REGISTRY` 只注册 Pilot。原生项目经理由项目 Codex 配置按名加载，监测台角色列表同时显示两者的只读信息。旧角色编号与能力标识用于核对历史记录。

## 主 Agent

宿主通过 [`run_pilot(text, task_id=...)`](../workflow/entry.py) 单独调用 Pilot。输入是本轮目标和已核实的阶段材料，返回包含 `task_id`、`action`、`reason` 的[决策建议](pilot.py)。调用沿用角色的 LangChain 提示模板、Codex 适配器和只读权限，以及适配器对 Pydantic 输出契约的现有校验。编号用于核对回执归属。结果未知、工具失败或执行中断应建议暂停并保留现有证据。

单独调用 Pilot 只返回建议。桌面宿主可使用下面的原生项目经理规划流程提交回执。普通意图路由、原任务恢复和独立评测沿用原有角色范围。

## Pilot 项目经理

[pilot-manager.toml](pilot-manager.toml) 保存原生子 Agent 的提示词和能力限制。[PilotManagerReport](pilot_manager.py) 校验其规划回执。[项目级 Codex 配置](../../.codex/config.toml) 将角色名 `pilot_manager` 注册到这份定义。

在 JobPilot 的 Codex 项目聊天中，以 `Pilot 规划 ` 开头提交只读规划请求。桌面宿主按以下流程执行。

1. 生成新的 `uuid4().hex` 作为任务编号。只有 [`begin_pilot_planning(text, task_id=task_id)`](../workflow/entry.py) 返回同一编号且动作是 `plan`，才继续委派。
2. 核对原生调用环境具有实际只读权限且无对外操作工具，并确认能按名选择 `pilot_manager`。符合条件时只启动这一名子 Agent，记录角色和调用编号，提供原任务编号、目标、范围和必要的已核实资料。子 Agent 继承父会话权限，角色配置另关闭 Shell、应用、插件、记忆和权限请求工具。
3. 确认回执来自该调用后，将首个 Pilot 决策对象和原生子 Agent 最终 JSON 原文交给 `review_pilot_manager(text, dispatch=dispatch, report=report)`。校验通过后，Pilot 返回 `finish`、`clarify` 或 `stop`，宿主在原聊天汇报规划和缺口。

原生角色不可用、权限或身份不明、回执缺失或结果未知时，停止派发并保留已核实状态，以 `report=None` 告知 Pilot。原调用结果未知时禁止重发。两次 Pilot 调用沿用同一个监测请求编号。

## 工作台资料隔离

Pilot 复用 LangChain 的提示模板和现有只读 Codex 调用。工作台传入通用根规则和当前架构，其他任务和历史快照通过受控读取入口查询。

## 按任务选择项目资料

调用方通过 [ProjectContext](../context/project_context.py) 指定可信项目和可读文档范围。原话、历史和模型输出不能扩大范围。

## 工作台本地排序

旧工作流使用的排序和选材信息可与历史任务回执一同查询。独立检索通过[检索模块](../retrieval/README.md)使用。
