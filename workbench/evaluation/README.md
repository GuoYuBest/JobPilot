# 评测系统

[工作台目录](../README.md) · [代码定位评测](../../core/monitor/README.md#本地代码理解与定位评测)和 [SWE 评测](../../core/monitor/README.md#自建-swe-代码评测)

管理评测数据、运行和判分，比较代码检索质量、任务通过率、耗时与 Token 用量。

隐藏测试和答案须与待评角色隔离。评测报告按[项目规则](../../AGENTS.md)存放在仓库根目录的 `output/tests/` 下。

## 工作台代码检索评测

在仓库根目录运行 `uv run --locked python -m workbench.evaluation.retrieval_eval` 进行静态评测。加 `--gemma` 时先运行静态组，再对同一批内存快照运行本机模型辅助组。两组各建一次索引，均以同一后端开发角色查询，每题最多 10 项，含最多 3 个主定义。模型组按实际策略跳过确定性命中，模型不可用时保留静态回退结果。查看 `model_calls` 和 `model_failures` 区分实际调用、跳过与失败。

[题库](retrieval-cases.json)基于 JobPilot `b0daaf0` 的真实代码人工编写。运行时使用[工作台的源码范围](../../core/development/retrieval_scope.py)，包括已跟踪的工作台 Python 代码和公开测试。用户任务、预期位置和已有答案均不能扩展范围。每次只把题面传入检索器，题号、分组、评分理由与预期位置只用于核分。

| 分组 | 数量 | 核对目标 |
| --- | ---: | --- |
| P | 3 | 明确文件路径，定位实现 |
| S | 5 | 给出标识符，省略路径 |
| B | 8 | 仅描述业务行为 |
| H | 4 | 通过语境区分同名定义 |
| A | 2 | 保留多个可能定义并标记歧义 |
| R | 6 | 主定义、指定直接调用方和对应测试 |
| N | 4 | 功能在求职业务后端实现，当前工作台检索范围内应返回空 |

[运行脚本](retrieval_eval.py)复用现有代码评测的 [Search](../../core/monitor/code_cases.py)、[计分汇总](../../core/monitor/code_eval.py)、[文件快照](../../core/file_snapshot.py)和 [AST 符号解析](../../core/roles/code_index.py)。旧题库预设有限候选，无法验证完整范围的候选召回。LangChain 的检索接口也不验证 Python 调用关系，因此在评分端额外校验主定义、调用表达式和测试引用。运行前发现符号或关系失效即停止。分组 N 的范围和题意随模块迁移人工复核。

### 报告解读

这是 Python 检索模块对照。运行脚本显式关闭前端快照，复用[同一索引](../retrieval/index.py)核对包含工厂内路由的 Python 坐标。此题库不衡量 TypeScript 和跨语言调用召回。所有题都直接调用检索器。额外按工作台[原话预检](../retrieval/query.py)分为 `eligible` 和 `bypassed`，仅表示题面能否触发无路径检索。生产入口还检查监测、标准工具、角色阶段和预算，点名文件时单独核对清单。

每次输出独立的 `output/tests/retrieval-<随机编号>/report.json`。用 `head` 核对运行时仓库基线，用题库与各文件 SHA-256 核对实际输入。未提交改动也可能进入工作副本快照。各组 `rows` 保留题号、结果状态、位置、缺口和计数，`summary` 按题型及全量汇总。

- 主定义按相对路径和限定名精确匹配。微平均召回率为命中数除以预期总数，精确率为命中数除以返回总数。分母为零时记为 `null`。主定义集合一致计入 `exact`，空题必须返回 `not_found` 且没有位置。
- R 组分别核对 `caller_hits` 和 `test_hits`，只计关系及位置都正确的指定证据。A 组的 `ambiguous` 计需补查的歧义状态。两类指标与主定义单独统计。
- `index_ms` 单列建索引耗时，`mean_ms` 为每题检索均值，包含实际发生的本机推理。`known_tokens` 仅累计已知用量，`unknown_usage` 非零时总用量不完整。
- `needs_codex` 是建议补查题数。本评测不启动 Codex，无法推断实际开发任务的工具调用、Token 或耗时节省。题库用于当前项目回归，部分题型共享目标，不能代替独立项目验证。
