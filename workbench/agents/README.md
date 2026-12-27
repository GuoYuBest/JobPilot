# 工作台 Agent

本目录维护 Pilot 的运行角色、原生项目经理定义和回执契约。项目经理、前后端开发、测试与审查五个旧工作台角色已退役。

## 角色注册

`ROLE_REGISTRY` 只注册 Pilot。原生项目经理由项目 Codex 配置按名加载，监测台角色列表同时显示两者的只读信息。旧角色编号与能力标识用于核对历史记录。

## 主 Agent

宿主通过 [`run_pilot(text, task_id=...)`](../workflow/entry.py) 单独调用 Pilot。输入是本轮目标和已核实的阶段材料，返回包含 `task_id`、`action`、`reason` 的[决策建议](pilot.py)。调用沿用角色的 LangChain 提示模板、Codex 适配器和 Pydantic 输出校验。Codex 适配器使用 `:danger-full-access`，继续禁用 Shell 和外部操作工具。编号用于核对回执归属。结果未知、工具失败或执行中断应建议暂停并保留现有证据。

单独调用 Pilot 只返回建议。桌面宿主可使用下面的原生项目经理规划流程提交回执。普通意图路由、原任务恢复和独立评测沿用原有角色范围。

## Pilot 项目经理

[项目经理提示词](prompts/pilot-manager.md)由[同步命令](prompts/README.md#维护方式)写入 [pilot-manager.toml](pilot-manager.toml)。该配置还保存原生角色的能力限制。[PilotManagerReport](pilot_manager.py) 校验规划回执。[项目级 Codex 配置](../../.codex/config.toml) 将角色名 `pilot_manager` 注册到这份定义。

范围明确、已获本轮修改授权的新开发任务先经过下列规划流程。使用 `Pilot 规划 ` 时，宿主只汇报规划和缺口。

1. 首次接受这项工作时，宿主为该次提交生成 `uuid4().hex`，将它与本聊天中的发起请求绑定并保留为 `submission_id`。只有明确的新工作生成新标识。补充、重复提交和结果未确认时沿用该标识，不能确认原标识时先核对原任务。调用 [`begin_pilot_planning(text, task_id=task_id, submission_id=submission_id)`](../workflow/entry.py)，其中 `task_id` 是拟分配的任务 UUID。仅首次调用返回同一编号和 `plan` 决策时继续委派。收到 `PilotSubmission` 重复提交回执时，用其中的原编号查状态，不再派发。只需查询时，调用 `find_pilot_submission(submission_id=submission_id)`。
2. 确认能按名选择 `pilot_manager`。只启动这一名子 Agent，记录角色和调用编号，提供原任务编号、目标、范围和必要的已核实资料。子 Agent 继承父会话权限，包括完全访问。角色配置关闭 Shell、应用、插件、记忆和权限请求工具，规划职责禁止写入和外部操作。宿主只交付规划所需资料。完全访问会话下，这些职责约束由角色配置和指令实现，文件系统沙箱本身不限写入。
3. 项目经理先理解本轮请求，区分讨论、索要方案和明确要求执行，提取目标、交付物和限制，并保留用户对同一任务的最新修订。提交前核对用户要求的覆盖、步骤依赖和可验证的验收条件，用现有资料修正可解决的缺口，自检通过后返回 `ready`。会改变交付且需用户决定的歧义返回 `clarify`，缺少关键前置条件时返回 `blocked`。`summary` 说明意图及需求，`steps` 按依赖排列任务，`acceptance` 给出验收条件和验证方式。
4. 宿主确认回执来自本轮原生调用，将首个 Pilot 决策对象和原生子 Agent 最终 JSON 原文交给 `review_pilot_manager(text, dispatch=dispatch, report=report)`。总控 Agent 做最终复核，仅对同编号的有效回执返回适用的 `finish`、`clarify` 或 `stop`。
5. 对项目经理 `ready` 且 Pilot `finish` 的结果，桌面主 Codex 在原聊天接手。它对照用户原话核实需求文档、拆分、当前实现和验证点，并核对本轮明确的开发授权，然后按[直接开发流程](../../.agents/README.md)实施、独立测试和只读审查。若本轮仅获准规划、范围发生变化或有阻断缺口，则先汇报，等待所需澄清或授权。

原生角色不可用、身份不明、回执缺失或结果未知时，停止派发并保留已核实状态，以 `report=None` 告知 Pilot。原调用结果未知时禁止重发。两次 Pilot 调用沿用同一个监测请求编号。`finish` 表示规划复核完成，实际开发由桌面主 Codex 负责。

## 工作台资料隔离

Pilot 复用 LangChain 的提示模板和现有只读 Codex 调用。工作台传入通用根规则和当前架构，其他任务和历史快照通过受控读取入口查询。

## 按任务选择项目资料

调用方通过 [ProjectContext](../context/project_context.py) 指定可信项目和可读文档范围。原话、历史和模型输出不能扩大范围。

## 工作台本地排序

旧工作流使用的排序和选材信息可与历史任务回执一同查询。独立检索通过[检索模块](../retrieval/README.md)使用。
