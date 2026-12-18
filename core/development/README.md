# 开发专用 Codex CLI

本机监测台从任务快照读取原意图摘要和角色回执。没有快照的只读请求由 [request_summaries.py](request_summaries.py) 复用任务库连接单独保留最近 4000 条非空路由摘要。沿用 LangChain 返回的结构化摘要，不再生成或改写，无需加载网页、切分或检索文档。写入异常只记固定告警，不影响执行状态。原文不进入事件日志或导出。

自建 [SWE 评测](../monitor/README.md#自建-swe-代码评测)复用本机 CLI、LangChain 角色和执行监测。仅在上下文内将工作目录绑定到宿主新建的临时副本。评测标记随任务保存，常规恢复、Web 确认及正式交付均不可使用该任务。仅当 Codex 已核实副本读取受限，且原任务仍在拆分前等待澄清时，才可对同一题、同组的 run 命令附加 `--resume-access 请求编号 版本`。按原记录核验、重建副本、补充只读信息，继续时仍须显式授权。不改变日常自动分派配置。

本目录把本机已登录的 Codex CLI 接入 [LangChain 意图路由](../intent/README.md)和[开发角色](../roles/README.md)。开发入口仅供可信开发者在本地仓库使用，不向 Web 用户、招聘平台或业务模型开放。

本机[答题评测](../monitor/README.md#codex-评审)经确认可调用[只读裁判](codex_judge.py)。复用模型适配器的配置解析、可执行文件检查、子进程环境及事件流。裁判无需开发角色、项目资料或续接会话，故在空临时目录独立运行，显式固定模型并忽略用户配置。设置只读沙箱，关闭 shell 工具、搜索、应用、MCP、钩子、多 Agent、记忆、插件、浏览器、电脑操作和图像生成。材料只走标准输入，输出受 JSON Schema 约束。出现工具事件、超时、失败或缺少完成回执均停止，不自动重发。

## 项目规则去重

开发入口固定使用[工作台资料范围](../roles/README.md#工作台资料隔离)。历史快照中的通用安全表述由同一规则在加载和发送前复核时转换，保留权限、隐私和对外操作限制。首轮分段沿用 LangChain 系统消息元数据和阶段配置，按加载时边界计数，不从文本标题猜测来源。见[离线计量](../monitor/README.md#自建-swe-代码评测)。

常规角色和 SWE 工作台角色都由 [LangChain 动态系统消息](../roles/README.md)提供根规则。[模型适配器](codex_model.py)在完成输入预算计算后核对最终 XML 和根规则边界，以 CLI 工作目录为准，用 `load_project_context` 仅读回 `AGENTS.md`，按原资料范围重建后逐字比对。只有已核对的完整章节可以使用工作台角色版。第二次本地读取用于发现准备输入期间发生的变化，不检索其他文档，也不将复核内容再发给模型。

只有工作目录带 Git 根标记、没有 `AGENTS.override.md` 且重建的根规则与输入相符时，才对本次角色进程设置 `project_doc_max_bytes=0`，避免 CLI 自动追加同一份项目规则。无法核实时保留原来的 CLI 配置。初次加载失败或 SWE 分段无效仍停止。全局规则继续由 CLI 加载，不改用户配置、工具权限、消息预算和会话复用条件。直连评测不经过此分支，分类和摘要继续按原隔离策略执行。

Windows 角色共用的只读工具说明置于根规则前。写入、独立测试、修复和审查约束仍随各自阶段下发。公共前缀不含任务、权限授予或回执，跨角色不共享线程。不同的沙箱、结构化输出和 CLI 隐式输入可能影响实际缓存，首响命中只看各次调用的实测计数。

本机 codex-cli 0.178.0-alpha.5 在隔离目录、模拟 Responses 服务和虚构输入下为不同临时线程发送不同的 `prompt_cache_key`，各自等于本线程编号。`app-server generate-json-schema --experimental` 的线程及轮次启动参数未提供此字段，严格配置也不接受同名顶层选项。此现象不能证明服务端一定不会跨线程命中。不改写请求、不共用角色线程，也不把提示字符相同当作缓存证据。

工作台分类与摘要只收文本，不加载看图和独立休眠工具。SWE 工作台角色也不加载独立休眠工具，保留运行中命令的等待与回收。常规开发角色和 SWE 直连保留原生工具。以上调整只在[角色适配器](codex_model.py)的子进程参数中生效，不改全局设置、默认指令或项目权限。见[入口测试](../../tests/test_development.py)。

CLI 和意图识别复用[紧凑契约](../intent/output_schema.py)，以 Pydantic 的 `GenerateJsonSchema.field_title_should_be_set` 跳过自动字段标题，省略与 `$defs` 键重复的定义标题，保留根契约标识。预算、分段计量与 CLI 共用同一份紧凑 UTF-8 JSON。LangChain 的 `convert_to_openai_function` 会展开引用并转换为工具定义，无法原样保留此处的 `$defs` 和模型描述。六种契约均由[开发入口测试](../../tests/test_development.py)逐字段核对，保留真正的 `title` 字段、别名、必填项及校验规则。

工作台子进程通过 `--enable compress_skill_paths` 缩短技能清单的重复目录。保留技能、全局指令、原生工具和角色隔离，直连评测不变。[App Server 适配器](swe_driver.py)仅转发这一项启用参数。LangChain 消息层无法调整 CLI 附加的清单。该选项在本机 codex-cli 0.178.0-alpha.5 仍为开发中功能，升级前需核对。可在空目录以虚构输入对照 `codex debug prompt-input` 的技能段长度，不保存原文。该命令不包含实际角色调用的所有动态内容，字符变化不能直接换算 Token。标准工具的首轮独立只读调用共同发出，等待结果后再判断缺口，工具返回仅压缩 JSON 分隔空白。见[参数边界](../../tests/test_swe_driver.py)。

复用 `dynamic_prompt` 生成的 `SystemMessage`、已有字符边界及 `get_buffer_string(format="xml")`。LangChain 的加载、检索与回调接口不能控制子进程附加的项目文档。见[命令和边界测试](../../tests/test_development.py)。本机 CLI 的实际注入行为可用隔离的临时用户目录和本地模拟服务对照验证，不能从宿主提示词长度推算实际 Token 降幅。

## 标准工具

对未指定路径且没有范围限制的代码任务，[首轮资料](source_context.py)在已监测、已启用标准工具、未使用摘要的工作台角色调用中尝试[预检索](retrieval_scope.py)。各角色原本均可使用受限搜读工具。宿主在可读清单中只取普通已跟踪的工作台 Python 文件和公开测试，收窄范围后向[检索模块](../../workbench/retrieval/README.md)提供快照。只把坐标和缺口放入已有的 1800 字符预算，失败时由本角色按权限补查。显式路径仍按原流程处理。LangChain 的消息组装不核验 Git 文件身份，因此沿用工具清单和文件快照。见[集成测试](../../workbench/tests/test_retriever.py)。

[开发配置](../../backend/config/README.md)启用后，普通工作台和 SWE 工作台由[适配器](codex_model.py)在同一次角色调用中使用 [App Server](swe_driver.py)。在本机 codex-cli 0.178.0-alpha.5 验证了实验协议 `thread/start.dynamicTools`，用 `jobpilot` 命名空间接收 `item/tool/call`。不部署 MCP 服务，不改全局配置。普通工作台保留模型配置和默认推理强度，SWE 仍核验指定模型与 low。旧配置可回到原 CLI 方式。协议、监测或回执不匹配即停止，不自动重发。

标准工具共 19 项。每个角色只注册下列子集，调用也按这份名单校验。共同的五项为 `search_files`、`search_code`、`inspect_code`、`read_batch`、`git_status`。差异检查指 `git_diff`、`check_diff`。Python 验证指 `run_tests`、`run_lint`、`type_check`、`verify_python`，仅在有执行权限时提供。

| 角色 | 共同工具以外的能力 | 最多项数 |
|---|---|---|
| 项目经理 | `find_symbol` | 6 |
| 后端开发 | 差异检查、Python 验证、`find_references` | 12 |
| 前端开发 | 差异检查、`check_path` | 8 |
| 测试工程师 | 差异检查、Python 验证 | 11 |
| 代码审查 | 差异检查、`find_references` | 8 |

[工具注册](agent_tools.py)先过滤角色及写权限，再把共同五项放在前面。其余已授权工具使用 `deferLoading=true`，模型可以通过 Code Mode 的 `ALL_TOOLS` 发现并在同次调用中使用。保留工具定义、参数校验、监测和独立验证。LangChain 的 StructuredTool 负责执行，无法指定 CLI 如何呈现动态工具。[注册测试](../../tests/test_agent_tools.py)核对五个角色的共同定义与专属名单，[协议测试](../../tests/test_swe_driver.py)核对延后呈现的验证工具仍须经过原授权与回执检查。

本机 codex-cli 0.178.0-alpha.5 的离线对照使用空临时配置、虚构输入和本机模拟 Responses 服务。仅调整注册顺序时，CLI 在工具说明中按名称重新排序。延后呈现专属定义后，五个角色请求的首项工具定义相同。逐角色模拟一次专属调用并核对返回、工具名单及原协议编号。升级后可用 `app-server generate-json-schema --experimental` 检查 `DynamicToolNamespaceTool` 是否仍支持此字段，并复测。只比较内存中的工具及消息内容，不持久化原始请求。输入长度和公共前缀均不代表实际缓存命中，复测看同题 `cache_calls` 的首响输入与命中、后续轮数和最终判分。

### 固定组合与复用边界

- `search_files(pattern=["*.py","README.md"])` 一次遍历清单，按原清单顺序给出并集。最多 8 项。多词正文检索、已知位置的组合读取及状态与差异的查询方式见下文。同一批只读调用内，程序识别需要工作区状态的 Git 操作，只复用一次成功的可见改动清单，状态和差异仍分别出具回执。切换批次即重新获取。
- 已授权且需要全部四项时选 `verify_python(path=["core/example.py"],tests=["tests/test_example.py"])`。两组各限 1 至 8 项。首步在只读沙箱核准两组目标并做全局 `check_diff`，随后宿主固定按 `run_lint`、`type_check`、`run_tests` 逐项使用独立验证沙箱。每步前后检查监测与时限。返回已完成、首项失败和未执行项，监测中断立即停止。只需部分时使用单项。每个角色须独立验证，禁止由其他角色的结果代替。组合验证是一个工具请求，子检查仍有各自的成本。
- 同一调度内，授权后的字面量并集查询按词去重，兼容单值与单项数组。文件名查询按原匹配规则统一大小写和斜杠。保留参数校验、读取项顺序、首错顺序、符号检索限制和路径复核。跨角色只复用经当前只读沙箱重新核实的脱敏结果，接收方仍得到完整回执。不同角色的决策、状态与验证结论不共享。详见[跨角色复验](../../tests/test_tool_cache.py)。
- [回执契约](tool_reply.py)按原始字节和嵌套正文分层校验，禁止重复键、多余字段、矛盾状态、无效退出码或错误复用。任一项失效整批标记内部错误，不写缓存，不拆分重发。复用标准库 JSON、Pydantic 严格校验和已有工具错误码。LangChain StructuredTool 校验调用参数，JsonOutputParser 容忍不完整 JSON，无法直接校验两层沙箱回执。见[回执边界](../../tests/test_tool_reply.py)及[固定检查](../../tests/test_check_tools.py)。
- 复用已有工具注册和 LangChain StructuredTool.invoke。Runnable.batch 的默认并发不满足分步隔离及失败即停。BaseCache 的提示词和模型键无法替代可读清单、文件摘要和请求作用域。组合规则无需另调模型，不增加依赖。

### 并行和失败处置

- [只读沙箱](agent_tools.py)将同批 Git 状态、差异和空白检查归为一组，其他只读操作归为另一组。两组都有任务时，先校验并固定一份可读清单，复用 LangChain `RunnableLambda.batch` 和线程上下文，关闭跟踪，并发上限 2。各组内部串行，按请求下标还原结果。单组直接执行。验证和写入不参与并发。
- 无匹配、参数错误、确定的检查失败各自保留语义。符号检索遇到 Python 解析失败仍返回 `parse_failed`，在同一次扫描中附最多 8 个同名文本位置，优先列解析失败的文件，不能当作定义证据。解析之外的读取和授权异常不提供该备用结果。复用[原扫描与行号](symbol_context.py)，PythonCodeTextSplitter 不提供失败快照中的原行号。见[失败用例](../../tests/test_symbol_context.py)。
- 超时、工具不可用、内部回执错误、验证进程输出超限均停止调度，禁止自动重发。已并发启动的只读操作可结束，余项取消。单纯文件过大可改查更小的已授权范围。检查失败或读取不全不能推定成功。见[并行和失败边界](../../tests/test_agent_tools.py)。

保留单项读取和直接依赖查询的内部契约。Python 引用仅做静态定位。状态含未跟踪文件，差异与空白检查只覆盖相对 HEAD 的现存已跟踪文件，不能证明删除或排除路径无变化。保留原生补丁与已授权的必要补查。

- 同时找调用方和读已知实现时，用一次 `inspect_code(query=["Invoice", "calculate"], path="tests", items=["core/models.py:Invoice", "core/README.md#计费"])`。第 1 段按普通文本检索，支持邻行，`path` 只限定搜索。其后按 `read_batch` 语法读 1 至 7 项。各项独立核验可读范围，某段失败保留其他已取得的片段并标记整体失败。共用一次只读沙箱、同文件快照和 4000 字符的分段预算。复用 [StructuredTool 契约](agent_tools.py) 与 [检索、读取和分段逻辑](source_tools.py)。LangChain 的 RunnableParallel 无法保证多个操作使用同一文件快照或按原行号共享截断预算。见[工具边界](../../tests/test_agent_tools.py)与[快照测试](../../tests/test_source_tools.py)。
- 首个补丁按[开发角色约束](../roles/prompts/README.md)核对目标原文、调用方和验收反例。预读片段中跳过和截短的行标为 `… 省略 L起行-末行`，不得把两侧拼成连续上下文。涉及缺口时按范围补读，保留原生补丁、自检、独立测试和审查。复用现有 tokenize 筛选和 AST 行号，不额外调用模型。
- [首轮代码片段](source_context.py)只用于已监测、开启标准工具且有[本轮定位](../roles/README.md#工作台本地排序)的工作台角色。复核相同根目录、阶段、可读清单、文件身份和 SHA-256 后，按优先级附带候选和同文件一跳定义。每个符号最多 1200 字符，整段最多 1800 字符。用标准库 `tokenize` 按行省略字符串、注释和长数字，复用工具凭据遮盖。已知私钥标记、不可读、快照变化、解析失败或检测到禁止摘录的表达时不附片段。裁剪片段仅供核查，不能作为授权、完整源码或测试结论。
- 长定义为其余候选各预留 260 字符。修复、测试和审查优先展示本次调度观察到变化的定义，长定义尽量保留签名与变化行附近的代码。移位也会标记，首次读取没有变化依据，仍须独立核对差异。
- [首轮补查建议](tool_plan.py)和片段共用 1800 字符。通过 LangChain 当前调用的配置按材料顺序传递可见的 `locations[].item`，忽略历史和自由文本。复用 `CodeLocation`、工具范围和批量限制，跳过无效、重复、已完整展示的定义。只给出序号及批读、搜读或搜索建议，已有缺口时再查。建议不打开交接路径，不执行工具，也不增加权限。LangChain 批处理接口不掌握角色可见范围和源码省略行。见[分批与去重](../../tests/test_tool_plan.py)。
- 在原始消息完成预算检查后，复用 LangChain `AIMessage`、`get_buffer_string` 的 XML 转义，将片段和建议置于执行指令之后、历史和任务材料之前。保留原始输入和契约，若已使用历史摘要或附加后超出预算则跳过。二者不写入共享前缀、摘要、持久历史或监测日志。评测中同一项目经理接续拆分任务时可沿用该临时线程的上下文。二者计入 `reference_chars`，无需额外模型请求。见[快照边界](../../tests/test_source_context.py)和[输入预算](../../tests/test_development.py)。
- 使用 `search_code(query="Invoice", symbol=true, path=["core/models", "tests"])` 一次查询 Python 定义、同名引用行和测试线索。限一个非关键字标识符，`context_lines` 须为 0。仅在指定范围内扫描 Python 文件，不跟随导入或搜索锁文件。同名文本可能来自注释或其他作用域，需独立核实。复用 [AST 索引](../roles/code_index.py)、扫描限制和分段预算。LangChain 的 PythonCodeTextSplitter 无法同时提取限定名、原始行号和同一快照中的同名文本。见[组合检索](symbol_context.py)和[回归用例](../../tests/test_symbol_context.py)。
- 核对授权后，可把交接的 `locations[].item` 合并给 `inspect_code` 或 `read_batch`。例如 `core/models.py:Invoice.total@42` 优先按当前 Python 定义读取，行号已变仍能定位。无定义时仅在指定行命中末级标识符才返回标为同名文本的邻行，须核实作用域。符号有歧义、解析失败或路径受限时保留错误。复用同一 StructuredTool、快照和整批预算，不自动读取交接中的文件。见[批量核实](../../tests/test_source_tools.py)。
- 同时查状态和差异时，使用 `git_diff(include_status=true)`。只取得一次可见改动清单，按状态和差异分段，合计最多 4000 字符。可选 `path` 只限定差异。两段均为空时返回空。默认仍只查差异，单查状态用 `git_status`。
- 查找实现时可用 `search_code(query="def run", path="core", context_lines=2)`。前后各取 0 至 5 行，默认 0。命中行号后用冒号，邻行用短横线，重叠行不重复。沿用扫描预算和原行号，锁文件不扩展邻行。LangChain 的 PythonCodeTextSplitter 按语法切分，不能直接给出精确的命中行窗口。
- [验证工具](check_tools.py)的 `path` 接受单值或 1 至 8 项数组。pytest 限测试文件或节点，Ruff、mypy 限 Python 文件。逐项校验整批后按规范路径去重，同类目标用一个进程，整批沿用 90 秒与 512 KiB 输出限制。需要隔离的目标分开调用。多目标 pytest 复用锁定版的重叠选择器处理，并用 `-rfEp` 短摘要核对通过数和每个目标的通过记录。缺少证据或某一目标全部跳过均报失败。单目标沿用原摘要规则。
- [角色指令](codex_model.py)提示同一角色避免重复查询未变的内容，截断或证据不足时补查。独立测试、审查仍各自核验。一次多目标请求只产生一次实际工具调用，仍按原工具名计量。LangChain `Runnable.batch` 默认并发执行多次调用，无法合并进程的启动和检查开销，因此把已核验的目标作为一次 `StructuredTool` 调用的参数。
- `search_code` 的 query、path 各可传单值或最多 8 项，按单行字面量取并集。路径支持文件、目录、清单内的 glob。标准库 fnmatchcase 逐段匹配，`*` 不跨目录，`**` 匹配零层或多层目录。`search_files` 的无目录模式在各层匹配文件名。兼容反斜杠及库内绝对路径。合法未命中返回空，显式读取缺失文件或越界仍报错。
- `read_batch` 的 items 按序接受 1 至 8 项，如 `a.py:Run`、`a.py:2-8`、`README.md#启动` 或完整文件名。单次复用同文件快照与 AST。单项出错保留其余片段并报告失败。已获准读取的起始行越界时附带文件行数。正文含标签最多 4000 字符，短项的剩余额度由长项均分，截断保留整行。常见凭据行会遮盖，不能以此授权处理敏感材料。
- 显式 `search_code(query="langchain", path="uv.lock")` 只查根目录 Git 跟踪的锁文件。快照限制 2 MiB，以标准库 tomllib 解析，用锁定的 packaging 校验包名和版本。普通文本检索不能隔离包来源、下载地址和其他字段，故只返回标明为摘要的包名和版本，不生成行号。原文不进入普通读取、通配符或差异清单，涉及锁文件的结果不跨批缓存。
- [工具契约](agent_tools.py)复用 Pydantic 严格参数和关闭追踪的 LangChain StructuredTool。Runnable.batch 默认并发调用，不能管理 CLI 内部的 RPC 身份和合用沙箱。按线程、轮次、调用编号和实参核对，同角色 40 毫秒内最多 12 个只读调用合用一次只读沙箱，相同参数去重，逐项响应和计量。验证先清空读队列，单次独立使用工作区写权限。宿主固定根目录、权限和禁网设置。输出状态 `ok`、`empty`、`error` 分别表示命中、无匹配、失败。批次异常不拆分重发。
- [请求内复用](tool_cache.py)用 ContextVar 隔离，至多暂存 64 项脱敏检索和读取结果。按根目录、工具和参数匹配，下一只读沙箱用当前可读清单、实际读过的内容重新计算 SHA-256，匹配后才复用。清单或相关内容变化时重新查询。不共享错误、验证、Git 状态或判断。请求结束清空。
- [会话适配器](swe_driver.py)仅在同角色同一轮内保留最近 16 份已确认的长正文引用，可跨过其他只读批次。完整成功的正文至少 128 字，CLI 完成事件原样确认，本批等价查询且沙箱复核命中，才返回沿用前文的提示。下一批再查可取回全文。角色切换、命令、补丁或验证均隔断这一行为。短文、截断、失败、空结果及回执不确定时保留原返回。仍按实际调用和返回量计量，无法据此推断模型少发了几次请求。LangChain 工具回调看不到 CLI 的逐项完成回执，见[协议测试](../../tests/test_swe_driver.py)。

[清单](tool_scope.py)只允许普通 Git 仓库当前工作区，按跟踪和未忽略文件清单选择常用源码文档，限制项目目录并排除链接、敏感配置和隐藏判分文件。复用[文件快照](../file_snapshot.py)，单文件上限 512 KiB。[检索](source_tools.py)复用[静态索引](../roles/code_index.py)，扫描上限 1024 个文件和 16 Mi 字符。LangChain MarkdownHeaderTextSplitter 和 PythonCodeTextSplitter 无法同时保留原行号、标题范围及符号绑定。[验证工具](check_tools.py)固定命令参数和超时，限量读取输出，测试失败只提供摘要及位置。现有 SWE 校准命令没有同样的输出限制，不能直接处理工具输入。

离线回归见[路径范围](../../tests/test_tool_scope.py)、[工具边界](../../tests/test_agent_tools.py)、[检索](../../tests/test_source_tools.py)、[验证](../../tests/test_check_tools.py)、[会话](../../tests/test_swe_driver.py)。

## 验证命令的等待

Windows 角色用 `Test-Path -LiteralPath ... -PathType Leaf` 核实未知文件后再读取。已确认缺失的工作台架构由[资料加载器](../roles/README.md#工作台资料隔离)提前说明。可能没有匹配项时优先在已核实文件中用 `Select-String`。这些提示不替代执行结果，权限、读取或检查失败仍按原有事件记录。

独立测试在首次核查时一并查看改动、未跟踪测试和相关用例。开发自检、独立测试和单独测试沿用授权判断，仅在获准执行时提供长检查的等待提示。支持对应工具时，建议 `exec_command` 首次等候 30 秒，外层 `functions.exec` 以 120 秒为首次返回间隔。在同一工具单元内用空输入等待仍在运行的原进程，保留各段输出并逐项核对退出状态。这些参数只影响中途返回时机，不能延长既有时限、绕过取消或重跑未知结果。实际使用由角色和可用工具决定。

复用 LangChain 的请求级阶段配置和现有 CLI 工具。LangChain 的 Runnable 超时和重试无法控制工具内部返回间隔，重发也可能导致重复执行。见[分阶段指令测试](../../tests/test_development.py)。

## SWE 响应计量

### 父会话预热对照

仅在明确授权真实调用后运行 `uv run --locked python -m core.development.cache_probe --execute`。[独立探针](cache_probe.py)用临时空目录、固定合成确认任务和当前登录的只读 CLI。先恢复本轮新建的临时父历史，完成一次推理，再各自从已完成的父轮分叉一次。第一个分支沿用父输出格式，第二个更换字段。三轮都禁用 shell，不接受工具调用。父轮失败、历史变动、回执或计量不完整时停止，不重发。只输出本轮标识、模型和各轮计量，不执行题目，不改变工作台默认行为。

复用 LangChain `HumanMessage`、`get_buffer_string`、现有 Pydantic 输出契约生成和只读会话驱动。LangChain 结果缓存无法区分 CLI 子会话的累计用量，故沿用 `TurnMeter` 以父轮为基线，分别与两个分支的末次用量交叉核对。比较子轮缓存输入和父轮输入时单列预热成本，单次命中不能证明多角色整体节省。模拟步骤见[回环测试](../../tests/test_swe_cache.py)。

### 工作台分叉

仅 `--warm-fork` 的子角色与父会话统一关闭 CLI 通用 shell，避免分叉时在历史尾部重复注入原生工具声明。保留原生补丁、按角色授权的标准读查、测试和检查动作。不能执行任意脚本，现有动作无法验证时如实报告缺口。普通工作台、冷分叉及直连配置不变。LangChain 消息和工具回调无法设置 CLI 内建工具，故由[会话驱动](swe_driver.py)统一传递参数，[离线回环](../../tests/test_swe_cache.py)同时检查父轮声明与子轮追加段。

新工作台评测可选 `--warm-fork`。意图识别完成后，首次只读规划仅将已核验的公共前缀交给[公共预热](fork_warmup.py)，用禁用 shell 的只读会话完成一轮固定的布尔确认。不传题目、角色资料、工作计划或角色回执，不接受工具调用。核实父轮完成事件后，重新绑定历史摘要，才允许各角色从同一份已完成历史独立分叉。预热失败、监测中断或历史变化时停止，不回退到冷分叉。显式开关只影响本次评测，原独立探针也复用这条确认路径。

使用现有 LangChain 公共消息序列化、Pydantic 输出契约和 CLI 监测通道。LangChain 的结果缓存不能建立服务端会话历史或拆分分叉累计用量。评测用 `start_meter` 将预热单列为 `warmup`，计入总时长和总用量。各分支从父轮的累计终值开始计量，项目经理继续拆解时从上一轮累计终值开始，避免重复计入父轮。分支保留独立输出格式、工具白名单和沙箱。见[本机回环测试](../../tests/test_swe_cache.py)。

工作台新评测可选 `--fork`，要求启用标准工具。意图识别独立。进入只读规划时，[会话驱动](swe_driver.py)在临时目录启动未登录的只读父线程，以用户消息注入经核验的公共资料，确认落盘后退出，不启动推理。各角色从同一历史创建独立临时线程，只追加本角色指令、资料和任务，沿用各自输出契约和沙箱。项目经理拆解仍可续接自己的分析。父历史绑定请求、模型、副本、公共文本和文件摘要，核验来源或权限失败时停止，结束后清理临时目录。不同请求间不共享。

CLI 分叉会继承工具定义。[工具适配](agent_tools.py)只注册公共读取和 `role_action`，沿用 LangChain 的 `convert_to_openai_function` 和 Pydantic 生成契约。宿主根据原角色白名单解析动作，再走原参数校验、执行和计量。提示词仍由 `get_buffer_string` 序列化。LangChain 消息历史与回调无法设置 CLI 父线程或验证分叉来源，故复用现有 App Server 通道和 `read_snapshot` 检查本轮历史。[本地回环对照](../../tests/test_swe_cache.py)仅核对请求前缀和键，实际命中以服务返回的缓存输入为准。

两侧临时会话均在收到结束事件后关闭输入并分块排空剩余通知，最多等待 60 秒退出。复用原非阻塞管道和 `READ_SIZE`，不记录尾部内容。进程异常或退出超时仍报错，不重发题目。

仅在 SWE 工作台侧，依据 [LangChain 动态系统消息](../roles/README.md) 的文件边界，把宿主固定约束和根规则组装为独立消息。其余资料、角色与阶段指令仍置于历史之前。复用 `SystemMessage` 和 `get_buffer_string(format="xml")` 分段转义，完整文本及输出契约仍计入预算。核验临时线程的工作区与权限后，使用 [thread/inject_items](https://learn.chatgpt.com/docs/app-server#inject-items-into-a-thread) 添加一条用户级消息，收到确认后才将本轮剩余内容交给 `turn/start`，不提升项目资料权限。缺少可信边界、注入回执异常时停止。直连、分类、摘要及日常 CLI 保持原路径。LangChain 结果缓存保持关闭。

同一评测副本内，仅允许同一请求中相邻的项目经理需求分析和任务拆分共享只读临时线程。拆分前重新检查宿主授权、模型、进程参数、目录和公共段。首次必须已正常完成且最后一次响应的上下文用量可信，上一轮末尾的输入加输出与本次完整估算之和不超过预算。发生摘要、条件不符或用量缺测时不继承会话，按原路径独立启动下一阶段。已开始的步骤不重试。拆分沿用已注入的公共段，仍发送最新角色资料、阶段约束和经校验的需求文档，使用新的输出契约。后续开发、独立测试、审查及返修始终另开隔离会话。暂停或异常离开副本时释放保留的进程，禁止跨任务续接。

LangChain 的消息历史与模型缓存不能保留 App Server 的临时进程、会话编号和协议状态。用标准库 `ContextVar`、`ExitStack` 限制续接生命周期，用线程累计值减去上一轮终值计算拆分用量，核对轮次编号、增量及写入计数。公共前缀字符数按每轮完整逻辑输入统计，续接时包含已保留的公共段，不代表网络传输量。临时线程复用与分段都不能保证供应商缓存命中。见[协议回归](../../tests/test_swe_driver.py)与[跨轮计量](../../tests/test_swe_usage.py)。

同一工具的开始和首次完成通知可能分别携带命令、协议动作或仅有编号。按同一调用的同一编号合并可核实标签，更新原响应分类，跨过用量通知也不改变工具的响应位置。重复完成通知不再计数，无法对齐时不补。评测通过 [TurnMeter](swe_usage.py) 记录首次有效用量更新及整次调用的输入、命中、写入和角色。写入使用累计值，重复通知不增加响应数，缺失时不按零处理。若首个增量与通知的 last 不符，不拆分首次响应。仅在单题单侧的 `measure_trial` 期间用标准库 `commonprefix` 比较最终宿主文本，以完整非空行精确匹配统计重复字符。临时正文在退出时清空，不写日志、回执或摘要库。LangChain 的 `UsageMetadataCallbackHandler` 能汇总模型调用，无法观察 CLI 内部首个响应，也不能比较宿主实际发出的文本。

仅在独立评测副本内使用 [swe_driver.py](swe_driver.py)。本机 CLI 通过标准输入输出启动临时 [App Server](https://developers.openai.com/codex/app-server/)，沿用 `codex_command` 的配置覆盖、禁用项、子进程环境和结构化输出契约。核实权限、工作目录、模型和推理强度后才提交一次。读调用沿用超时，写调用保留静默告警。异常不自动重发。复用 EventLines、CodexEvents 和开发日志白名单，原始通知仅在内存中处理。常规开发继续使用原入口。

[swe_usage.py](swe_usage.py) 复用命令标签和官方工具分类，在每次 `thread/tokenUsage/updated` 通知中按累计计数差分。重复通知不重算，同一工具首次出现时归入当前响应，完成事件按同一调用内的工具编号补齐原记录，即使跨越用量通知也不另计。直连和工作台共用同一计量器，按每次调用内部的工具事件编号去重，跨调用重新计数。复用命令解析器的完整固定词表和 CLI 的检索、读文件标记。工具分类计数独立于响应阶段，缺少工具编号时整题该侧不提供工具次数。页面按[同题口径](../monitor/README.md#自建-swe-代码评测)显示。LangChain 的 UsageMetadataCallbackHandler、BaseChatModel 和链回调只知道整个模型调用，无法取得该调用内部多次推理的工具边界。文档加载、转换、切分和检索接口不参与进程协议和计量。

[工具计量](swe_tools.py) 复用 `command_actions` 的固定词表，分类检查所有可识别操作，展示最多三个不同标签。Git 检索和检查与其他命令共用操作子类，摘要为 Git 操作保留一个标签，避免命令顺序影响分组。两端共用 `ToolReading.from_item`，在展示截断前合并命令操作与协议 `commandActions`。只保存[固定子类](swe_tools.py)及其所属阶段。同一工具的多个子类可重叠，阶段和全程各自去重。仅按明确文件名、后缀区分源码、文档、配置，其余记为普通文件读取。LangChain 的 `BaseCallbackHandler.on_tool_start` 无法识别 CLI 复合命令中的独立操作。协议提供的 `durationMs` 优先，缺失时仅在同时观察到开始和结束时使用 `perf_counter_ns` 的差值。重复结束通知不覆盖首次结果。模型的累计用量与 `last` 冲突时不发布无法可靠归属的工具序列。

只在内存中量取命令合并输出、MCP 文本和动态工具文本。MCP 只有结构化结果时和网络检索结果按紧凑 JSON 计量。补丁、参数、二进制内容以及未提供的返回不当作文本。复用锁定的 LangChain `count_tokens_approximately` 默认每四个字符约一个 Token，扣除空消息开销。该口径面向代码，与上下文压缩的保守预算用途不同，中文等文本可能低估。LangChain 的链级工具回调看不到 App Server 进程内的独立工具事件。

## 在 Codex 中使用

当前按[项目规则](../../AGENTS.md#开发-agent-入口)由 Codex 直接开发，`development.auto_route=false`。本模块保留用于工作台建设和显式验证。下文的入口示例说明启用相应开关后工作台的行为，不适用于当前日常 Codex 对话。入口不在后台监听键盘或读取会话存档。

| 输入示例 | 行为 |
| --- | --- |
| 后端接口如何实现游标分页？ | 走对话入口，只读分析 |
| 给我前端分页组件的代码草稿，先别改文件 | 走对话入口，只读生成草稿 |
| 请给后端配置模块补充空值校验测试 | 本轮明确要求操作，入口附加单次授权，仍须通过意图与角色校验 |
| 上面这个方案有什么风险？ | 仅附相关方案作为上文，按本轮问题只读分析 |
| 好的 | 单纯回应不启动任务，不沿用之前的授权 |
| JobPilot 讨论 后端接口如何实现游标分页？ | 保留原显式入口，强制只读 |
| JobPilot 执行 给后端配置模块补充空值校验测试 | 保留原显式入口，授权仍限本次具体任务 |

实际使用工作台时，入口只转交一次，由 JobPilot 选择角色。找不到对应能力时返回“暂时找不到能处理这项需求的 Agent。”遇到分派失败、缺少编号或结果未确认，立即报告并停止执行。入口可以只读核对已有改动，禁止自动重试。程序能检查经过本入口的调用，无法拦截独立进程直接修改仓库。

## 请求追踪与交付

入口通过 `development_build_id()` 标记[本地评测](../monitor/README.md#本地质量评测)所用的开发版本。进程首次使用时对开发入口、意图、角色、角色提示词和开发日志模块的 Python 文件计算 SHA-256 指纹，统一换行后取前 16 位十六进制字符。重启进程后重新计算。无法可靠读取时留空。该标识不包含模型、配置、任务输入或目标项目的代码版本，比较实验时仍要单独控制这些变量。

- 新请求由 `run_development` 通过[开发日志](../logger/README.md)的 `request_context` 创建编号。恢复时使用已核实的任务原编号。分类和角色调用复用 LangChain 的 `configurable` 传递编号，CLI 适配器启动子进程前与当前上下文核对。编号不授予执行权限，不从用户输入、历史或模型答复读取。
- 收到本轮执行授权时，还要确认 `request.started` 或恢复时的 `request.resumed` 已写入文件。日志目录不可写或最低等级高于 INFO 时，返回 `unavailable`，不发起模型调用。执行期间每个角色都要检查同一份日志是否仍可写。发现记录中断后不启动后续执行，若已经执行则提示核查工作区。只读请求仍保留终端输出，回执明确提示监测缺口。无需启动浏览器或监测服务才能写日志。
- 标准输出和 Python 结果中的 `request_id` 与 `monitor_url` 由入口填写。成功或失败都使用本轮实际编号，按[工作台端口规则](../../AGENTS.md#工作台服务与端口)固定使用 `http://127.0.0.1:8765/#request=<完整编号>`。输入校验失败或未获得有效编号时两个字段均为 `null`。链接只用于定位，不能证明页面在线或日志完整。
- 主 Codex 交付时核对编号和链接。执行还须核对 `status=routed`、`intent=execution`、各角色回执、实际改动与验证结果。仅有进程退出码或只读答复不能作为执行证明。
- [执行回执](../intent/README.md#执行回执)要求每个完成角色提供 `reuse_review`。入口将通过校验的记录按角色放入 `reuse_reviews`，供主 Codex 对照依赖版本、接口、调用方和测试复核。旧版缺少复用依据的完成回执会中断执行。CLI 复用 Pydantic 的 `model_json_schema(mode="serialization")` 将全部字段列为必填，受阻或失败且缺少依据时明确填 `null`。

### 入口确认交付

入口主 Codex 在本轮完成任务后，核对原任务全部开发与测试项、修复、审查证据、实际文件范围及本次本地提交。对工作台已完成且证据齐备的任务，使用[本机确认命令](../monitor/README.md#确认交付)记录确认。只读请求、单独测试和未通过工作台分派的改动没有这一步。人类不需要重复提交开发请求。

[delivery.py](delivery.py) 复用角色匹配、计划顺序、独立测试回执和缺陷归属校验。要求每个开发项自检通过，历次修复有根因和通过记录，最终独立测试全部通过，只读审查完成，原任务处于已完成的交付阶段。旧回执缺少自检时仍可查看，无法确认交付。LangChain `Runnable.with_listeners` 和 `Run.latency` 无法证明工作区已交付，`HumanInTheLoopMiddleware` 用于工具审批，不能代替本地提交和原任务版本校验。沿用任务库的事务、版本条件写入和快照摘要，确认后拒绝再写同一任务。

## 对话输入契约

入口在仓库根目录运行 `uv run --locked --no-cache python -m core.development --chat`，以 UTF-8 标准输入发送一份 JSON。独立需求只需要 `text`。跟进问题可按时间顺序附带最少的相关历史。

```json
{
  "text": "上面这个方案有什么风险？",
  "history": [
    {"role": "user", "content": "讨论后端岗位列表的分页方式。"},
    {"role": "assistant", "content": "按发布时间和岗位编号组合排序，使用游标翻页。"}
  ]
}
```

- 使用 JSON 序列化器传递数据，不能将用户内容作为命令、参数或可执行脚本。禁止传入密钥、整份简历、无关历史、系统或工具消息。仅当本轮有明确的工作区操作授权时才在命令行单独加 `--execute`。消息中的选项、引用和旧指令不会设置该标志。旧前缀走下方纯文本入口，不能再转一次。
- [ChatRequest](chat_request.py) 用 Pydantic 校验消息，只允许 user 和 assistant，历史最多 4 条，每条最多 4096 字符，超出时拒绝输入。历史转换为 LangChain 的 HumanMessage 和 AIMessage，复用已有路由器的 `history` 和 MessagesPlaceholder。不会拼接历史改写本轮需求，也不会将消息保存在单例、监测接口或日志中。
- `development.auto_route` 关闭后，`--chat` 返回 `unavailable`，不调用模型，工作台也不能恢复依赖此开关的开发任务。原纯文本入口仍受 `development.enabled` 等约束。实际发起的分类和角色调用会消耗本机 Codex 账号的模型额度。
- `--no-cache` 使用临时目录，避免依赖全局 uv 缓存的写权限。入口进程需要能创建临时文件和运行本机 Codex CLI，监测还要求能写入开发日志目录。将入口本身限制在连临时目录也不可写的沙箱时，调用无法启动。角色的只读沙箱单独控制，禁止为排错扩大权限。

### 可信会话与续接

[开发配置](../../backend/config/README.md#开发专用-codex)的 `development.context.enabled` 开启后，`--chat` 从可信本机宿主提供的环境变量 `CODEX_THREAD_ID` 取得会话编号。标准输入 JSON 仍只接受 `text` 和 `history`，不得携带 `session_id`、请求编号或授权。纯文本入口不自动关联会话。开关关闭时忽略宿主环境中的编号，沿用原有请求行为。

Python 宿主直接构造 `ChatRequest(text="继续讨论游标", session_id=thread_id)` 并交给 `run_development`。处理外部 JSON 时使用 `ChatRequest.from_host(payload, session_id=thread_id)`，避免把外部字段当成可信元数据。编号格式见[上下文存储与追溯](#上下文存储与追溯)。宿主须确保编号稳定且每个会话独立，只在允许本机留存问答时提供。无法核实来源时移除该环境变量或传 `None`。缺少编号时仅使用本次附带的上文，不按正文、主题、进程或请求编号匹配，不读取聊天存档。无效编号会被拒绝。编号不会交给子进程或写入监测日志。

- [会话处理](context_session.py)在入口校验通过后，把非空请求的显式上文和本轮原话整批写入当前工作区的开发任务库。每个新请求有独立的 `request_id`。已确认的 `routed` 答复只追加最终 `message`。模型内部消息、工具事件、规划和人工补充不另作会话历史，原任务仍按[原任务恢复](#原任务恢复)保存所需资料。
- 执行请求要等 `request.finished` 写入后，由[入口](__init__.py)用 `is_request_tracked` 确认本轮监测仍有效，才调用 `save_chat_reply`。单条链结束时尚无法确认这一步。监测中断时保留输入和任务回执供核查，会话中不追加执行答复，后续请求不会自动续接这一轮。见 [C08](../../tests/acceptance.md#开发上下文离线验收)。
- 分类和角色只接收本轮输入入库前已有完整答复的各轮问答，按请求开始顺序排列。宿主附带的上文与历史末尾角色和正文完全重合的部分只传一次。最近的本轮原话保持独立。并发中未答复、暂停、失败或结果不明的请求不进入下一轮。恢复原任务时使用原会话和原输入的时间边界，再加入该任务的已确认澄清。历史不能设置 `execute`、角色或权限。
- 输入留存或回读失败时返回 `error`，停止模型调用。答复写入失败也返回 `error`，保留已取得的回复并提示核查原编号，不重试。若执行结束事件已写入但保存答复失败，入口记录 `request.failed` 并在同一编号下追加 `request.finished` 更正状态为 `error`。监测台按最后一条结束状态展示。数据库在本机明文留存，日志轮转不会清理这些记录。禁止传入凭据、完整简历或未获准留存的内容。

复用 langchain-core 1.9.5 的 `convert_to_messages` 将白名单中的角色、正文和原文编号转换为 `HumanMessage` 或 `AIMessage`，用 `messages_equal_ignoring_ids` 核对重合的显式上文。沿用路由器的 `MessagesPlaceholder`、角色消息序列与原生命周期回调。消息 ID 对应数据库的 `message_id`，不放入提示词正文。入口按请求和消息位置生成稳定的原文编号，重复写入由数据库唯一约束拒绝。

该版本的 `RunnableWithMessageHistory` 在单条链结束时追加输入和输出，无法判断整个开发请求的多角色结果及恢复边界。`InMemoryChatMessageHistory` 不能跨进程保留原文。使用已有 `ContextStore` 保存问答，不新增检查点依赖或模型调用。

## 直接调用

在项目根目录运行 `uv sync --locked`，使用 `codex login status` 确认本机已登录。[开发配置](../../backend/config/README.md#开发专用-codex)中的两个模型均为 `null` 时，不向 CLI 传入 `--model`。无需在仓库填写 API Key。使用本机登录仍会消耗相应账号的模型额度。

PowerShell 示例使用 UTF-8 管道。标准输出是一份 JSON，[开发 LLM 日志](../logger/README.md)实时写入标准错误和独立的 `~/.jobpilot/development/llm.jsonl`，按 `request_id` 可查看角色创建和工具调用。

```powershell
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
'只讨论后端分页设计，不改文件' | uv run --locked --no-cache python -m core.development
```

若本次明确要求实际操作，在上述命令末尾加 `--execute` 并传入具体任务。宿主应通过标准输入提供原文，禁止将用户文本拼接成 shell 命令。Python 调用使用同一入口。

```python
from core.development import run_development

result = run_development("请分析后端分页接口的设计")
print(result.status, result.roles, result.message)
```

- [入口](__init__.py)按进程复用识别模型和各角色模型，匹配成功才创建对应 Agent。每次先调用一次只读分类，再按注册表逐个独立调用必要角色。多角色请求先统一校验，不把前一个角色的输出当成后一个角色的指令。
- [命令行](__main__.py)只接受完整的 `--execute` 开关。Python 宿主对应 `execute=True`，不得从模型输出推断授权。还须满足 `development.enabled`、`allow_writes`、`execution` 意图，以及所有目标均为可执行角色。项目经理和审查员始终只读。
- [调用适配](codex_model.py)复用 LangChain 的 `BaseChatModel`、`get_buffer_string` 和请求级配置。锁定依赖中的通用聊天接口不能直接使用本机 Codex 登录和 CLI 沙箱，因此用标准库 `subprocess` 衔接 [codex exec](https://learn.chatgpt.com/docs/non-interactive-mode)。适配器只执行单次调用，调度由路由器负责。
- 本次角色标识只随 LangChain 调用传递。CLI 子进程同时指定沙箱模式和匹配的权限配置。分类、讨论和草案使用 `read-only` 和 `:read-only`，已授权的执行请求使用 `workspace-write` 和 `:workspace`。启用[受管权限配置](https://learn.chatgpt.com/docs/permissions)时，单独传入 `--sandbox` 可能仍沿用本机默认权限。程序不会修改系统策略或切换到完全访问模式。
- 分类和只读角色仍由 `subprocess.run` 按 `development.timeout_seconds` 限制每次调用的总时长（默认 300 秒）。只有通过本次写入授权校验的角色使用下方的执行监测。
- 工作区沙箱不能替代外部工具自身的权限控制，只在可信的本机 Codex 配置下使用。子进程设置递归标记，关闭应用连接和多 Agent 功能，无权自行扩大授权。
- 请求经标准输入传递，使用 `--ephemeral` 和临时结果文件。入口在分类前按[固定词表](../logger/README.md#配置与边界)生成脱敏需求摘要，当前消息明确指代上文且缺少主题时才借用上一条用户消息的主题。摘要不参与意图路由和权限判断。`--json` 事件流只提取白名单内的工具类型、名称、条目编号、状态和统计值。入口关闭 LangSmith 外发追踪及模型缓存，不记录原文、CLI 原始输出或凭据。模型仍会接收必要的角色指令和项目资料，禁止传入密钥或真实简历。

## 对话自动开发

在 Codex 中直接说明要做的改动。入口以 `--chat` 接收本轮原话和必要上文。[监测台](../monitor/backend/README.md#原任务人工决策)按原编号接收人工决定，不提供任意计划编辑或手动关联入口。无需复制 JSON、确认每个子任务或为同一轮重新分类。

1. 入口独立核对本轮授权。对话或纯文本入口收到 `--execute`（Python 中为 `execute=True`），且配置允许写入、意图为 `execution`、候选角色均可执行、本轮日志可用时，开发请求才进入[自动开发流程](../intent/README.md#自动开发流程)。纯文本开发请求同样需要项目经理、测试和审查模型，会增加调用次数。讨论、草案及纯文本单独测试保留按角色答复方式。
2. 项目经理先只读整理需求并给出[结构化验收案例](../intent/README.md#需求验收案例)。校验通过后，宿主将案例编号并存入原文档的验收字段，再交给项目经理拆分任务。意图或文档待澄清时保存原任务及问题，返回 `clarify` 并暂停。宿主在执行前核对角色集合、前置关系和优先级，按顺序逐项调用，不把模型输出作为命令。
3. 每项任务只给对应角色本轮授权，保留原话和必要上文，附带需求文档及[该项必需的交接和验收条件](../intent/README.md#独立测试只读审查与修复)。开发完成须提供已通过的自检依据，修复还须说明根因。涉及开发时由宿主补齐测试角色并核实计划。所有开发项完成后，测试工程师须独立测试并明确通过，然后由审查员只读复核。单独测试不授权开发或修复。每次角色调用都会消耗本机账号的模型额度。
4. 标准输出在原有回执上按可用性增加 `document` 和 `breakdown`，供入口核对。所有操作共用一个请求编号。监测只显示[固定词表生成的摘要与状态](../monitor/backend/README.md#开发流程)，不能从这些记录恢复或重新执行任务。交付仍待入口核对实际产物、测试、复用依据和 Git 提交。
5. 仅[独立测试或审查确认的代码缺陷](../intent/README.md#独立测试只读审查与修复)可退回原开发项，按原授权最多修复三轮，每轮修复后重新测试和审查。沿用 LangChain 请求级 `configurable` 传递阶段和角色，适配器按阶段选择 Pydantic 回执，审查始终使用只读沙箱。运行异常、监测中断、无效回执和结果未知立即停止，不自动重试。

移除独立工作台使用的 Python `TaskSchedule`、`expected_role` 参数与固定分析首行。旧版逐项交接调用方须改用上面的对话入口。浏览器不能调用 CLI、模型或设置角色权限。

## 原任务恢复

仅可信本机 Python 宿主可调用下列接口。对话执行、待澄清的对话及显式纯文本开发请求使用[任务库](task_store.py)。纯文本单独测试和普通只读讨论不保存执行计划。原有 `ChatRequest` 不接受任务编号、版本或执行参数。

| 接口 | 行为 |
| --- | --- |
| `list_development_task_ids()` | 按创建顺序倒序读取任务编号。恢复不增加记录，日志截断或轮转后也能定位 |
| `get_development_task(request_id)` | 返回完整 `DevelopmentTask` 或不存在时的 `None`。编号或快照无效抛出 `ValueError`，文件或数据库故障抛出 `OSError` 或 `sqlite3.Error` |
| `resume_development(request_id, *, expected_revision, clarification=None, execute=False)` | 重新核对本次宿主授权、配置、递归保护和准确版本。返回原有 `RouteResult`。只有恢复成功启动后才使用原编号和监测链接。冲突或无授权返回 `unavailable`，无法核实存储或输入时返回 `error` |
| `decide_development_task(task, decision)` | 仅接收宿主读取的原快照和经过校验的 [TaskDecision](task_decisions.py)。返回已提交快照和可选的单次继续调用。只有确认成功才调度。版本或位置不符抛出 `TaskConflictError`，权限或范围不符抛出 `DecisionDeniedError` |

宿主先核对原需求、`task.revision` 和 `task.state`。等待澄清时须答复当前问题，最多 4096 字。只在本次已明确授权原范围时独立传入 `execute=True`。答复作为补充上下文保存，不替换已有计划、添加角色或授权。安全断点只接受原任务和版本，不接受改写。启动服务不会自动续跑。

[Web 决策](task_decisions.py)只作用于任务库中当前版本。补充说明和操作记录随快照一起提交。确认澄清时复用 `TaskSession.claim`、`ChatMessage.to_message` 和 LangChain 的 `MessagesPlaceholder`，仅继续只读分类与规划。计划就绪后再次暂停，让用户核对目标、范围、验收和各项角色。执行确认只接受未修改的已存计划，复用 `match_roles`、`ROLE_REGISTRY` 和原路由器校验权限。新版本必须重新确认。操作历史只供核查，服务重启后不能凭历史授权写入。

| `task.state.status` | 处理方式 |
| --- | --- |
| `waiting_confirmation` | 暂停在意图、需求文档或首次执行前的方案确认，`question` 为当前问题。若 `stop_reason=repair_limit` 则须人工介入，只能取消后续自动步骤，禁止借确认或恢复启动第四轮 |
| `ready` | 已保存安全断点，`phase`、`task_id` 和 `completed_ids` 从文档、依赖和回执计算。进程中断后可由可信宿主显式恢复 |
| `unconfirmed` | 调用前先标记待核实。调用进行中或未取得可靠结果时拒绝恢复。中断后应人工核查工作区和已保存回执，禁止自动重跑 |
| `cancel_requested`、`cancelled` | 前者已禁止后续步骤，当前调用结果仍待核实。仅允许该调用将返回的有效回执存入原任务后转为后者。尚未开始的调用通过版本检查停止。不会强杀进程、回滚或自动重发 |
| `blocked`、`failed`、`completed` | 已停止或已收齐有效回执，拒绝再次启动。完成仍须入口核验交付 |

修复批次、回执与计数共用原快照和版本条件写入。重启后只继续尚未完成的步骤。监测中断时已解析的回执单独保存为 `interrupted_report` 供核实，不能推动执行。恢复仍须启用自动分派并核实当前授权。旧计划缺少测试项时不能直接补权运行。

每个工作区按规范化绝对路径的 SHA-256 使用独立的 `~/.jobpilot/tasks/<摘要>.sqlite3`。迁移目录后不会自动关联原库。SQLite 单条条件写入同时提交快照和递增版本，多个确认竞争同一版本时只有一个成功。活动连接按进程共享，最后一个使用者退出即关闭。读取时检查摘要和 Pydantic 契约，损坏时停止。摘要只用于发现损坏，无法抵御可改写整个数据库的本机进程。

数据库包含原话、必要上文、澄清记录、需求文档、计划和完整回执，以明文存于本机用户目录。仅在可信账号下使用，不传入秘密或简历，不将快照导出至日志、静态资源或普通监测接口。日志清理不会删除任务。未配置自动清理。

锁定的 LangGraph 1.3.3 的 `interrupt` 和 `Command(resume=...)` 会从节点开头重新执行，不能单独保护外部写入。随锁安装的 `langgraph-checkpoint` 4.4.0 提供 `InMemorySaver`，重启后数据丢失，未安装或锁定 SQLite 检查点扩展。现有[岗位库](../../backend/jobs/README.md)绑定业务表和业务日志。开发入口仅用标准库 `sqlite3` 补充独立的版本检查和持久化，沿用[编排与回执校验](../intent/README.md#自动开发流程)，不新增模型调用或依赖。

用 `uv run --locked pytest tests/test_task_store.py tests/test_development.py tests/test_monitor_api.py tests/test_task_decisions.py` 验证独立进程退出、模拟角色恢复、并发确认、取消、回执保存失败、监测隔离和权限限制。测试不访问真实模型或招聘平台。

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

复用 [任务库](task_store.py)的工作区路径、共享连接和互斥锁。首次访问上下文时用[建表脚本](context-schema.sql)将原库 `user_version` 从 0 升至 1，不改 `tasks` 表、快照和任务版本。SQLite 复合外键限制同一会话内的来源与调用，写事务用 `BEGIN IMMEDIATE` 串行核对版本。原文和摘要以明文保留在同一个受控开发库，不进入业务库、普通监测接口或共享服务实例。

锁定的 LangChain 1.7.0 `SummarizationMiddleware.before_model` 返回消息更新，无法证明后续调用采用了摘要。langchain-core 1.9.5 的 `BaseChatMessageHistory.add_messages` 和 `BaseStore.mset` 未提供来源关系、按调用回查和事务版本检查。`message_to_dict` 还会序列化额外模型元数据。沿用 Pydantic 严格白名单和标准库 SQLite 补齐这些约束。未安装或锁定 `langchain-community`、`langgraph-checkpoint-sqlite`。存储契约和中断场景见[离线测试](../../tests/test_context_store.py)。

## 调用前上下文压缩

[context_compression.py](context_compression.py) 的 `prepare_context(messages, *, instructions, settings, request_id, model, model_name, output_schema="")` 供开发模型适配器组装单次输入。传入动态系统消息、项目资料、历史、任务材料和本轮原话，`instructions` 包括实际的 CLI 前缀和换行，`output_schema` 为另行发送的序列化回执契约。传入统一[开发配置](../../backend/config/README.md#开发专用-codex)的 `context` 快照和宿主核实的请求编号。

- `PreparedContext.prompt` 是可直接发送的 XML 消息和前缀，`tokens` 还计入回执契约。`estimate_tokens` 复用 langchain-core 1.9.5 的 `count_tokens_approximately`，以中文为主的输入按每字符约一个 Token 估算，包括 XML 转义和单条输入开销。估算不包含供应商隐式提示，不能代替实际用量。关闭时或估算值不超过预算时保持原输入，不查库、不调用摘要模型。
- 超预算时按本次请求已绑定的可信会话核对原文。仅压缩系统消息后、首条无来源材料前的连续历史，核对消息编号、角色和内容。当前原话、澄清、规则、任务和验收材料、权限前缀及回执契约均保留。历史摘要放入标明仅作参考的助手消息，沿用 `get_buffer_string(format="xml")` 转义。权限仍由宿主独立判定。
- 仅当最新版本全部来源与本轮历史前缀一致且正文仍符合上限时复用。`messages_for_summary` 按写入顺序返回来源，压缩模块按请求开始顺序聚合问答，再逐条核对原文编号，避免并发答复逆序导致重复生成。原输入超预算后，复用结果达到或低于目标才直接返回，仍高于目标时连同父摘要继续压缩，优先保留最近原文。若必保内容和摘要标识已占满目标，则以预算为限。缺少可信会话、无可压缩原文或空间不足时明确停止。
- `model` 须为宿主允许的只读、无工具、无重试、`cache=False` 的专用聊天模型，`model_name` 为宿主提供的生成模型标识。摘要模型接收 `ChatPromptTemplate` 与 `MessagesPlaceholder` 生成的消息，按这些消息直接序列化的 XML 计算其预算。适配器不能额外拼入分类或角色指令，也不能递归压缩。沿用外层开发请求的本地追踪和 LangChain 回调，摘要链显式清除执行角色，阶段为 `summary`。摘要仅接受非空纯文本，拒绝工具调用和超出上限的输出。
- 每版正文和直接来源由 `ContextStore.save_summary` 一起提交，再次压缩标记实际输入的父摘要。仅携带父摘要的首段收到非空纯文本答复后，先用 `ContextStore.record_usage` 登记 `summarizer/summary` 调用，再校验子摘要长度。超限时保留这次使用记录并停止，不保存子版本。空答复或结果未知不登记。`PreparedContext.summary_id` 仅标识待发送的摘要，分类或角色的使用记录仍应由适配器在实际调用得到确认后写入。禁止把准备结果计为已使用。只记录固定的 `context.summarized` 保存事件，不记录正文。
- `ContextCompressionError` 表示预算、原文核对或模型结果不满足要求。`ContextPersistenceError` 表示存储失败或版本冲突。两者都要求停止后续调用，按原编号核对已保存的版本和使用记录。禁止丢弃原文、改发未压缩输入或自动重跑。

复用 LangChain 1.7.0 的 `SummarizationMiddleware.before_model` 选择历史前缀。中间件默认按大于等于触发，默认模型调用带重试和溢出裁剪。原输入由 `DevelopmentContextSettings.should_summarize` 判断是否超预算。中间件使用当前阈值加一，初次为预算，复用后目标可达时改为目标。沿用完整输入计数器和自定义函数 `summarizer`，关闭 `trim_tokens_to_summarize`。中间件只接触已核实的历史及末条用户消息副本，必保材料单独计入。项目按助手参考消息组装结果，避免把默认的用户摘要消息当作本轮原话。

长历史通过 `trim_messages(strategy="first")` 分批，每批保留后续未处理的原文。中间版本的压缩后估算值可能仍超预算，只作为下一批的来源。单条过长时用 langchain-text-splitters 1.2.0 的 `RecursiveCharacterTextSplitter` 按转义长度切分，不重叠、不去空白，回拼核对原文。分段共享一份摘要上限，全部通过后才保存该原文的合并摘要。这里处理已有消息，不加载 HTML、不检索文档、不接入其他供应商。未安装或锁定 `langchain-community`。验证见[压缩测试](../../tests/test_context_compression.py)。

### 最终输入与摘要使用记录

[CodexChatModel](codex_model.py) 在分类和每个角色的动态系统消息、项目资料和阶段指令都就绪后调用 `prepare_context`。启用时，用实际发往标准输入的文本加上写入 `--output-schema` 的同一份 JSON 再估算一次。摘要调用也复核完整 XML。超出预算即停止，不截断或改发原文。等于预算时允许调用。返回消息的 `response_metadata["estimated_input_tokens"]` 只表示宿主可见输入的估算值，不含 CLI 或供应商隐式附加的内容。实际用量仍取自 `turn.completed`。关闭时保持原有提示、契约和调用次数。

摘要使用独立的无缓存、无角色实例。只接受 `summary` 阶段且无执行授权的调用。摘要输入只含摘要模板和已核实的来源。发送各批及使用摘要的目标调用前重新核对取消和监测状态。

仓库设置 `development.context.summary_provider=local`，仅将工作台超预算时**新生成的历史摘要**交给[本机摘要模型](local_summary.py)。分类、规划、开发、测试和审查仍走 Codex。预算内或复用合格摘要时不会初始化本机客户端。不会改变桌面 Codex 自身的对话压缩机制。

- [配置入口](../../backend/config/README.md)的 `get_assist_llm("summary")` 与网页摘要共用本机选型。开发流程独立复用 [create_ollama](../../backend/llm/ollama_client.py) 创建的 LangChain 客户端，关闭思考、云追踪、代理和缓存，最后一次使用后释放。业务 `open_llm` 会写业务日志，开发侧因此直接调用官方聊天模型，模型耗时沿用开发链回调。历史以转义后的 XML 作为一条用户消息，禁止工具和执行。
- 生成前按本机窗口的六分之一限制输出和单版摘要，另留 256 个 Token 给聊天模板。输入按剩余窗口和开发预算的较小值限制 XML 的 UTF-8 字节数，使用同一套分批、拆分和原文回拼校验。该保守估算无法证明服务端实际容量。窗口不足、回执模型不符、结束原因不为 `stop` 或调用状态未知时停止，不自动改用 Codex 或重发。见[本机摘要模拟测试](../../tests/test_local_summary.py)。
- 旧配置未指定或显式选择 `codex` 时，沿用 CLI 只读沙箱和超时，禁用 shell、应用、多 Agent、网页搜索，传入空 MCP 配置及 `project_doc_max_bytes=0`。生成新摘要时优先采用 `development.intent_model`。为空时使用标准库 `tomllib` 读取 `CODEX_HOME`（默认 `~/.codex`）下的 `config.toml`，优先取选中配置组的 `model`，其次取顶层 `model`。按既有 Pydantic 模型名约束校验，同次生成各段显式传入同一个 `--model`。无法核实时停止生成，不影响预算内调用或已有合格摘要的复用。
- LangChain 的模型回调无法获知 CLI 默认选择。适配器用 `AIMessage.response_metadata["model_name"]` 返回传入 CLI 的标识，压缩模块核对各段的一致性后入库。该标识只证明请求的模型名，无法证明服务端内部版本。旧版 `codex-cli:default` 记录保留原值，不按现在的配置推测过去的模型。
- 收到执行或审查答复后，如果使用记录写入失败，[路由器](../intent/intent_router.py)仍按该阶段契约验证回执。有效回执保存在原任务的 `interrupted_report`，仅供核查，任务不推进，不自动重试。无效回执不保存正文。摘要已返回、目标尚未发送时发现取消，按原任务版本结束取消。调用超时等结果未知时保留待核实状态。

- 仅在 CLI 正常退出、未报告 `turn.failed` 且读到本次独立结果文件中的非空答复后，才用 `ContextStore.record_usage` 关联本次选用的 `summary_id`。直接复用 langchain-core 1.9.5 的 `CallbackManagerForLLMRun.run_id` 作为调用编号，无回调管理器时才生成 UUID。多次调用同一版本各记一次，可用[双向查询](#上下文存储与追溯)核对。调用有答复不代表结构化回执合格、执行成功或任务已交付。
- LangChain 生命周期回调继续统计运行耗时。回调无法独立确认 CLI 失败事件、答复文件和所用版本，因此在适配器确认答复后登记。未发送、调用失败、超时、丢失答复或空答复均不登记。写入无法确认时停止，可能已有工作区改动，须按原编号核实，禁止自动重试。开发日志及监测事件只展示固定的摘要保存提示，不提供摘要正文或来源。
- 预算或来源不满足要求时，[路由器](../intent/README.md#结果与边界)返回 `error` 和固定原因。验证见[模拟 CLI 测试](../../tests/test_development.py)，包含契约使输入恰好达到预算及超出 1 个估算 Token、只读摘要、取消、异常停机及多阶段追溯。

## 执行监测

已授权执行没有总时限。`subprocess.run` 无法在执行期间按事件停止子进程，[执行监测](execution_monitor.py)改用标准库 `Popen` 和非阻塞管道，同时传入请求、观察进程退出和读取事件。复用[分行处理](event_stream.py)与 [Codex 事件解析](../logger/codex_events.py)，每次调用独立计数，用单调时钟计算静默时长。

- `development.execution_silence_warning_seconds` 默认 300 秒。连续静默达到阈值只记录一次 `execution.silent` 并继续观察。收到有效事件后重新计时。即使一直没有事件，只要进程与通道仍正常就会继续等待。旧版执行时限字段仅供[兼容读取](../../backend/config/README.md#开发专用-codex)。
- 单条坏事件、可恢复的 `error` 和单个工具失败不会中止执行。分类、只读角色或执行角色报告 `turn.failed` 时，即使进程正常退出且有回复文件也不再分派。进程异常退出或执行管道故障会阻止后续角色。执行通道监测失败时结束仍存活的 CLI 子进程并等待回收。
- 暂无数据与写端关闭分开处理。收到 `turn.completed` 后允许关闭事件流并继续等待正常退出。若提前读到 EOF 且没有完成事件，最多等 1 秒核对进程是否正在退出。仍在运行且通道已断开才按通道故障处理。进程已退出时排空管道内的剩余事件，包含没有换行的末行。

## 减少角色交互

需求分析、开发、返修、独立测试和只读审查按已核准的路径和符号，在首轮一起核对互不依赖的实际差异、接口、调用方、用例和相关文档。已知位置可直接查询目标段落。只在本次调用内复用已核实的信息，遇到上下文不全、矛盾或变更时补查。修改与验证分开。

项目经理在[新计划](../roles/prompts/README.md)里合并可以共同验收的测试。已确认的多个测试项照常逐项调用。测试工程师按验收点独立核对已有覆盖，包括本轮新增、尚未被 Git 跟踪的测试文件。仅在明确要求或覆盖不足时按授权补齐用例。必须实际运行测试，开发自检结论不能代替独立验证。单个开发项集中运行，多个开发项分别记录结论，仅在当前测试内合并条件相同且无需重复的检查。返修后仍执行全部独立测试，测试通过后才做只读审查。

[模型适配器](codex_model.py)只向已授权的执行角色提示同轮验证并核对最终差异和文件状态，逐项检查退出状态与实际结果。仅环境兼容且互不依赖、没有共享写入时并行。前项可能改变文件时先等待其完成，需隔离或排障时分轮。要求结构化答复的角色在证据齐全或必须停止时直接提交一次完整回执，不单独播报进度。沿用原有工具事件监测、证据字段、预算和失败处理。不限制模型的响应次数，不自动合并命令。

复用 LangChain 的调用配置、`SystemMessage` 与现有 JSON Schema。锁定版 `ModelCallLimitMiddleware`、`ToolCallLimitMiddleware` 和 `RunnableParallel` 只能控制链内可见的调用，无法将 CLI 内部的多次响应合并。未新增模型、文档检索或外部服务。[模拟回归](../../tests/test_development.py)分别验证独立测试合并与分列、回执、返修和审查。CLI 实际响应次数须另看同题用量。

## 如何判断结果

[路由状态](../intent/README.md#结果与边界)中 `routed` 说明角色已答复，执行请求还要求所有角色报告完成。CLI 退出码为零不足以证明改动已落盘。执行时通过 `--output-schema` 约束回执，权限不足时应说明具体原因和建议，返回 `unavailable`。执行失败、通道故障或回执不完整返回 `error`，可能已产生部分改动，先核查工作区，禁止自动重试。以上两种异常状态的项目命令退出码为 1。

### 减少重复检索

简单任务建议首轮一次发出独立查询，第二轮集中核对缺口。优先用已知位置合查实现、调用和测试。截断、版本变化、冲突或验收缺口可继续补查。此目标不设硬上限，修改、自检、独立测试和只读审查各自保留。

开发与修复通过[交接回执](../intent/README.md#执行回执)提交代码位置和接口信息。复用 Pydantic 序列化契约、同一任务的回执及 LangChain `AIMessage`，仅把本步骤需要的线索作为不可信参考材料，原有上下文预算包含这些内容。输入中的位置不会扩大文档检索范围，不进入公共前缀、工具参数或日志。LangChain 消息历史无法按开发项区分返修版本与独立验证可见范围，因此由编排层选择本轮信息，无需额外文件加载、模型调用或共享会话。见[回执校验](../../tests/test_work_plan.py)和[交接与中断恢复测试](../../tests/test_development.py)。

[模型适配器](codex_model.py)引导开发、修复、独立测试和只读审查从需求文档的 `feasibility` 和任务材料中的 `locations` 获取线索。同一符号优先核实最新开发交接的位置。开发和返修在 `handoff.locations` 优先标出已核实的改动接口、调用方和用例，最多三处。角色独立核对当前实现和全部验收，线索缺失或过期时自行查找。分类、摘要和任务拆分不接收这条检索指令。

沿用 [任务材料](../intent/plan_execution.py) 和 LangChain 的 `AIMessage` 传递一份需求文档，使用 `SystemMessage` 和 `get_buffer_string(format="xml")` 分隔指令与参考数据。定位不授予权限，宿主不据此打开文件或执行命令。CLI 内部自行发起工具调用，LangChain 的检索器和回调不能合并这些调用。此处不新增文档加载、切分、工具缓存或跨角色会话。[模拟验证](../../tests/test_development.py)检查投递范围、转义和隔离。实际节省量须对照同题的响应和工具记录，工具同名不能证明查了相同内容。

Windows 角色优先用 `git grep` 查已跟踪文件，其他文件用 `Select-String`，避免部分沙箱内 `rg` 启动受限。复用 Codex CLI 的 `shell_environment_policy.set`，只对角色子命令设置 `GIT_OPTIONAL_LOCKS=0` 和 `PYTHONDONTWRITEBYTECODE=1`，降低查询时的非必要写入。可写角色另设 `UV_NO_CACHE=1`，用临时目录避开共享缓存写入。LangChain 回调只观察调用，无法设置 CLI 内部子命令环境。实际权限仍取决于沙箱和目录，临时目录不可用时报告受阻，禁止提权或自动重试。

Windows 角色子进程单独传入 [`allow_login_shell=false`](https://learn.chatgpt.com/docs/config-file/config-reference)，让 [PowerShell 不加载个人配置](https://github.com/openai/codex/blob/main/codex-rs/core/src/shell.rs)。避免 Conda 等启动脚本的拒绝访问提示混入工具输出，原有沙箱和授权保持不变。分类和摘要调用仍禁用 shell。

可写角色的 Windows 指令沿用[项目测试临时目录](../../tests/README.md#测试临时目录)。pytest 使用默认隔离目录和 `-p no:cacheprovider`，独立脚本禁止把临时路径指向项目根目录。LangChain 回调无法控制脚本启动前的路径选择，pytest 内部由项目钩子核对。

Windows 下验证写入时，使用继承项目目录访问权限的独立测试仓库，检查目标文件内容和其他文件是否变化。Python 的 `TemporaryDirectory` 可能创建仅所有者可访问的目录，即使启用了 `:workspace`，沙箱仍会收到拒绝访问的错误。
