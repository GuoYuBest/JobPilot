# 工作流编排

## 在 Codex 中使用

在项目聊天中用 `Pilot 规划 ` 开头发起[只读规划](../agents/README.md#pilot-项目经理)。桌面宿主按 Pilot 的规划决定启动新原生项目经理，再把同一请求的规划回执交回 Pilot。普通代码任务由桌面 Codex 按项目规则直接开发。

## 原任务恢复

旧工作台自动开发、原任务续跑、关联修复登记和旧项目经理复盘已退役。`python -m workbench.workflow` 返回不可用，原任务在[监测台](../monitor/README.md)供查询。任务的状态、回执、分派、交付和已保存的评测报告按原记录展示。

## 对话自动开发

旧的 `--chat`、`--simple-chat` 和执行选项均已退役。

### 最小 Codex 线路

历史最小线路回执继续使用原任务编号查询。

## 请求追踪与交付

显式 Pilot 规划和复核使用同一请求编号，按[开发日志](../logger/README.md)记录。旧工作台任务的交付记录只供查询。

### 入口确认交付

已保存的旧任务交付凭据继续用于历史核验。桌面直接开发使用本页的交付登记。

## 结案与问题复盘

旧项目经理复盘入口已退役，先前的复盘记录仍可查阅。

## 建立关联修复任务

已有修复关系随历史快照展示。

## 本机 Gemma

独立辅助任务和答题评测沿用各自入口。[旧工作台代码评测](../evaluation/README.md)的运行分支已退役。

## 标准工具

[工具模块](../tools/README.md)维持独立验证和历史回执读取能力。Pilot 的规划调用处于只读环境。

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
