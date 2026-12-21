# 任务上下文

后端开发首轮沿用 [源码摘录](source_context.py) 的 1,800 字符上限、变动优先、脱敏和补读提示。普通及独占路径对已选长定义优先保留绑定调用、紧邻的条件以及测试调用两侧最近的可见断言。独占多主定义按 [Symbol](../retrieval/code_index.py) 的直接调用和成员绑定定位关联代码，短主定义剩余额度可补齐前面类的字段，方法仍标省略。LangChain 通用切分器无法判断绑定关系与字段边界。只使用本角色已核实的当前快照，不新增读取、跨角色正文缓存或模型调用。见[普通角色](../../tests/test_dispatch_context.py)和[多主定义](../../tests/test_primary_excerpts.py)回归。

[选材专项](../evaluation/README.md#gemma-选材专项)与实际角色输入共用 [collect_evidence](role_evidence.py) 和 [render_role_evidence](source_context.py)。专项只组装指定角色摘录，不触发工具授权、交接写入或 Codex 调用。

长关联定义没有变动焦点时，审查摘录为已绑定调用保留前一行条件，测试角色在用例中优先保留调用及前后的断言。变动焦点和可展示的调用优先，沿用原有字符上限、整行脱敏、省略区间和补读提示。复用 Python 词法过滤和符号索引，LangChain 的通用文本切分不能识别当前目标的绑定调用。见[角色摘录回归](../../tests/test_role_evidence.py)。

[独占角色选材](role_evidence.py)在既有候选内将直接基类标为 `base`，将有主定义成员调用行的普通引用标为 `member`。复用 [Python 索引](../retrieval/README.md)的静态绑定，保留候选顺序、编号、直接调用、接口与测试分类。成员调用仅是读写线索，不能证明实际执行或配置生效。角色仍须核对当前摘录和缺口。见[选材回归](../../tests/test_gemma_selection.py)。

JP-001～005 独占实验额外指定 `--force-gemma` 时，宿主在核实同文件双路候选后，即使需求已点名也调用一次 [extract_features](../models/query_features.py) 提取代码检索词。复用 LangChain 消息模板、既有调用计量和 [symbol_scores](../retrieval/code_search.py) 对原池稳定排序，空词或同分保持原顺序。检索词不能新增或删除候选、改写题面或替代宿主的点名校验。调用失败或监测中断时停止。

独占定位按 Gemma 顺序将当前代码编号。宿主沿用 [源码摘录](source_context.py) 的脱敏、省略和同版变更引用，按带行号的长度为短定义预留空间，长定义优先变动行、绑定调用及测试用例。主定义没有可展示正文时不能仅凭坐标继续。对未完整展示的编号，[补读规划](../tools/tool_plan.py)只提示按需合并独立的 `read_batch`，不引用交接旧行号或建议搜索。LangChain 消息裁剪无法判断 AST 定义是否完整或区分测试辅助函数。见[角色输入回归](../../tests/test_role_evidence.py)。

多目标复用 [文件内排序](../retrieval/search.py)和 LangChain 编号选择。冻结题面的生产路径由评测宿主传入，每个文件各自双路召回并执行一次 B。A 仍只做一次，D/E 合并各文件主定义后统一选材。通用发现规则不变。各角色的主定义在摘录前缀逐项核对，按预算预留正文，任一主项缺失时整批不登记补读权限或覆盖。通用切分器无法校验符号边界和授权范围，沿用 `_excerpt` 及 [多主定义回归](../../tests/test_primary_excerpts.py)。

在 [JP-001 独占定位实验](../evaluation/README.md#jp-001-独占定位实验)中，[角色选材](role_evidence.py)复用公开 Python 清单、SourceIndex 定义与一跳关联。[候选卡](code_map.py)按原编号标记目标的校验、反序列化、导出方法和同一符号内的 Path 读写调用。仅使用索引核对过的固定方法名，不传参数或字段值。角色提示要求精简证据时，单靠英文方法名可能漏选恢复入口。仅在索引将 `model_validate_json` 调用绑定到本轮主定义时附注“JSON 反序列化”。LangChain 模板继续隔离任务和卡片，调用归属由源码索引判断。这条线索不能证明代码实际读取了历史记录，也不强制选中该项。见[候选卡回归](../../tests/test_gemma_selection.py)。每个角色自动取得主定义，另可选零至三项关联位置和至多三项复核后的交接位置。沿用 1,800 字符上限、逐行脱敏、省略标记和同版变动去重。放不下的辅助片段保留坐标。主定义正文或整体 XML 输入无法核实时停止。

宿主用 `preferred_symbols` 解析本次角色可见的结构化交接，只信当前索引的限定名和起止行。首轮已选且关联仍在的交接位置直接复用。遗漏的关联、同一已定位文件内的其他交接符号可交给 Gemma 补选。[补选入口](code_map.py)使用交接专用提示，仅传入任务和当前允许的候选卡，空选不增加可读位置。若该文件尚无入选的关联，则同批须先选中关联，不能靠同文件符号自行取得新路径。失联的旧候选不得改作同文件候选。补选结果按限定名和源码摘要复核，跨角色不缓存正文。LangChain 负责消息和预算，宿主负责当前副本与可见范围，模型只从安全符号卡选编号。

[工作台目录](../README.md) · [上下文存储与追溯](#上下文存储与追溯)

[项目资料](project_context.py)按任务与角色选择文档，在[工作台范围内](workbench_docs.py)核对来源和版本。[源码上下文](source_context.py)整合授权的定位结果与补查提示。调用前由[上下文压缩](context_compression.py)核对输入预算。

开发入口章节沿用整章摘要匹配，工作台角色向主 Codex 返回错误，不自行执行桌面采集。章节不匹配时保留原文。见[角色规则回归](../../tests/test_workbench_docs.py)。

复用前核对当前文件版本和角色权限。过期位置须重新定位，任务资料不得保存在进程共享实例中。

当原任务明确要求核对或允许更新相关目录 README.md，且点名的 Python 定义已通过本轮快照复核并指向同一个目录时，[首轮代码快照](source_context.py)可在原 1800 字符预算内附最多 128 字符的模块路径和二级标题。每个角色从 Git 已跟踪的可读清单重新核对，交接字段不能指定要打开的文档。标题只作线索，可能省略，不表示已读正文。没有足够空间、文档不可用或范围不明时，保留原代码线索和必要的资料核查。

复用 [read_text](../tools/tool_scope.py) 的文件、链接和敏感信息检查，以及[章节选择器](../tools/source_tools.py)的围栏和标题规则，排除重名与不适合直接选读的标题。LangChain 的 MarkdownHeaderTextSplitter 不能保证与工具完整标题匹配及歧义判定一致。见[跨角色变更和限域回归](../../tests/test_code_search.py)。

逐行摘要只在首次记录可用开发基线或与已有基线比较时计算。重复开发、超出基线数量限制或缺少可比较基线时，依然执行原文件复核。

普通工作台按 [D、E、F 的选择](../tools/README.md#普通工作台的角色选材)使用 Gemma 时，[首轮代码快照](source_context.py)在已有变动证据之外采用本角色的主定义、交接补选和关联选择。未选项不再由静态排序补回。仅从已核实的 Python 定义摘录，前端及推断出的路由只展示已索引坐标。沿用 1800 字符预算、原文补读和独立验证。见[最终输入回归](../../tests/test_development.py)。

静态策略开发阶段的[预检索](../tools/retrieval_scope.py)从同文件的一跳依赖中优先选直接调用。三个主要片段已占满且没有用例时，仅从当前索引匹配的公开测试中选一个直接调用目标且带有断言线索的用例。主要片段不为它预留额度。剩余额度足够且能完整展示时才附上。沿用 AST 绑定及词法过滤，LangChain 的 PythonCodeTextSplitter 无法核对实际调用关系或判定经过滤的用例是否完整。见[选段与省略回归](../../tests/test_dispatch_context.py)。

宿主先按项目经理分派筛选并重编号材料位置。开发、修复、测试和审查以本轮收到的位置为准，在已核准的首轮候选中按路径和限定名优先展示对应定义，保留直接点名与变动线索。位置不会触发新的文件读取或新增授权。沿用 [CodeLocation 解析与补查规划](../tools/tool_plan.py)，错位的行号不覆盖当前快照。见[分派上下文测试](../../tests/test_dispatch_context.py)。

项目经理看目标和影响范围，开发看实现、依赖和调用方，测试优先看变化位置及用例，审查优先看变化位置、接口及调用方。测试和审查阶段复用同一调度下的开发前行摘要，用标准库 `difflib.SequenceMatcher` 对齐同一副本、同一限定名的 Python 定义，最多标出两处新旧起行和行数。LangChain 消息和切分器无法判断两个快照之间的行变化。缺少可比快照、定义被删除或改名时不推断差异。角色仍须独立核实实际 Git 差异和未跟踪测试。

独立测试和审查额外使用[首轮变更选材](source_context.py)。[宿主](../models/role_reads.py)只传当前请求的开发或返修凭据。变更要求已签收、核对过差异且没有失败。前端无 pytest 操作，不要求它提供 Python 用例数。后端的独立实测要求照常执行。沿用[预检索](../tools/retrieval_scope.py)的题面与副本绑定、原话范围限制和公开源码规则。普通请求点名本轮已核实的变更测试时，用当前工具清单复核该路径，其他点名源码仍查已跟踪清单。模型交接及测试目标清单不能触发读取。静态预检索仍只索引已跟踪源码。

每个角色最多选取四项。测试优先看变更用例，审查优先看实现，两类都存在时各保留一项。按凭据中的 Git 差异区间选段，多个开发项的区间冲突时不用旧行号。没有可靠区间的实现交给角色核实，已确认的变更测试可按文件读取，包含新增的未跟踪测试。行号只作线索，仍须对照当前差异。复用 [read_batch](../tools/source_tools.py) 核实当前权限、文件身份、快照和分段预算。批次材料另计入本轮私有输入总预算。LangChain 的 `BaseRetriever` 和 `RunnableParallel` 无法验证开发凭据归属和 Git 状态。见[变更选材回归](../../tests/test_dispatch_context.py)。

[首轮代码快照](source_context.py)把点名位置与本轮预检索的 Python 实现、调用方和测试合并。变动线索优先，按同一文件的行区间去重。长调用方和测试尽量保留目标标识符所在行，省略区间显式标记。仅完整展示的定义可免于重复提示。复用现有 Python 词法过滤、凭据遮盖和 LangChain 消息预算。通用切分器无法判断完整定义是否已覆盖。片段和坐标共用 1800 字符，不进入日志、交接、共享前缀或历史摘要。见[首轮回归](../tests/test_retriever.py)。

[预检索坐标](../tools/retrieval_scope.py)与当前片段的路径、限定名和起止行全部匹配时，原坐标连同关系和接口提示移到片段标题。无法展示正文时保留坐标。项目经理的首个目标和需求分析时经 AST 绑定的直接业务调用方，仅在预留后续候选额度且整段可展示时，单段上限可从 300 字放宽到 560 字。成员操作、普通引用和测试用例不因调用关系获得额外额度。复用检索的 `Match` 与 `Symbol.call_lines`，LangChain 的 `BaseRetriever` 和 `PythonCodeTextSplitter` 无法核实调用绑定、行区间与角色预算。见[交接回归](../../tests/test_dispatch_context.py)。

需求分析、前后端开发与返修时，安全短定义中的普通空行保留行号，连同标题、正文一起计入预算。含字符串、注释、长数值、敏感行或无法完整放入的片段，仍按原规则省略，保留必要补查提示。独立测试和审查继续按本轮代码单独核查。见[角色隔离和过滤回归](../../tests/test_source_context.py)。

项目经理需求分析时，首要类无法完整展示，可用其他候选和提示分配后的余额补齐类开头的连续注解字段。只在保留原有全部非空代码行且能补充新代码行时采用。沿用 [AST 字段边界](../retrieval/code_index.py)、词法过滤和首目标额度。保留后续省略行号，不能把类或方法计为已完整核实。见[字段选材回归](../../tests/test_dispatch_context.py)。

审查时优先保留正文变动、直接调用方及读写目标的成员调用，纯移位只更新坐标。长函数按变动行、[静态索引](../retrieval/code_index.py)中的首次直接调用、成员调用、标识符依次选择窗口，避免类型标注占满片段。后续有直接或成员调用时在原总预算内多预留 160 字符。已展示但不完整且超过 40 行的定义，在本轮位置清单内且有可靠变动或调用行时，可提示聚焦其前 3 行至后 10 行，范围不超出定义。仍由工具重新核验权限。复用 `tokenize`、凭据过滤和 LangChain 消息预算，`PythonCodeTextSplitter` 不提供别名绑定与原始行号。见[长函数补查](../../tests/test_source_context.py)与[测试辅助函数回归](../../tests/test_dispatch_context.py)。

工作台架构固定为 [workbench/ARCHITECTURE.md](../ARCHITECTURE.md)。缺失时按该路径提示。规则和测试说明只精简与当前核对值完全匹配的章节。其余章节保留原文，含未隔离的专用内容时拒绝加载。

默认测试资料中，开发角色、路由与上下文预算一章沿用[按整章摘要核验](workbench_docs.py)的机制，
保留检查命令、覆盖范围与模拟限制。LangChain 分段器不能验证章节版本。直接点名章节或测试说明、
章节内容变化时保留原文。见[版本及换行回归](../../tests/test_workbench_docs.py)。

只有已核实版本、单一题库模块且无跨主题要求时，才从监测台测试说明选取题库段落，并在单独的质量验收表内保留通用保护 Q06、Q08 和 Q10 起的完整行。复用[章节检索与主题判定](../retrieval/project_ranking.py)，无法确认时保留原有选材。见[范围与版本回归](../../tests/test_project_context.py)。

需求分析、开发与返修时，已展示的类若因字符串过滤而省略配置行，可在原片段额度内补充 `model_config = ConfigDict(...)` 的 `strict` 布尔字面量和行号。仅处理单次直接声明，跳过动态、展开、重复或敏感内容。保留省略标记，不推断继承或运行时效果。复用词法过滤和标准库 AST，LangChain 的 PythonCodeTextSplitter 无法核对赋值与字面量。见[源码摘录回归](../../tests/test_source_context.py)。

## 评测前的代码梳理

仅在[工作台预热评测](../evaluation/README.md#工作台分叉)显式指定 `--code-map` 时，[代码梳理](code_map.py)把公开题面和最多 16 个已核准的 Python 片段交给独立只读 Codex。复用首轮脱敏、LangChain `ChatPromptTemplate`、XML 消息和含结构化输出契约的预算检查。梳理只返回规划、开发、测试和审查各自的候选编号，越界、重复、空选、超预算或调用未确认时停止。角色依旧独立核实，不沿用模型的执行结论。

LangChain 的提示缓存不管理角色权限和源码变化。[工具宿主](../tools/retrieval_scope.py)只在本次评测内保留位置优先级和文件摘要。每个角色从当前复核的快照取证，沿用 1800 字符上限，变动与点名线索优先。见[缓存回归](../../tests/test_code_map.py)。

## 上下文存储与追溯

可信 Python 宿主从 [context_store.py](context_store.py) 导入 `ContextStore(session_id=...)`。宿主负责核实会话标识、筛选允许留存的消息、判断预算和确认调用结果。没有可信标识时不关联历史。会话编号及调用编号为 1–128 位英文或数字开头的标识，可含 `_`、`.`、`:` 和 `-`。请求编号沿用任务库的 32 位小写十六进制格式。仅凭历史或摘要不授予任何权限。

| 接口 | 写入或查询语义 |
| --- | --- |
| `save_messages(messages)`、`list_messages()` | 按顺序整批追加 `ContextMessage(request_id=..., role=..., content=...)`，只允许 user 和 assistant。保留空白和长原文，不改变对话输入中四条历史、每条 4096 字的限制。消息和摘要默认在构造时生成独立编号 |
| `save_summary(summary, message_ids=...)` | `ContextSummary` 包含生成请求、`summary_id`、连续递增的 `version`、`content`、`model`、输入估算 `tokens_before` 和 `tokens_after`。首次从 1 开始。直接来源和正文一起提交。再次压缩时用 `parent_summary_id` 指明实际使用的一个父摘要，可同时引用新原文 |
| `get_summary(summary_id)`、`messages_for_summary(summary_id)` | 前者省略编号时取本会话最新版本。后者沿父级回查去重原文，按写入顺序返回。传入 `include_parents=False` 可只查本版直接原文 |
| `summaries_for_message(message_id)` | 按版本返回直接引用这条消息的摘要及其后继版本 |
| `record_usage(usage, summary_ids=...)` | 仅在确认调用确实使用这些摘要时整批写入。每次调用由宿主分配唯一 `call_id`，`ContextUsage` 另含 `request_id`、`role`、`phase`。分类使用 `classifier/intent`，摘要调用可用 `summarizer/summary`，开发角色沿用 `Role` 和本次调用阶段，无阶段时填 `role`。生成摘要、建立父级关系、准备调用和结果未知均不会自动写入使用记录 |
| `get_context_session_id(request_id)`、`usages_for_request(request_id)` | 模块函数仅查已绑定的会话编号，实例方法在该会话中列出请求内各次已记录的调用。普通讨论允许没有任务快照 |
| `summaries_for_call(call_id)`、`usages_for_summary(summary_id)` | 分别查本次调用直接使用的摘要和指定摘要的全部实际调用。查到子摘要不会把父摘要算作本次直接使用 |

除会话编号查询外，查询均限定当前会话。单项未找到返回 `None`，集合无匹配返回空元组。无效数据抛 `ValueError`，版本竞争、重复编号、跨会话或缺失引用抛 `TaskConflictError`。数据库故障或无法确认提交时抛 `TaskPersistenceError`，调用方应停止并按原编号核实，禁止自动重发。存储层不调用模型、不写日志，异常由开发入口统一脱敏记录。

复用 [任务库](../workflow/task_store.py)的工作区路径、共享连接和互斥锁。首次访问上下文时用[建表脚本](context-schema.sql)将原库 `user_version` 从 0 升至 1，不改 `tasks` 表、快照和任务版本。SQLite 复合外键限制同一会话内的来源与调用，写事务用 `BEGIN IMMEDIATE` 串行核对版本。原文和摘要以明文保留在同一个受控开发库，不进入业务库、普通监测接口或共享服务实例。

锁定的 LangChain 1.7.0 `SummarizationMiddleware.before_model` 返回消息更新，无法证明后续调用采用了摘要。langchain-core 1.9.5 的 `BaseChatMessageHistory.add_messages` 和 `BaseStore.mset` 未提供来源关系、按调用回查和事务版本检查。`message_to_dict` 还会序列化额外模型元数据。沿用 Pydantic 严格白名单和标准库 SQLite 补齐这些约束。未安装或锁定 `langchain-community`、`langgraph-checkpoint-sqlite`。存储契约和中断场景见[离线测试](../../tests/test_context_store.py)。

## 调用前上下文压缩

[context_compression.py](context_compression.py) 的 `prepare_context(messages, *, instructions, settings, request_id, model, model_name, output_schema="")` 供开发模型适配器组装单次输入。传入动态系统消息、项目资料、历史、任务材料和本轮原话，`instructions` 包括实际的 CLI 前缀和换行，`output_schema` 为另行发送的序列化回执契约。传入统一[开发配置](../../backend/config/README.md#开发专用-codex)的 `context` 快照和宿主核实的请求编号。

- `PreparedContext.prompt` 是可直接发送的 XML 消息和前缀，`tokens` 还计入回执契约。`estimate_tokens` 复用 langchain-core 1.9.5 的 `count_tokens_approximately`，以中文为主的输入按每字符约一个 Token 估算，包括 XML 转义和单条输入开销。估算不包含供应商隐式提示，不能代替实际用量。关闭时保持原输入，不查库、不调用摘要模型。开启后，普通策略仅在超预算时压缩，[强制 Gemma 选材](../models/material_selection.py)在有可信历史时也压缩预算内输入。
- 触发后按本次请求已绑定的可信会话核对原文。仅压缩系统消息后、首条无来源材料前的连续历史，核对消息编号、角色和内容。当前原话、澄清、规则、任务和验收材料、权限前缀及回执契约均保留。历史摘要放入标明仅作参考的助手消息，沿用 `get_buffer_string(format="xml")` 转义。权限仍由宿主独立判定。
- 仅当最新版本全部来源与本轮历史前缀一致且正文仍符合上限时复用。`messages_for_summary` 按写入顺序返回来源，压缩模块按请求开始顺序聚合问答，再逐条核对原文编号，避免并发答复逆序导致重复生成。原输入超预算后，复用结果达到或低于目标才直接返回，仍高于目标时连同父摘要继续压缩，优先保留最近原文。若必保内容和摘要标识已占满目标，则以预算为限。缺少可信会话、无可压缩原文或空间不足时明确停止。
- `model` 须为宿主允许的只读、无工具、无重试、`cache=False` 的专用聊天模型，`model_name` 为宿主提供的生成模型标识。摘要模型接收 `ChatPromptTemplate` 与 `MessagesPlaceholder` 生成的消息，按这些消息直接序列化的 XML 计算其预算。适配器不能额外拼入分类或角色指令，也不能递归压缩。沿用外层开发请求的本地追踪和 LangChain 回调，摘要链显式清除执行角色，阶段为 `summary`。摘要仅接受非空纯文本，拒绝工具调用和超出上限的输出。
- 每版正文和直接来源由 `ContextStore.save_summary` 一起提交，再次压缩标记实际输入的父摘要。仅携带父摘要的首段收到非空纯文本答复后，先用 `ContextStore.record_usage` 登记 `summarizer/summary` 调用，再校验子摘要长度。超限时保留这次使用记录并停止，不保存子版本。空答复或结果未知不登记。`PreparedContext.summary_id` 仅标识待发送的摘要，分类或角色的使用记录仍应由适配器在实际调用得到确认后写入。禁止把准备结果计为已使用。只记录固定的 `context.summarized` 保存事件，不记录正文。
- `ContextCompressionError` 表示预算、原文核对或模型结果不满足要求。`ContextPersistenceError` 表示存储失败或版本冲突。两者都要求停止后续调用，按原编号核对已保存的版本和使用记录。禁止丢弃原文、改发未压缩输入或自动重跑。

复用 LangChain 1.7.0 的 `SummarizationMiddleware.before_model` 选择历史前缀。中间件默认按大于等于触发，默认模型调用带重试和溢出裁剪。原输入由 `DevelopmentContextSettings.should_summarize` 判断是否超预算。中间件使用当前阈值加一，初次为预算，复用后目标可达时改为目标。沿用完整输入计数器和自定义函数 `summarizer`，关闭 `trim_tokens_to_summarize`。中间件只接触已核实的历史及末条用户消息副本，必保材料单独计入。项目按助手参考消息组装结果，避免把默认的用户摘要消息当作本轮原话。

长历史通过 `trim_messages(strategy="first")` 分批，每批保留后续未处理的原文。中间版本的压缩后估算值可能仍超预算，只作为下一批的来源。单条过长时用 langchain-text-splitters 1.2.0 的 `RecursiveCharacterTextSplitter` 按转义长度切分，不重叠、不去空白，回拼核对原文。分段共享一份摘要上限，全部通过后才保存该原文的合并摘要。这里处理已有消息，不加载 HTML、不检索文档、不接入其他供应商。未安装或锁定 `langchain-community`。验证见[压缩测试](../../tests/test_context_compression.py)。

### 最终输入与摘要使用记录

[CodexChatModel](../models/codex_model.py) 在分类和每个角色的动态系统消息、项目资料和阶段指令都就绪后调用 `prepare_context`。启用时，用实际发往标准输入的文本加上写入 `--output-schema` 的同一份 JSON 再估算一次。摘要调用也复核完整 XML。超出预算即停止，不截断或改发原文。等于预算时允许调用。返回消息的 `response_metadata["estimated_input_tokens"]` 只表示宿主可见输入的估算值，不含 CLI 或供应商隐式附加的内容。实际用量仍取自 `turn.completed`。关闭时保持原有提示、契约和调用次数。

摘要使用独立的无缓存、无角色实例。只接受 `summary` 阶段且无执行授权的调用。摘要输入只含摘要模板和已核实的来源。发送各批及使用摘要的目标调用前重新核对取消和监测状态。

普通策略按 `development.context.summary_provider` 选择 Codex CLI 或 [本机摘要模型](../models/local_summary.py)。不会改变桌面 Codex 自身的对话压缩机制。

工作台勾选 I 且开启上下文压缩时，即使配置值为 `codex`，也只允许摘要映射指向的本机 Gemma。复用 [open_gemma_client 与 invoke_gemma](../models/gemma_client.py) 核实回环地址、模型、结束原因和用量。无可核实历史时，预算内保持原输入，超预算停止。模型配置不符、摘要失败或结果未知时停止，不切换到 Codex。短历史加上摘要标识可能反而变长。

在允许[本机采集](../capture/decisions.py)的请求中，I 按实际分段保存历史原文、版本编号、送模 XML 消息和实际答复原文。通过模型、正文和分段上限校验后另记接受的摘要。整版复用单列 `called=false` 和 `reused`，无历史记 `no_history`，无法绑定会话记 `scope`。复用时记录已存摘要，不重复生成调用消息。

LangChain 中间件和回调无法核实最终选用版本及下游使用记录。复用 `PreparedContext` 对应的版本和 `ContextStore.record_usage`，最终版装入 XML 后各段记 `prepared`，首段附原输入及压缩后含契约的估算 Token，均在选配源码材料前计算。父版用于生成下一版或最终版供分类、角色使用，均须使用记录写入成功后才记 `applied`。它只证明该调用取得确认答复，任务验收和执行结果须另查。见[分段、复用及失败回归](../../tests/test_capture_history.py)。

强制策略为 `SummarizationMiddleware` 设置 `trigger=("messages", 2)` 和 `keep=("messages", 1)`，由它选中全部已核实历史，保留最后一条用户消息。复用前由宿主逐版核对模型与来源。整段历史已覆盖时复用合格版本，新增历史与父摘要合并压缩。父链中出现不同模型时从可信原文重建。LangChain 中间件不核对持久化来源和模型谱系。见[离线回归](../../tests/test_local_summary.py)。

[历史评测](../evaluation/history_eval.py)的 `evaluate_history()` 仅供获准后显式调用。使用独立进程、临时任务库及日志，以虚构问答实际调用本机摘要，核对任务编号、只读限制、数量和字段关键词，检查来源与当前原话，比较前后 XML 估算量。通过 `get_usage_metadata_callback` 另列模型上报用量。关键词命中不证明语义完全正确。评测不发送下游 Codex 请求，无法证明整题收益。

- [配置入口](../../backend/config/README.md)的 `get_assist_llm("summary")` 与网页摘要共用本机选型。开发流程独立复用 [create_ollama](../../backend/llm/ollama_client.py) 创建的 LangChain 客户端，关闭思考、云追踪、代理和缓存，最后一次使用后释放。业务 `open_llm` 会写业务日志，开发侧因此直接调用官方聊天模型，模型耗时沿用开发链回调。历史以转义后的 XML 作为一条用户消息，禁止工具和执行。
- 生成前按本机窗口的六分之一限制输出和单版摘要，另留 256 个 Token 给聊天模板。输入按剩余窗口和开发预算的较小值限制 XML 的 UTF-8 字节数，使用同一套分批、拆分和原文回拼校验。该保守估算无法证明服务端实际容量。窗口不足、回执模型不符、结束原因不为 `stop` 或调用状态未知时停止，不自动改用 Codex 或重发。见[本机摘要模拟测试](../../tests/test_local_summary.py)。
- 选择 `codex` 时，沿用 CLI 只读沙箱和超时，禁用 shell、应用、多 Agent、网页搜索，传入空 MCP 配置及 `project_doc_max_bytes=0`。生成新摘要时优先采用 `development.intent_model`。为空时使用标准库 `tomllib` 读取 `CODEX_HOME`（默认 `~/.codex`）下的 `config.toml`，优先取选中配置组的 `model`，其次取顶层 `model`。按既有 Pydantic 模型名约束校验，同次生成各段显式传入同一个 `--model`。无法核实时停止生成，不影响预算内调用或已有合格摘要的复用。
- LangChain 的模型回调无法获知 CLI 默认选择。适配器用 `AIMessage.response_metadata["model_name"]` 返回传入 CLI 的标识，压缩模块核对各段的一致性后入库。该标识只证明请求的模型名，无法证明服务端内部版本。
- 收到执行或审查答复后，如果使用记录写入失败，[路由器](../workflow/intent/intent_router.py)仍按该阶段契约验证回执。有效回执保存在原任务的 `interrupted_report`，仅供核查，任务不推进，不自动重试。无效回执不保存正文。摘要已返回、目标尚未发送时发现取消，按原任务版本结束取消。调用超时等结果未知时保留待核实状态。

- 仅在 CLI 正常退出、未报告 `turn.failed` 且读到本次独立结果文件中的非空答复后，才用 `ContextStore.record_usage` 关联本次选用的 `summary_id`。直接复用 langchain-core 1.9.5 的 `CallbackManagerForLLMRun.run_id` 作为调用编号，无回调管理器时才生成 UUID。多次调用同一版本各记一次，可用[双向查询](#上下文存储与追溯)核对。调用有答复不代表结构化回执合格、执行成功或任务已交付。
- LangChain 生命周期回调继续统计运行耗时。回调无法独立确认 CLI 失败事件、答复文件和所用版本，因此在适配器确认答复后登记。未发送、调用失败、超时、丢失答复或空答复均不登记。写入无法确认时停止，可能已有工作区改动，须按原编号核实，禁止自动重试。开发日志及监测事件只展示固定的摘要保存提示，不提供摘要正文或来源。
- 预算或来源不满足要求时，[路由器](../workflow/intent/README.md#结果与边界)返回 `error` 和固定原因。验证见[模拟 CLI 测试](../../tests/test_development.py)，包含契约使输入恰好达到预算及超出 1 个估算 Token、只读摘要、取消、异常停机及多阶段追溯。

[角色选材](context_compression.py)先保留任务、规则、历史和输出契约。复用 LangChain 的 get_buffer_string、count_tokens_approximately 按 XML 转义后的完整输入计量。优先容纳整批本轮变动，再按剩余额度检索定位，超限仅放弃可选材料。普通策略压缩后不预读。强制 Gemma 选材时以 `PreparedContext.messages` 中压缩后的消息重新核对 XML 和预算，再加入当前证据，不恢复被压缩的历史。独占定位要求的源码证据装不下时停止。

独测和审查在变动原文能完整送达时，才允许[源码摘录](source_context.py)引用同一消息内的变动段号。路径、文件快照、行号和正文均相同且引用更短时合并连续行。保留标题、独有行和缺口，不扩大核实范围。LangChain 的消息裁剪无法核实源码版本和回执段号，复用[沙箱分段](../models/role_reads.py)和[已核对的行区间](../tools/source_tools.py)。整批超限、截断、脱敏、读取失败或版本不符时不去重。见[回退与跨角色回归](../../tests/test_role_reads.py)。
