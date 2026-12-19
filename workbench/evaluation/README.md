# 评测系统

[工作台目录](../README.md) · [代码定位评测](#本地代码理解与定位评测)和 [SWE 评测](#自建-swe-代码评测)

管理评测数据、运行和判分，比较代码检索质量、任务通过率、耗时与 Token 用量。[工作流基准](benchmark.py)、[题库](question_bank.py)和[答卷存储](quiz_store.py)由本模块维护，页面与 HTTP 契约见[监测台](../monitor/README.md#本地质量评测)。

隐藏测试和答案须与待评角色隔离。评测报告按[项目规则](../../AGENTS.md)存放在仓库根目录的 `output/tests/` 下。

## 工作台代码检索评测

在仓库根目录运行 `uv run --locked python -m workbench.evaluation.retrieval_eval` 进行静态评测。加 `--gemma` 时先运行静态组，再对同一批内存快照运行本机模型辅助组。两组各建一次索引，均以同一后端开发角色查询，每题最多 10 项，含最多 3 个主定义。模型组按实际策略跳过确定性命中，模型不可用时保留静态回退结果。查看 `model_calls` 和 `model_failures` 区分实际调用、跳过与失败。

[题库](retrieval-cases.json)基于 JobPilot `b0daaf0` 的真实代码人工编写。迁移后按当前模块更新路径，运行时使用[工作台的源码范围](../tools/retrieval_scope.py)，包括已跟踪的工作台 Python 代码和公开测试。用户任务、预期位置和已有答案均不能扩展范围。每次只把题面传入检索器，题号、分组、评分理由与预期位置只用于核分。

| 分组 | 数量 | 核对目标 |
| --- | ---: | --- |
| P | 3 | 明确文件路径，定位实现 |
| S | 5 | 给出标识符，省略路径 |
| B | 8 | 仅描述业务行为 |
| H | 4 | 通过语境区分同名定义 |
| A | 2 | 保留多个可能定义并标记歧义 |
| R | 6 | 主定义、指定直接调用方和对应测试 |
| N | 4 | 功能在业务后端实现，当前工作台检索范围内应返回空 |

[运行脚本](retrieval_eval.py)复用现有代码评测的 [Search](code_cases.py)、[计分汇总](code_eval.py)、[文件快照](../tools/file_snapshot.py)和 [AST 符号解析](../retrieval/code_index.py)。旧题库预设有限候选，无法验证完整范围的候选召回。LangChain 的检索接口也不验证 Python 调用关系，因此在评分端额外校验主定义、调用表达式和测试引用。运行前发现符号或关系失效即停止。分组 N 的范围和题意随模块迁移人工复核。

### 报告解读

这是 Python 检索模块对照。运行脚本显式关闭前端快照，复用[同一索引](../retrieval/index.py)核对包含工厂内路由的 Python 坐标。此题库不衡量 TypeScript 和跨语言调用召回。所有题都直接调用检索器。额外按工作台[原话预检](../retrieval/query.py)分为 `eligible` 和 `bypassed`，仅表示题面能否触发无路径检索。生产入口还检查监测、标准工具、角色阶段和预算，点名文件时单独核对清单。

每次输出独立的 `output/tests/retrieval-<随机编号>/report.json`。用 `head` 核对运行时仓库基线，用题库与各文件 SHA-256 核对实际输入。未提交改动也可能进入工作副本快照。各组 `rows` 保留题号、结果状态、位置、缺口和计数，`summary` 按题型及全量汇总。

- 主定义按相对路径和限定名精确匹配。微平均召回率为命中数除以预期总数，精确率为命中数除以返回总数。分母为零时记为 `null`。主定义集合一致计入 `exact`，空题必须返回 `not_found` 且没有位置。
- R 组分别核对 `caller_hits` 和 `test_hits`，只计关系及位置都正确的指定证据。A 组的 `ambiguous` 计需补查的歧义状态。两类指标与主定义单独统计。
- `index_ms` 单列建索引耗时，`mean_ms` 为每题检索均值，包含实际发生的本机推理。`known_tokens` 仅累计已知用量，`unknown_usage` 非零时总用量不完整。
- `needs_codex` 是建议补查题数。本评测不启动 Codex，无法推断实际开发任务的工具调用、Token 或耗时节省。题库用于当前项目回归，部分题型共享目标，不能代替独立项目验证。

## SWE 响应计量

开启首轮变动资料调度时，按同一请求的 `retrieval.planned` 事件单列宿主执行的批数。它们已计入角色只读批次耗时和搜读质量，不在模型发起的 `tool_counts.total` 内。核对总体操作量时把两项相加。角色私有材料仍计入模型输入，使用了自动展开的 `search_code` 仍按文本检索计，单看子类无法确认展开次数。宿主准备的变动资料可能因输入预算未下发，签发续读编号不等于模型已收到。

### 检索与阅读优化对照

新建工作台评测时，[评测入口](swe_trial.py)从已核验题目向[宿主](../tools/retrieval_scope.py)绑定公开需求及生产目标路径，核对副本根目录与完整原话。预检索对这两项做静态查询，写入与执行规则仍随完整原话交给角色。字段只接受某种值类型的表述与读取限制分开判断，其他限制仍按原规则检查。普通请求、直连、恢复均不使用该绑定。题号、参考提交、隐藏检查不参与检索。复用 ContextVar 隔离同次调用，LangChain 提示模板不验证题目与副本身份。见[离线回归](../../tests/test_swe_eval.py)。

**模型响应轮数和工具调用次数并列为核心指标。** 在[评测总览](../monitor/frontend/README.md#代码评测)查看「模型响应」和「工具调用」。对照工作台改动前后时，取两份 `report.json` 中同题、同起点和参考版本、已判分的 `cases[].platform`，核对模型、分叉模式和工具配置。先列修复与回归结果，再并列以下计数、整题耗时、总 Token 和未缓存输入。缺测项保留未知。

| 指标 | 每题核对方法 |
| --- | --- |
| 模型响应轮数 | 累加 `stages[].responses`，含意图识别、实际发生的预热和无工具响应。一次模型调用可有多次响应。 |
| 工具调用次数 | 取 `tool_counts.total`，含失败。原生命令与标准工具的拆分粒度可能不同，比较时注明变化。 |

定位补查成本时，按 `tool_trace[].role` 分组。在每次响应的 `tools` 中，凡 `stages` 含 `search` 或 `read` 的工具各计一次，同时涉及两类也只计一次。该响应只要有这类工具，就计一轮涉及搜读的响应。此口径包含混合操作，不能直接用页面「检索与阅读」一行代替。合并工具后若响应轮数未降，只能确认调用变少。是否提速还要对照整题耗时。

### 同题多轮离线对比

[离线命令](swe_compare.py)只读 `output/tests/<轮次>/report.json`、同目录的 `calibration.json` 和对应的本机任务快照。它只向终端打印工作台侧汇总，不会启动评测、调用模型、重新判分或修改历史。将示例中的轮次换成已有编号，每个 `--group` 后跟一个版本标签和该版本的轮次。只传一组可查看组内波动。

```powershell
uv run --locked python -m workbench.evaluation.swe_compare --case JP-001 --group before swe-old-a swe-old-b --group after swe-new-a swe-new-b
```

- 只接受已判分的解决和未解决样本。组内和跨组均禁止重复轮次或请求。核对题面、起点、参考提交、校准摘要、验收基线、模型和已记录的预热次数，条件不一致时停止。旧报告缺少工作台提交号及完整启动参数，标签由调用者提供，需另行确认组内版本相同、分叉模式和工具配置可比。
- 每版建议对照 2–3 个独立样本。按轮列修复、回归结果，按指标列有效轮数、均值和样本标准差。缺测不补零，单次无法判断稳定收益。总 Token 等于输入加输出，未缓存输入等于输入减缓存输入，作答耗时以秒计。
- 可加 `--weights 0.1 4` 查看折算输入 Token，示例公式为未缓存输入加 0.1 倍缓存输入和 4 倍输出。需要估算费用时另传 `--prices 输入单价 缓存单价 输出单价`，依次按每百万未缓存输入、缓存输入、输出计费，币种沿用传入单价。权重仅作演示，不内置报价，其他费用需另行核算。
- `read_quality` 按成功返回的搜读请求计截断、重复、非空完整率，重复可能与另两项重叠。`read_recovery` 的截断原因按段计，续读成功率按尝试计，未补齐按区间计。重复字符按引用压缩前同查询同正文计，不能折算为模型输入或节省量。分别报告有记录的轮数，仅合计有明细的角色。旧快照缺项或本机无快照时无法还原，损坏或与任务不符则停止。
- [签发后首批搜读](../monitor/frontend/README.md)将有 `read_followup` 记录的编号数与已知签发总数对照。复用任务快照校验和 `Counter`，只累加有记录的七类计数。另列 CLI 工具完成事件原样确认下发的编号数，重复确认只计一次，分母只含有记录的编号，无法判断模型是否阅读。旧任务缺测时不归入「无后续搜读」。编号可能在后续批次才被使用，首批统计不能代替续读成功率。

复用 `load_report`、`read_snapshot`、`parse_unique_json` 和 Pydantic 校验报告及校准，`read_task_snapshot` 与 `delivery_gap` 核验对应评测任务。LangChain 的 `UsageMetadataCallbackHandler` 不能还原离线历史及工具搜读计数，因此用标准库 `statistics` 和 `decimal` 处理已记录的数字。见[离线测试](../../tests/test_swe_compare.py)。

### 父会话预热对照

仅在明确授权真实调用后运行 `uv run --locked python -m workbench.evaluation.cache_probe --execute`。[独立探针](cache_probe.py)用临时空目录、固定合成确认任务和当前登录的只读 CLI。先恢复本轮新建的临时父历史，完成一次推理，再各自从已完成的父轮分叉一次。第一个分支沿用父输出格式，第二个更换字段。三轮都禁用 shell，不接受工具调用。父轮失败、历史变动、回执或计量不完整时停止，不重发。只输出本轮标识、模型和各轮计量，不执行题目，不改变工作台默认行为。

复用 LangChain `HumanMessage`、`get_buffer_string`、现有 Pydantic 输出契约生成和只读会话驱动。LangChain 结果缓存无法区分 CLI 子会话的累计用量，故沿用 `TurnMeter` 以父轮为基线，分别与两个分支的末次用量交叉核对。比较子轮缓存输入和父轮输入时单列预热成本，单次命中不能证明多角色整体节省。模拟步骤见[回环测试](../../tests/test_swe_cache.py)。

### 工作台分叉

仅 `--warm-fork` 的子角色与父会话统一关闭 CLI 通用 shell，避免分叉时在历史尾部重复注入原生工具声明。保留原生补丁、按角色授权的标准读查、测试和检查动作。不能执行任意脚本，现有动作无法验证时如实报告缺口。普通工作台、冷分叉及直连配置不变。LangChain 消息和工具回调无法设置 CLI 内建工具，故由[会话驱动](../models/swe_driver.py)统一传递参数，[离线回环](../../tests/test_swe_cache.py)同时检查父轮声明与子轮追加段。

新工作台评测可选 `--warm-fork`。意图识别完成后，首次只读规划仅将已核验的公共前缀交给[公共预热](../models/fork_warmup.py)，用禁用 shell 的只读会话完成一轮固定的布尔确认。不传题目、角色资料、工作计划或角色回执，不接受工具调用。核实父轮完成事件后，重新绑定历史摘要，才允许各角色从同一份已完成历史独立分叉。预热失败、监测中断或历史变化时停止，不回退到冷分叉。显式开关只影响本次评测，原独立探针也复用这条确认路径。

使用现有 LangChain 公共消息序列化、Pydantic 输出契约和 CLI 监测通道。LangChain 的结果缓存不能建立服务端会话历史或拆分分叉累计用量。评测用 `start_meter` 将预热单列为 `warmup`，计入总时长和总用量。各分支从父轮的累计终值开始计量，项目经理继续拆解时从上一轮累计终值开始，避免重复计入父轮。分支保留独立输出格式、工具白名单和沙箱。见[本机回环测试](../../tests/test_swe_cache.py)。

工作台新评测可选 `--fork`，要求启用标准工具。意图识别独立。进入只读规划时，[会话驱动](../models/swe_driver.py)在临时目录启动未登录的只读父线程，以用户消息注入经核验的公共资料，确认落盘后退出，不启动推理。各角色从同一历史创建独立临时线程，只追加本角色指令、资料和任务，沿用各自输出契约和沙箱。项目经理拆解仍可续接自己的分析。父历史绑定请求、模型、副本、公共文本和文件摘要，核验来源或权限失败时停止，结束后清理临时目录。不同请求间不共享。

CLI 分叉会继承工具定义。[工具适配](../tools/agent_tools.py)只注册公共读取和 `role_action`，沿用 LangChain 的 `convert_to_openai_function` 和 Pydantic 生成契约。宿主根据原角色白名单解析动作，再走原参数校验、执行和计量。提示词仍由 `get_buffer_string` 序列化。LangChain 消息历史与回调无法设置 CLI 父线程或验证分叉来源，故复用现有 App Server 通道和 `read_snapshot` 检查本轮历史。[本地回环对照](../../tests/test_swe_cache.py)仅核对请求前缀和键，实际命中以服务返回的缓存输入为准。

两侧临时会话均在收到结束事件后关闭输入并分块排空剩余通知，最多等待 60 秒退出。复用原非阻塞管道和 `READ_SIZE`，不记录尾部内容。进程异常或退出超时仍报错，不重发题目。

仅在 SWE 工作台侧，依据 [LangChain 动态系统消息](../agents/README.md) 的文件边界，把宿主固定约束和根规则组装为独立消息。其余资料、角色与阶段指令仍置于历史之前。复用 `SystemMessage` 和 `get_buffer_string(format="xml")` 分段转义，完整文本及输出契约仍计入预算。核验临时线程的工作区与权限后，使用 [thread/inject_items](https://learn.chatgpt.com/docs/app-server#inject-items-into-a-thread) 添加一条用户级消息，收到确认后才将本轮剩余内容交给 `turn/start`，不提升项目资料权限。缺少可信边界、注入回执异常时停止。直连、分类、摘要及日常 CLI 保持原路径。LangChain 结果缓存保持关闭。

同一评测副本内，仅允许同一请求中相邻的项目经理需求分析和任务拆分共享只读临时线程。拆分前重新检查宿主授权、模型、进程参数、目录和公共段。首次必须已正常完成且最后一次响应的上下文用量可信，上一轮末尾的输入加输出与本次完整估算之和不超过预算。发生摘要、条件不符或用量缺测时不继承会话，按原路径独立启动下一阶段。已开始的步骤不重试。拆分沿用已注入的公共段，仍发送最新角色资料、阶段约束和经校验的需求文档，使用新的输出契约。后续开发、独立测试、审查及返修始终另开隔离会话。暂停或异常离开副本时释放保留的进程，禁止跨任务续接。

LangChain 的消息历史与模型缓存不能保留 App Server 的临时进程、会话编号和协议状态。用标准库 `ContextVar`、`ExitStack` 限制续接生命周期，用线程累计值减去上一轮终值计算拆分用量，核对轮次编号、增量及写入计数。公共前缀字符数按每轮完整逻辑输入统计，续接时包含已保留的公共段，不代表网络传输量。临时线程复用与分段都不能保证供应商缓存命中。见[协议回归](../../tests/test_swe_driver.py)与[跨轮计量](../../tests/test_swe_usage.py)。

同一工具的开始和首次完成通知可能分别携带命令、协议动作或仅有编号。按同一调用的同一编号合并可核实标签，更新原响应分类，跨过用量通知也不改变工具的响应位置。重复完成通知不再计数，无法对齐时不补。评测通过 [TurnMeter](../logger/swe_usage.py) 记录首次有效用量更新及整次调用的输入、命中、写入和角色。写入使用累计值，重复通知不增加响应数，缺失时不按零处理。若首个增量与通知的 last 不符，不拆分首次响应。仅在单题单侧的 `measure_trial` 期间用标准库 `commonprefix` 比较最终宿主文本，以完整非空行精确匹配统计重复字符。临时正文在退出时清空，不写日志、回执或摘要库。LangChain 的 `UsageMetadataCallbackHandler` 能汇总模型调用，无法观察 CLI 内部首个响应，也不能比较宿主实际发出的文本。

仅在独立评测副本内使用 [swe_driver.py](../models/swe_driver.py)。本机 CLI 通过标准输入输出启动临时 [App Server](https://developers.openai.com/codex/app-server/)，沿用 `codex_command` 的配置覆盖、禁用项、子进程环境和结构化输出契约。核实权限、工作目录、模型和推理强度后才提交一次。读调用沿用超时，写调用保留静默告警。异常不自动重发。复用 EventLines、CodexEvents 和开发日志白名单，原始通知仅在内存中处理。常规开发继续使用原入口。

[swe_usage.py](../logger/swe_usage.py) 复用命令标签和官方工具分类，在每次 `thread/tokenUsage/updated` 通知中按累计计数差分。重复通知不重算，同一工具首次出现时归入当前响应，完成事件按同一调用内的工具编号补齐原记录，即使跨越用量通知也不另计。直连和工作台共用同一计量器，按每次调用内部的工具事件编号去重，跨调用重新计数。复用命令解析器的完整固定词表和 CLI 的检索、读文件标记。工具分类计数独立于响应阶段，缺少工具编号时整题该侧不提供工具次数。页面按[同题口径](#自建-swe-代码评测)显示。LangChain 的 UsageMetadataCallbackHandler、BaseChatModel 和链回调只知道整个模型调用，无法取得该调用内部多次推理的工具边界。文档加载、转换、切分和检索接口不参与进程协议和计量。

[工具计量](../logger/swe_tools.py) 复用 `command_actions` 的固定词表，分类检查所有可识别操作，展示最多三个不同标签。Git 检索和检查与其他命令共用操作子类，摘要为 Git 操作保留一个标签，避免命令顺序影响分组。两端共用 `ToolReading.from_item`，在展示截断前合并命令操作与协议 `commandActions`。只保存[固定子类](../logger/swe_tools.py)及其所属阶段。同一工具的多个子类可重叠，阶段和全程各自去重。仅按明确文件名、后缀区分源码、文档、配置，其余记为普通文件读取。LangChain 的 `BaseCallbackHandler.on_tool_start` 无法识别 CLI 复合命令中的独立操作。协议提供的 `durationMs` 优先，缺失时仅在同时观察到开始和结束时使用 `perf_counter_ns` 的差值。重复结束通知不覆盖首次结果。模型的累计用量与 `last` 冲突时不发布无法可靠归属的工具序列。

只在内存中量取命令合并输出、MCP 文本和动态工具文本。MCP 只有结构化结果时和网络检索结果按紧凑 JSON 计量。补丁、参数、二进制内容以及未提供的返回不当作文本。复用锁定的 LangChain `count_tokens_approximately` 默认每四个字符约一个 Token，扣除空消息开销。该口径面向代码，与上下文压缩的保守预算用途不同，中文等文本可能低估。LangChain 的链级工具回调看不到 App Server 进程内的独立工具事件。

## 自建 SWE 代码评测

JP-001 在直连和工作台作答时均使用 `workbench/monitor/backend/quiz_models.py`。仅在隔离副本调整包目录和 Python、Markdown 中的包引用，目标源码保持原始字节。两份项目文档从 `a9d34cc` 的 Git 归档读取，匹配起点 `AGENTS.md` 的行尾。遇到该文件混用行尾时停止准备。作答路径和文档版本计入校准摘要，须新建轮次。其他题目保持原布局，尚未适配当前工作台的[源码范围](../config/source_paths.py)。

提取前核对全部更改的路径。复用 Git `diff --relative` 和路径前缀生成指向原始 `core/monitor/backend/` 的生产补丁，判分仍在未改写的历史副本上运行。LangChain 的提示词和文档加载接口不管理 Git 归档、补丁及行尾，沿用 [Git 与标准库归档处理](swe_dataset.py)。涉及工作台路径的历史成绩仅供参考。

两侧共用[临时副本准备](swe_dataset.py)。副本首次暂存后用 Git 的 `ls-files --eol -z` 核实索引和工作区行尾。仅当有换行的文本全部为 CRLF 时，在副本本地沿用已有空白检查并追加 `cr-at-eol`，让 `git diff --check` 按原格式检查。纯 LF、混合或不确定的副本不调整。保留原文件、补丁字节和用户配置，实际行尾空格、制表符及末尾空行仍报错。LangChain 文档加载和切分无法设置临时 Git 的行尾判定。见[行尾回归测试](../../tests/test_swe_whitespace.py)。

[质量评测 → 代码评测](http://127.0.0.1:8765/#swe) 读取本机最新报告及历史轮次。采用 SWE-bench 的补丁测试思路，题目来自 JobPilot 历史提交，不能作为官方榜单成绩。没有 Docker、上传或提交钩子。每个提交不会自动变为题目。

[题目定义](swe_dataset.py)固定中文需求、参考提交、允许修改的文件和[隐藏测试](swe_checks.py.txt)。隐藏测试以文本模板存放，仅在隔离副本中按历史版本的包路径执行。历史提交的源码布局和判分依据保持不变。

在完整 Git 仓库、已同步的锁定环境和离线 uv 缓存下，用新的轮次编号操作。首条命令自动提取各提交的第一父版本，在旧版和参考版分别回放，生成题集及逐项基线。旧版必须有失败项和通过项，参考版必须全过。

```powershell
uv run --locked python -m workbench.evaluation.swe_eval prepare swe-demo
uv run --locked python -m workbench.evaluation.swe_eval run swe-demo --case JP-001 --arm direct --execute
uv run --locked python -m workbench.evaluation.swe_eval run swe-demo --case JP-001 --arm platform --execute
uv run --locked python -m workbench.evaluation.swe_eval grade swe-demo --execute
```

试验跨角色缓存时，仅在新一轮 `run ... --arm platform --execute` 末尾选择一种[工作台分叉](#工作台分叉)模式。默认不分叉，直连或恢复均不支持这两个选项。

- `--fork` 只注入公共资料，不增加模型预热轮次。
- `--warm-fork` 在分叉前增加一次只读父会话推理。父子会话均关闭通用 shell，按原授权保留标准工具和原生补丁。需要额外脚本的任务可能受限。报告单列公共预热（`warmup`），其响应、耗时与用量计入全程。各角色沿用同一父轮的累计用量基线，分别核算增量。
- `--warm-fork --code-map` 在公共预热之外单独增加一次只读、禁用工具的 Codex 代码梳理。各角色按已核验的位置复用本轮缓存，源码不进入共享父历史。梳理耗时与用量也计入 `warmup`，比较总量时要计入两次调用。仅新建工作台作答可选，直连、冷分叉、恢复、准备、判分和归档均拒绝此开关。日常开发和未指定该开关的评测保持原行为。

复用 [argparse 入口](swe_eval.py)与[单次作答](swe_trial.py)校验选项，沿用 [fork_session](../models/swe_driver.py) 限定本轮范围。LangChain 的 `RunnableConfig` 无法校验本机评测命令、分叉模式与恢复状态的组合。见[离线入口与计量回归](../../tests/test_swe_eval.py)。

比较时单列各角色首次响应的缓存输入，项目经理后续拆解不算首次。核对全程未缓存输入时应包含父轮成本。

两条 run 各调用真实 Codex 一次作答，平台内部按角色调用多次。仅在明确授权后执行，按需选择题号，每个题号和组别只运行一次。直连复用 LangChain PromptTemplate 和 RunnableLambda，工作台复用手动分派、独立测试、审查及交付证据检查。两组都通过本机 CLI 的 [App Server 临时会话](#swe-响应计量)作答，统一指定模型与低推理强度，作答目录只含起点快照和本地依赖。宿主按目录隔离，无法提供虚拟机级隔离。

每题目录的 `usage.json` 按调用顺序分组，每次调用只保存各次响应的分类、耗时及用量数字。计量完整且与直连回执或工作台全请求事件对齐时才生成。按两次有效累计用量更新之间的活动将响应归入检索、阅读、修改、验证、混合、其他或无工具。间隔包括推理、工具执行和进程开销，首次从启动调用前计时，末次用量后的收尾和调用之间的时间只计入题目总耗时。工具分类依据可识别的动作，无法区分任意脚本的内部操作。多类活动同一响应归入混合。Token 属于整次响应，包含此前上下文，不能据此推算某条命令的独立费用。缓存输入是输入的子集。

直连与工作台共用 [TurnMeter](../logger/swe_usage.py)。`tool_counts` 记录发起的工具调用，含失败尝试。一次复合命令是一次调用，检索、阅读、修改、验证、其他分别按涉及该类别的调用计数，同一类别在一次调用内只计一次。各类别可重叠，总数按工具编号在各次模型调用内去重。即使整次响应归入混合，也能单独看到所用工具的分类计数。只保存固定分类和数字，不提供命令参数或推测脚本内部行为。历史记录没有工具明细时不回填。

本地可选的 `activity.json` 与 `usage.json` 按调用和响应下标对应。用于核对长命令跨越响应边界的情况，原工具仍只归首次出现的响应。每段只保存非负整数。旧记录缺少新增字段时按缺测处理。

- `pending_dynamic` 是此刻待完成的动态工具数，`completed_dynamic` 是本段首次收到完成通知的数量。`queued_replies` 是宿主已排队返回的工具结果数，不等于模型已消费。
- `unaccompanied_usage` 标记没有新工具、待完成或已完成工具、排队回执、助手消息和终端交互的用量段。仅供定位，不能据此扣减 Token 或断定发生重试。

- `pending_commands` 是本次用量更新时已启动、尚未收到完成通知的命令数，不能跨段相加。`completed_commands` 为本段首次收到完成通知的命令数，包含失败的命令。
- `commentary`、`final_answer`、`other_messages` 按本段首次完成的助手消息及其阶段统计，未标注的归入其他。`terminal_interactions` 只统计终端交互通知，无法区分轮询和键入，也不代表所有等待。

[计量器](../logger/swe_usage.py)复用同一调用内的事件去重及用量边界。LangChain 的 `UsageMetadataCallbackHandler` 与 `with_listeners` 看不到 CLI 内部的命令完成和消息阶段。末次有效用量更新后的活动不回填。无新工具的响应可能仍在等待，不能直接视为可删除的响应。没有可靠工具明细、消息完成编号缺失或冲突时不发布活动数据，不影响原有判分和回执。无正文、命令或标识写入此文件。见[计量测试](../../tests/test_swe_usage.py)和[协议测试](../../tests/test_swe_driver.py)。

[代码评测页面](../monitor/frontend/README.md#代码评测)的评测总览、阶段对比、工具对比、角色对比、逐题验收共用一组轮次选择。左侧固定 Codex 直连，右侧固定工作台。模型计量在应用补丁和外部判分之前结束。

「阶段对比」按同版本、双方已判且都有阶段记录的题求均值。页面用 [tool_trace](../monitor/backend/README.md#代码评测报告) 把原始记录细分为十个平铺阶段。仅涉及检索和阅读两类的响应归「检索与阅读」，多类中含测试或检查的归「组合验证」，其余多类归「其他组合」。每次响应的耗时和 Token 只归一行，单项工具次数仍包含组合中的调用。全程用原始记录核对，旧报告无法细分的验证和混合用量仍计入全程。缺失或不一致的明细不补算，原始回执保留。

「工具对比」默认按八类工具归组，也可切换至原始阶段、工具类型或操作，展开查看逐题明细。两侧沿用同一套操作子类。旧记录仅用已保存的类型、阶段和动作标签。工具耗时优先取协议值，其次取开始到完成通知的观测间隔，并行区间可能重叠。返回量按可见文本的字符数和 UTF-8 字节数计算，空字符串计零，未提供文本时缺测。[返回 Token 估算](../logger/swe_tools.py)复用 LangChain 的 `count_tokens_approximately`，仅供排查上下文来源，不计入模型实测用量。

每题目录可选的 `context.json` 只供离线分析每次调用的初始输入。数组下标与 `usage.json` 外层和回执 `cache_calls` 对应。每项仅保存七个字符计数，不写入提示词、路径、命令或角色名。根规则 `root_chars`、参考资料 `reference_chars`、角色提示 `role_chars`、通用与阶段指令 `instructions_chars`、任务内容 `task_chars`、消息包装与转义 `envelope_chars` 之和须等于该次 `prompt_chars`。输出契约 `schema_chars` 单独计数。仅当整题用量核对通过、每次首响可靠且所有调用都有完整分段时生成。缺测时不补零，不影响原有用量和成绩。该文件不进入报告或历史接口。

LangChain 消息和回调不提供 CLI 实际首响的分段 Token。可对照同下标 `cache_calls` 的 `first_input_tokens` 和 `first_cached_input_tokens`。字符数不包含 CLI 隐式指令、工具定义、线程继承内容或后续工具返回，不能据此换算各段 Token、缓存命中或费用。

工作台将根规则独立作为用户级消息注入。[项目经理的两次只读调用](#swe-响应计量)满足条件时使用同一临时线程，仍分别统计首次响应和本轮增量。其他角色不继承此线程。复测时应区分同角色续接与跨角色首响，前缀长度按逻辑输入统计。

「角色对比」按与阶段表相同的题集累计。直连只显示本侧合计，工作台在调用记录齐全时另按实际角色汇总。首次响应从每次调用开始计至首个有效用量更新，含进程启动。首响未缓存输入按调用累加，命中率为缓存输入除以输入总量，无输入时不显示百分比，写入不另加。公共前缀和重复行按每次调用平均字符数展示，首次调用两者均为零。两者可能重叠，只反映宿主可见文本，不含 CLI 隐式指令及独立输出契约，不能推算实际命中或费用。

每侧回执限 1 MiB，超过 64 次调用时保留阶段统计并省略整组缓存及工具明细。若回执或合并后的报告超限，先省略可选子类。仍超限时回执省略整侧工具明细，超过 4 MiB 的报告省略全部工具明细，原回执不变。发布时提示已判但缺少逐响应记录的题和入口。

验收前由 Codex 核对 `output/tests/swe-demo/` 下的 candidate.patch。grade 会在本机执行补丁代码，仅适用于受信项目与已检查的补丁。校验摘要和文件范围后，把生产改动应用到新副本，加入隐藏测试并运行 pytest。旧失败项须全部修复、旧通过项须全部保持。未作答、受阻和异常分别展示。report.json 同步发布到开发日志目录的 swe-latest.json。正常耗时统计调用阶段，Token 包含缓存输入。复用 Git、pytest、JUnit XML 和 Pydantic，文档加载、HTML 解析、转换、切分、检索及 LangSmith 在线实验接口不提供历史快照或补丁验收。

`grade` 发布时按轮次编号自动归档。同一轮重新判分会更新该轮成绩，独立复测请使用新编号。要将可信、已脱敏的旧轮次加入[历史列表](../monitor/backend/README.md#代码评测报告)，例如 `output/tests/swe-demo/report.json`，执行 `uv run --locked python -m workbench.evaluation.swe_eval archive swe-demo`。仅校验并归档指定报告，不调用模型、不执行补丁、不改最新快照。已有同编号且内容不同的归档会拒绝导入。

工作台角色可用[标准工具](../tools/README.md#标准工具)。原生动态调用按固定工具名记入原阶段与操作子类，空匹配计完成，执行错误计失败。直连不注册工作台工具。角色可按授权使用原生工具，按实际事件计量，不按注册数量推算节省。

## 本地代码理解与定位评测

只比较**静态代码定位**时，在仓库根目录运行 `uv run --locked python -m workbench.evaluation.code_eval --static-only`。该模式只执行 30 道检索题，不读取模型配置、不探测 Ollama、不推理，不能与 `--port` 同用。使用同批固定候选与题面分别运行源码 BM25（`source`）、目录 BM25（`ast`）及[静态依赖与关键词排序](../retrieval/code_search.py)（`static`）。每题可留空，最多三项。LangSmith 在本地核对 90 份逐题结果。未执行的阅读题按 `skipped_reading` 单列，JSONL 仅导出检索题。

静态报告的 `summary` 按全体题目合计，各题库的同名字段单独汇总。召回率为命中的必需位置数除以必需位置总数，精确率以选中位置总数为分母，分母为零时记为 `null`。`complete` 只统计非空正例中找全必需位置的题数，允许多选。`exact` 包含无匹配题，要求集合完全一致。`selected_chars` 逐题累计入选定义的源码字符数，同一位置跨题重复计。复用原有题集加载、BM25、`score_batch` 与 `verify_quiz_scores`。LangSmith 的逐题分数不含位置与源码长度，因此用 `Counter` 汇总已核验的结果。任务中断或候选越界时不发布成绩。

这套专项评测与 SWE 开发判分、网页答卷分开存放。在仓库根目录运行 `uv run --locked python -m workbench.evaluation.code_eval`，可用 `--port` 指向另一台本机回环实例。须先按[本机准备](../../backend/llm/README.md#本机准备)关闭 Ollama 云功能并安装已配置的检索模型。运行前后核对服务状态和模型摘要。仅本次设温度为零，不改变工作台配置。完整运行包含 84 次本机推理，无 Codex 或开发角色调用。

| 题库 | 检索 | 阅读 | 主题 |
|---|---:|---:|---|
| [工作台](code-monitor.json) | 10 | 4 | 答卷校验、版本兼容、隐藏验收、请求体边界 |
| [开发流程](code-workflow.json) | 10 | 4 | 授权、恢复、返修、角色定位与检索回退 |
| [业务后端](code-backend.json) | 10 | 4 | 解析、记录拆分、来源状态、分段及事务 |

开发流程题库按当前定义核对验收案例、任务顺序和交接定位。旧格式的定位行须整组有效，遇到越界路径保留完整原文。见[阅读题回归](../../tests/test_code_eval.py)。模块拆分后 W01、W03、W04 的必需位置和 WR4 的正确选项已更新，跨版本对照前须核对候选和答案。

[题目加载](code_cases.py)只解析本库列出的 Python 文件，不执行其内容。复用受限快照、Pydantic 和 Python AST，按含装饰器的起止行提取完整定义，拒绝歧义、越界、候选重叠及未知答案。LangChain 的通用加载器、HTML 转换和文本切分器不能核验 Python 符号边界。两个基线复用[现有分词和 SQLite FTS5 BM25](../retrieval/project_ranking.py)，分别输入符号名加源码、符号目录摘要。按相关度取最多三项，仅比较固定候选，不代表全仓召回或工作台线上检索。

[评测入口](code_eval.py)复用 `open_llm().invoke_structured`、LangChain 模板及耗时回调。首轮按符号名称的 SHA-256 排序。模型只根据路径、符号、参数名和文档摘要选择至多三个编号，可留空。阅读题单独给定源码和四个选项。复测反转候选或选项后还原原编号。两轮均不发送理由和答案。超预算或调用异常停止，重复、越界编号按无效作答计错。所选代码量只能说明候选片段字符数，不可当成 Codex Token 节省。

复用 [LangSmith 本地客户端](langsmith_eval.py)和[答卷核分](quiz_eval.py)的 `Client.evaluate`。以候选集合严格相等或正确选项计 `exact`，漏选、多选、无效都不通过。SDK 仅在内存核对作答和分数，关闭追踪与上传。结果写到独立的 `output/tests/code-*/`。其中 `report.json` 记录模型摘要、源码位置与哈希、逐题选择、漏选、多选和模型调用耗时。按必需位置合计计算召回率，按选中位置合计计算精确率。无匹配题单独看能否留空。另导出 `dataset.jsonl`，含离线复核所需的候选、阅读源码、选项与答案依据，仅留本机，不写入工作台题库。测试见[专项验证](../../tests/test_code_eval.py)。

## GP 代码评测历史

[代码评测](http://127.0.0.1:8765/#swe)右上角的「最新 Gemma」打开最近一份含 Gemma 回执的报告。GP 可只看工作台，也可选 Codex 直连。仅同题、材料摘要相同、双方已判且无辅助的轮次可算差异。工作台 Codex 不计入直连。GP 按角色调用顺序展示阶段，工具按实际事件统计，缺少计量时显示「—」。GP 保留历史归档，JP 最新快照单独维护。

Gemma 或直连在 `grade` 后自动归档。`run` 正常返回受阻或异常回执时也会归档，仅展示执行状态，不计解决率。待判分补丁继续等待独立判分。`report` 生成 Markdown 后同步归档。若命令中断，先核查已有回执。对已核实的终态，以下命令只读取本轮材料并写入历史，不调模型、不执行补丁或重判。

```powershell
uv run --locked python -m workbench.evaluation.gp_eval archive gp-002-example
```

[归档](gp_archive.py)复用 [GP 报告](gp_report.py)的回执和验收校验、文件快照、Pydantic 报告契约及 SWE 原子写入。历史导入另可识别两份固定清单摘要对应的旧题面。报告时间取已归档两侧中最后修改的终态回执时间。同一轮可补另一侧和缺失的工具统计，拒绝覆盖冲突成绩。[工具统计](gp_actions.py)复用监测台事件流，只在请求完整、调用首尾匹配且总数与阶段一致时发布分类汇总，不写命令和工具正文。[诊断字段](gp_diagnostics.py)由评测和监测接口共用。LangChain 的模型回调和 UsageMetadataCallbackHandler 提供模型调用计量，无法验证本地判分材料、工具事件配对及历史版本。

## GP-001 双模型评测

[题面](gp_case.py)与 JP-001 共用历史起点和公开文档。为答卷模型 Run 增加一个有长度限制、可缺省的字符串备注 note，需保留旧数据兼容、评分和时间校验，同时新增独立测试。GP-001 单独报告，不改变原五题和直连对比的统计口径。

在项目根目录选一个新的轮次名。模型调用须有本次评测授权，且开发配置已启用写入、标准工具与监测。本机需要已配置的 Ollama Gemma 和可用的 Codex CLI 沙箱。每侧只允许新建一次目录，异常或结果未知时停止，保留回执，禁止自动补跑。

```powershell
uv run --locked python -m workbench.evaluation.gp_eval prepare gp-001-example
uv run --locked python -m workbench.evaluation.gp_eval run gp-001-example --agent direct --execute
uv run --locked python -m workbench.evaluation.gp_eval run gp-001-example --agent gemma --execute
```

先核对 `output/tests/gp-001-example/` 各侧回执、生产补丁和测试补丁，确认生产代码可安全执行。仅对已交付且待验收的一侧运行 grade。grade 会在独立环境执行候选生产补丁，禁止直接对未核查的外来补丁运行。阻塞或失败的一侧保留缺测。两侧都有最终回执后运行 report。

```powershell
uv run --locked python -m workbench.evaluation.gp_eval grade gp-001-example --agent direct
uv run --locked python -m workbench.evaluation.gp_eval grade gp-001-example --agent gemma
uv run --locked python -m workbench.evaluation.gp_eval report gp-001-example
```

- [入口](gp_eval.py)复用 SWE 的独立快照、补丁提取与 pytest 判分。原版和[参考补丁](gp_reference.patch)先校准[隐藏用例](gp_checks.py.txt)，清单固定起点、文档、题面及判分材料。隐藏用例和参考解不进入作答副本。验收只执行生产补丁，提交的测试另存供核查。
- [请求范围](gp_scope.py)绑定完整题面、临时副本、提供方及单个请求。主对照使用 `direct` 的 [JP 直连执行器](swe_trial.py)和 `gemma` 的工作台执行器。直连只使用独立 Codex 与 SWE 计量，无工作台请求编号。额外的 `codex` 选项属于工作台 Codex，不参与本对照。工作台使用静态检索、角色回执和交付检查。分类器候选仅允许本题有执行权限的后端和测试角色。项目经理、审查员仍由编排器按阶段只读调用。Gemma 分两轮产出需求与拆分，宿主固定一项后端开发、一项依赖开发的独立测试和审查位。
- [Gemma 适配](gp_agent.py)复用 LangChain 的角色图、消息、模型调用、回调和 Pydantic 结构化输出。模型接口无法限制文件写入，宿主用[定向工具](../tools/gp_workspace.py)提供实际定义、调用方和测试样例，先接收模型编写的字段声明，再让模型设计正常、边界、失败数据与预期。宿主将它们作为字面量写入固定 pytest 函数，分别定位旧值、去空白、字段写出、JSON 回读、边界和失败场景，不纠正模型的数值或预期。工作台按原版语法树插入代码并复用公开样例构造合法答卷。拒绝时提供片段和行号。开发自检最多三份不同方案，只有明确的代码拒绝或测试失败可以继续。独立测试角色重新运行新增测试及已有回归，审查角色只读核对差异。编排层返修仍须有可归因的缺陷。Codex 沿用原生工具，双方工具可用范围不同。
- [报告](gp_report.py)从回执、计量和判分生成 report.md。直连耗时只计 `_direct`，工作台耗时只计 `run_development`，准备环境、校准和外部验收不计入。两种分词器、缓存统计和辅助工具不同，不能把单次用量之差等同于模型能力或费用差异。
- 离线回归见[校准](../../tests/test_gp_case.py)、[入口](../../tests/test_gp_eval.py)、[角色](../../tests/test_gp_agent.py)、[副本](../../tests/test_gp_workspace.py)和[报告](../../tests/test_gp_report.py)。

## GP-002 工作台评测

[GP-002](gp_case.py) 单独检验本机 Gemma 的工作台协作流程。沿用 GP-001 的历史快照、LangChain 角色与计量、沙箱、交付检查和判分。只修改临时副本中 Run.sdk_version 的长度上限，从 40 改为 64，保留最短长度、必填、去空白、类型和其他校验。轮次名绑定题号。工作台使用 Gemma，可另选同一轮的 Codex 直连作对照。

### 工程开销对照

在新的轮次目录依次执行下方命令。对照时固定材料清单、模型、辅助设置和验收。先核对交付状态、隐藏验收及各角色覆盖，再比较相同范围的响应、工具和 Token。中断轮只保留实际消耗，不参与完成任务的节约率计算。首次模型加载、机器负荷和角色输出会影响耗时，需单列首轮时间。

- [本机角色](gp_agent.py)只在意图末尾精确匹配原格式要求时移除通用契约，发送收窄后的同一契约。GP-002 经理按需求和拆分两阶段调用，开发声明和自检用例分开生成，保留独立测试与只读审查。
- [工程计量](gp_cost.py)写入 Gemma 的 `receipt.json` 中的 `engineering` 和本地 `report.md`。以完成的模型响应为单位，记录实际输入、调用墙钟耗时及此前响应输入中出现过的完整行字符数。LangChain `count_tokens_approximately` 按默认比例估算重复行，扣除空消息开销。包括必要的规则与上下文，不能当作缓存命中或可节约 Token。角色内多次调用按阶段汇总。只在请求内比较行和目录指纹、初版选材路径，持久化计数，不写指纹或正文。旧回执无此段时不补估。
- 目录检索、复核后复用次数、跨角色重复选材与工具批次分别统计。工具耗时含失败，返回字节仅计成功的文本。LangChain 的模型用量回调不提供行重复、材料版本、跨角色选择和宿主工具字节数。GP 固定副本与生产搜读权限不同，[标准工具](../tools/README.md#标准工具)须另跑 `uv run --locked pytest tests/test_tool_cache.py`。两条路径不能相互推算整题节约量。

```powershell
uv run --locked python -m workbench.evaluation.gp_eval prepare gp-002-example
uv run --locked python -m workbench.evaluation.gp_eval run gp-002-example --agent gemma --execute
```

**可选的空白断言辅助**仅供明确授权的 GP-002 Gemma 辅助轮次使用。给上方 `run` 追加 `--assist-padding`，默认关闭。Codex 编写的本地规则只修正 `padded` 输入的错误预期，去空白后合法时比较去空白后的值，越界和空串应拒绝。无额外模型调用。开发须先执行原始方案，只有沙箱明确失败且节点名匹配的断言才可修正，保留全部输入、其他断言和生产补丁，在原三次自检额度内重测。测试角色仍先自己设计方案，执行前按相同规则核对。报告分开统计两角色的辅助修正条数，辅助轮次不计算直连比率，不能计为 Gemma 独立通过。

按[双模型评测](#gp-001-双模型评测)相同规则核查两份补丁。只在工作台完整交付且人工核查通过后判分。异常或阻塞时仅生成报告并保留缺测。

```powershell
uv run --locked python -m workbench.evaluation.gp_eval grade gp-002-example --agent gemma
uv run --locked python -m workbench.evaluation.gp_eval report gp-002-example
```

- 评测命令直接调用 `run_development`，监测台按请求号显示历史、当前进度和子任务。创建副本与同步离线依赖发生在请求开始前。
- 当前版本直接替换 GP-002，保留题号和功能判分。旧轮次保留原报告，题面摘要与当前版本不同，不能混用旧清单。题面公开写入路径；项目经理和后端各自从六份初版材料的 15 种四文件组合中选一组，禁止重复或越界。分别统计所选资料是否覆盖定义、构造、回读和测试，命中文件不能证明理解了调用方。
- [Gemma 适配](gp_agent.py)让开发角色提供路径、替换前后完整声明、[测试输入和断言预期](gp_boundaries.py)。[工具](../tools/gp_workspace.py)核对单行差异、复用公开夹具并组装 pytest。覆盖检查按实际输入和预期核对普通值、五个边界、去空白和非法输入，重复与遗漏分别计数，保留模型原始选择。明确失败后，按题面反馈错误断言、原长和去空白后长度，仍由模型提交新方案。首次问题数取开发首次提案，最终问题数取最近一次自检成功的补丁。
- 测试工程师先独立设计数据，再读取实际差异。独立方案有缺口可按明确诊断补正一次，仍不合格就停止。沙箱同时执行开发用例、原回归和临时独立用例，核对实际通过数。开发测试覆盖缺陷随测试证据交给测试角色，缺陷须能指向原任务，按原编排返修后重测再审。结果未知停止。离线模拟的重复边界返修见[流程测试](../../tests/test_gp_agent.py)。
- 实际审查通过后，审查员再只读判别三组模拟声明和断言，分别考查错误上限、重复漏测及正确对照。诊断不写入补丁、不触发虚假返修。报告按请求单列角色表现与真实返修轮次，缺测不算通过。保留单轮上下文与输出限制，累计用量按实际模型响应统计，无最低消耗要求。
- 复用锁定 LangChain 的角色消息、回调、ChatOllama 及 `render_output_schema`，用 Pydantic 校验输入。加载、HTML 转换、切分和通用检索接口不能确认受限补丁和边界预期，社区包未安装。报告沿用 `read_snapshot`、`parse_unique_json`、Pydantic 和 `_write_report`，模型回调无法校验本地回执一致性。
- [独立验收](gp_limit_checks.py.txt)与[校准参考](gp_limit_reference.patch)不进入角色副本。验收、公开自检和角色回执分别核对，不能用任一项替代完整交付。

### 同题直连与诊断

需要对照时，在同一轮目录执行一次以下命令。分别核查 `direct/` 和 `gemma/` 的候选生产补丁与测试，使用同一套隐藏验收。直连同样须完成人工核查后才能运行 grade。

```powershell
uv run --locked python -m workbench.evaluation.gp_eval run gp-002-example --agent direct --execute
uv run --locked python -m workbench.evaluation.gp_eval grade gp-002-example --agent direct
uv run --locked python -m workbench.evaluation.gp_eval report gp-002-example
```

- 直连复用 SWE 计量器，有完整数据时输出 `usage.json` 和 `metrics.json`。只保留白名单阶段、工具行为和用量，禁止存储原始命令、参数及返回正文。直连目录存在时，双方均需有终态回执，不能把工作台 Codex 回执当作直连。
- 核对每轮输入、输出和缓存。缓存已含在输入内，缺测不记零。结合角色交接与相同资料的发送次数分析上下文开销，不把字符数直接换算成节省的 Token。
- 按先后顺序核对工具类型、结果、耗时和中间写入。相同工具名不足以证明重复；分开报告可复用查询、变更后重新读取、开发自检与独立测试。核对两组测试的实际边界和模拟审查判断，测试全绿不能单独证明用例覆盖充分。
