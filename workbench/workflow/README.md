# 工作流编排

## 在 Codex 中使用

范围明确且本轮已授权修改的新任务，按 [Pilot 项目经理流程](../agents/README.md#pilot-项目经理)先做需求分析、任务拆分和规划复核，再由原聊天中的 Codex 直接开发。用 `Pilot 规划 ` 发起规划时，只汇报结果。

## 原任务恢复

旧工作台自动开发、原任务续跑、关联修复登记和旧项目经理复盘已退役。`python -m workbench.workflow` 返回不可用，原任务在[监测台](../monitor/README.md)供查询。任务的状态、回执、分派、交付和已保存的评测报告按原记录展示。

## 对话自动开发

旧的 `--chat`、`--simple-chat` 和执行选项均已退役。

### 最小 Codex 线路

历史最小线路回执继续使用原任务编号查询。

## 请求追踪与交付

显式 Pilot 规划和复核使用同一请求编号，按[开发日志](../logger/README.md)记录。旧工作台任务的交付记录只供查询。

首次规划用可信本机 Codex 会话和宿主保存的提交标识归属任务。入口复用 `task_store.lock_task_store` 和 SQLite 事务，在调用模型之前完成唯一登记。并发和重试使用原编号，重复回执没有可派发的规划决策。规划失败、进程中断或结果未知也保留登记。若进程退出前尚未写入日志，重复提交仍可返回原编号，后续进度以同编号的可核实事件为准。登记不保存用户正文，也不改变早于此功能产生的任务。LangChain 调用回调只能记录进入模型后的活动，不能为调用前并发登记或跨进程查询提供保证。

`PilotSubmission.planning_status` 表示已知的首次规划状态。`unconfirmed` 是已登记、结果待核实，`failed` 是首次规划调用失败，`decision_recorded` 表示已得到首次规划决策。用回执的 `monitor_url` 查询该编号的复核与开发进展。

总控阶段事件使用规划 UUID。规划判断同意委派时只记调度决定。原生项目经理的独立回执在桌面宿主核对调用来源后提交，入口只在校验格式和任务编号后记录具体状态。没有回执保留未确认，校验失败只记录固定事件。复核通过表示规划通过。

没有规划回执且宿主已确认原生项目经理失败或中断时，可分别以 `manager_outcome="failed"` 或 `manager_outcome="interrupted"` 随 `report=None` 调用 `review_pilot_manager`。运行结果未知时省略此字段。总控仅收到固定状态，只有停止交接这一项复核动作可用。

可信桌面宿主完成用户授权、版本、范围和原聊天的核对并实际接手后，调用 [`record_pilot_codex_stage(decision=decision, status="started", authorized=True)`](entry.py)，其中 `decision` 是本轮复核原样返回的 `PilotDecision`。完成现有开发交付验证后记录 `completed`，确知受阻、失败或中断分别记录 `blocked`、`failed`、`interrupted`。仅规划、未实际接手或结果未知时保留已有事件。入口只接受固定状态和同轮规划编号，由原聊天宿主验证事件来源和授权，无浏览器写入入口。结束记录须结合原编号的复核通过和接手记录理解，日志缺失时不补写。

沿用 Pydantic 回执解析、LangChain 调用监听器和开发日志文件写入回执。模型回调只能观察模型调用，无法核实原生角色回执归属或桌面 Codex 是否接手，因此在宿主确认处补充阶段事件。仅写固定词表和关联编号，规划内容、回执原文和授权材料不进入日志。

### 入口确认交付

已保存的旧任务交付凭据继续用于历史核验。桌面直接开发使用本页的交付登记。

## 结案与问题复盘

旧项目经理复盘入口已退役，先前的复盘记录仍可查阅。

## 建立关联修复任务

已有修复关系随历史快照展示。

## 本机 Gemma

独立辅助任务和答题评测沿用各自入口。[旧工作台代码评测](../evaluation/README.md)的运行分支已退役。

## 标准工具

[工具模块](../tools/README.md)维持独立验证和历史回执读取能力。Pilot 的规划调用使用完全访问沙箱，角色仅负责规划建议。

## 项目规则去重

历史监测事件保留采集时的模型材料和计量边界。当前 Pilot 复用工作台通用角色提示模板。

## 执行监测

监测台展示已记录的请求、阶段、工具事件和旧任务状态。请求状态不代表实际开发或恢复已启动。

## 桌面任务统计

桌面 Codex 实际执行日常开发时，主入口在第一次分派写入或更改文件前执行 `uv run --locked python -X utf8 -m workbench.workflow.desktop_delivery start`。标准输入为脱敏的单行 JSON，字段为 `task_id`（用 `uuid4().hex` 或 PowerShell 的 `[guid]::NewGuid().ToString('N')` 生成）、`summary`、`real_task=true`。保存回执中的原编号。同一次任务继续时沿用该编号。开始时间由登记程序记录，与工作台或 Gemma 样本采集开关独立。工作台任务、讨论、单独测试及评测不使用此入口。

成功时在[交付登记](#桌面交付登记)中附上 `task_id`，一起保存验证证据与结束时间。已确认失败、取消或结果不明时，以 `uv run --locked python -X utf8 -m workbench.workflow.desktop_delivery finish` 接收 `task_id` 和 `status`（`failed`、`cancelled` 或 `unconfirmed`）。登记程序按本机线程核对原记录，重复提交相同证据不会增加任务。桌面进程突然退出时可能拿不到结束回执，已建档任务继续显示为「未记录结束」。任务耗时是建档到收尾的墙钟时间，包含等待。桌面当前缺少可核实的任务级模型用量，页面标记为「未记录」。

完成任务的交付凭据缺失、损坏或时间无法对齐时，日常开发列表保留可核实的任务编号、起止时间和耗时，状态显示为「结果待核实」。登记入口继续严格核验原凭据。

本地登记复用任务库连接、SQLite 事务、Pydantic 契约及脱敏摘要校验。LangChain 的模型生命周期回调无法观察桌面宿主的模型请求，也无法核验桌面任务的结束或 Git 交付。[测试](../../tests/test_desktop_delivery.py)使用隔离任务库和虚构数据。

## 桌面交付登记

桌面 Codex 直接完成真实日常代码任务时，主 Codex 在独立测试、只读审查和本地提交完成后，通过 [desktop_delivery.py](desktop_delivery.py) 登记本轮交付。只有可信本机桌面入口可以登记。记录绑定当前非空 HEAD，依赖主入口如实核对独测计数及只读审查，登记程序本身不运行测试、模型或工作台。

将单条 UTF-8 JSON 交给 `uv run --locked python -m workbench.workflow.desktop_delivery`。填写完整的 `commit_id`、脱敏的单行 `summary`、实际运行并通过的 `python_tests`、`frontend_tests` 或 `browser_verified`。只在确有桌面浏览器验收通过时填 `browser_verified=true`，其余缺项省略。至少要有一项通过的检验记录，`review_passed` 与 `real_task` 必须以真实证据填 `true`。成功后返回 `recorded`，完全相同的登记返回 `already_recorded`，相同提交的冲突信息不能覆盖原记录。

桌面登记复用任务库的工作区连接与只读读取边界，使用单独的表，不生成工作台任务编号。已有工作台交付凭据的提交不可再登记为桌面来源。桌面记录不进入原任务交付门槛、请求监测、训练采集或 SWE 报告。旧工作区缺表时只读返回空，桌面环境无法核实的用量和耗时不登记。单条损坏记录单列，保留其他可用记录。
