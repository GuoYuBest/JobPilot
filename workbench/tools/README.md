# 工具管理

## 测试失败与修补复验

组合检查与单项测试按锁定版本 pytest 的失败记录顺序核对行级回溯和短摘要。总数、位置或函数范围不符时，不把其他用例的出错行归给该节点。缺少可核实的出错行时，可用已授权的测试定义起始行作为排查入口，明确标注该行并非出错行。交叉调用导致帧错位时，GP 也按未确认处理。

测试函数内唯一且顺序相符的帧可与错误行核对，提示 SQLite 异常类别或未抛出预期异常。多项失败时还须从该节点的短摘要核实提示类别，长名称挤掉类别时省略提示。复用既有符号索引及 pytest 输出，不读取额外文件，也不发送参数值或异常正文。这些提示仍属未定位，不能据此认定缺陷、抵扣失败或向 GP 提供新证据。

参数化用例按每次失败出现的顺序分别核对，保留不含参数的测试节点。只有同一函数的失败均为参数化 FAILED，全部帧的位置与该函数的失败顺序吻合，且错误行、回溯与现有摘要一致，才附加参数化排查行号和可核实的固定类别。省略参数 ID、参数值、比较关系和异常正文。存在混合节点、重复 ID、外来帧或不完整回溯时整组不提供这些线索。即使只有一个参数失败，也保留未定位状态。

普通测试有排查入口但缺少函数内回溯时，在所有详情末尾汇总本批可核实的异常类型和次数。复用参数化测试的逐帧核验，排除交叉帧、参数化、未知和环境异常。只统计白名单类别，不归因到用例或源码，不读取回溯中的其他路径，不改变复验和 GP 资格。单项和组合回执空间不足时优先保留原详情。

显式运行一个普通测试函数或类方法时，若唯一的 FAILED 短摘要与完整可信的回溯匹配，排查入口可附经核实的白名单环境异常类别。短摘要裁剪正文时须保留完整类别和冒号，且裁剪前缀要与回溯一致。入口仍标为「未定位」，类别只用于排查环境，不提供修补复验依据。以整文件为目标、批量、参数化或 setup 报错时不添加这项提示。

[run_tests](check_tools.py) 在沙箱内复用 pytest 短摘要、行级回溯和 [Python 符号索引](../retrieval/code_index.py)，核对获准测试文件中对应函数的位置。失败节点保留原行，按序号附行号和白名单类型。断言只附安全比较关系或布尔、空值，不输出任意值、参数、异常正文和绝对路径。参数化、歧义或缺少可靠位置时不猜测。环境异常和未定位诊断不能证明缺陷。[组合检查](agent_tools.py)保留首个失败，[GP](gp_workspace.py) 仅传递原节点摘要。LangChain 工具回调无法核对 pytest 目标和原生补丁签收。

[验证证据](execution_evidence.py)仅为同轮后端开发追踪已签收且逐项定位的断言失败。只允许更新原范围内的生产 Python 源码，修改测试、穿插命令、补丁身份不明或签收缺失都不能解除失败。须在修改后完整通过 `verify_python`，覆盖原组合源码、补丁源码、原测试目标并显式列出各失败节点，最多八项目标。单节点同样核对 pytest 的逐项通过记录。后续改动使复验失效，多次失败逐笔核对。不会自动重跑或改写首次失败事件，独立测试、审查与返修上限不变。见[脱敏与定位](../../tests/test_check_tools.py)、[签收和复验](../../tests/test_execution_evidence.py)。

[本机采集](../capture/README.md)按调用复用 [首包与搜读计量](read_metrics.py)。仅保存汇总计数，沿用工具权限、结果校验与覆盖分类。完整重查须另由 CLI 确认。

## 独占定位的补读范围

[评测作用域](evidence_scope.py)只在当前副本传递宿主核准的目标路径和可选参考文件。新建文件不伪造已跟踪定义，写入后仍经 [ReadGate](evidence_gate.py) 核查 Git 变动，未列出的符号不能按名补读。

交接材料本身不增加权限。仅当[角色选材](../context/role_evidence.py)复核并在当前输入中列出位置时，才把它计入本角色补读范围。每次重新生成，上一角色的允许列表不直接沿用。未列符号仍拒绝按名补读，已列文件的整文件、行段检查沿用原规则。

[请求作用域](evidence_scope.py)只在显式 SWE 实验内生效。[附加检查](evidence_gate.py)与原角色工具白名单取交集，注册和执行均检查。保留 Git 核查、原有验证动作和 `read_batch`，禁止搜索、通用命令和自行查找符号。仅可读本角色坐标中的文件、本次 Git 变更文件及原授权文档。源码按符号读须为已列限定名，也可按路径或行段补读。续读仍须原角色签发的有效编号，宿主变动预读、审查复核及原沙箱校验继续生效。

沿用 LangChain StructuredTool、Pydantic 和现有回执。通用工具参数校验不掌握本轮 Git 状态、定位范围和续读归属，因此由宿主额外校验。实验仅记录每批读取请求的首个拒绝原因枚举，不记录路径、符号、正文。工具边界不能证明合法测试或补丁的具体意图。

## SWE 搜读统计

[请求计量](read_metrics.py)只在新工作台评测中按角色汇总模型发起的 `read_batch`、`inspect_code`、`search_code`。每个回执计一次，搜读合用也只计一次。选择器和资料按请求项计，表示请求范围，不能证明模型读过。复用 [_split_item](source_tools.py) 和[测试文件规则](../retrieval/index.py)做词法分类，不读取磁盘。续读不反查编号对应的路径，资料记为未知。项列表缺失或数量越界只记一个未知项。搜索范围与自动展开不算显式读取项。

复用 [decode_reply](tool_reply.py) 的首个错误码、空结果和结构化缺口。失败批次可能带有局部正文。截断按调用计，原因按段计，缺少结构化段时只记一个未知原因。错误和截断可能重叠。不分析正文中的标记，不保存参数、路径、查询、编号或输出。LangChain 工具回调看不到工具外拦截和宿主筛选后的回执。核验见[驱动测试](../../tests/test_swe_driver.py)和[归档测试](../../tests/test_swe_eval.py)。

JP-001 实际策略的两组与 JP-002～005 的独占组还用同一计量器关联当前角色的首轮源码和后续显式读取请求。每次调用只在内存中保留当前源码片段的限定名、行区间和展示状态，新调用替换旧坐标。归档按角色累计，详见[首轮源码统计](../evaluation/README.md#按角色核对搜索与读取)与[回归测试](../../tests/test_read_metrics.py)。LangChain 回调和 Token 估算无法判断哪些定义实际装入了首轮消息。

[点名文件的混合召回](../retrieval/README.md#文件内混合检索)由宿主检查公开任务绑定和可公开的源码范围，只在已核验的同一文件中补充候选。未提供回调的调用方沿用原流程。

[预检索](retrieval_scope.py)为独测和审查已选中的源码片段提供本次调用的文件摘要。只对已读取的内容按 `read_text` 的换行约定计算，供[上下文装配](../context/README.md)核对相同版本，不改变工具权限和读取计划。LangChain 的切分和消息合并无法核对文件版本，沿用现有沙箱摘要算法与标准库。

[工作台目录](../README.md) · [标准工具](#标准工具)

定义工具参数、授权检查、执行与结果校验，合并可独立完成的只读查询。

### 普通工作台的角色选材

[预检索](retrieval_scope.py)在请求锁内复用 [Gemma 角色选材和交接补选](../context/code_map.py)、LangChain 消息模板、Ollama 客户端和严格编号校验。D 和 E 同时开启时共用一次模型选择。主定义保留，规划、开发、独测和审查各选零至三个关联，前后端共享开发组。相同快照共享一次角色选择。仅以当前角色可见的结构化交接与候选相交，最多八项，按相同缺口复用补选。只回传限定名卡，不传交接正文。空选生效，模型失败时本快照保留静态线索，不重试。取消、监测中断或结果未确认时停止。模型调用后重验清单和内容，变化则放弃该批，下一角色按新快照处理。通用检索器不能核验项目权限、Git 文件指纹和角色可见范围。见[离线回归](../../tests/test_workbench_selection.py)。

单开 D 时由 Gemma 选出共享关联，再按原角色规则安排。单开 E 时模型仅在各角色静态选材的并集和已核实的前端坐标内分配证据。F 可独立补选当前角色仍缺的交接位置，无缺口不调用。关闭 F 时沿用已有交接位置优先级。

### Gemma 筛选长搜索结果

[Gemma 评测](../monitor/backend/README.md#gemma-评测)分开展示筛选决策、CLI 原样确认的回执估算和同会话同参重查。筛选适配器复用同一候选选择器并标明调用用途，不改变工具输入、权限和结果契约。

在系统设置勾选 C「搜索结果精简」后，普通 Codex 工作台请求和使用 `--runtime-policy` 的隔离工作台评测中，项目经理、前端和后端开发角色可共用一次额外的[搜索筛选](search_delivery.py)。关闭后沿用原回执，测试、审查、固定评测、直连和其他工具不参与。预检索和长结果筛选均复用[范围预检](retrieval_scope.py)，点名源码时区分字段类型限制和读取限制。两者各自限次，共用[列全要求识别](../retrieval/query.py)。失败不重试。

- 只处理成功、未脱敏、未截断的普通字面检索。`search_code` 或 `inspect_code` 的搜索段至少 2400 字符，跨 2 至 8 个已跟踪的公开非测试源码文件。跳过符号检索、自动展开、逐对检索、明确要求完整列举和无法确认范围的任务。含错误、缺口、续读或不可解析段落时原样交付。
- [解析器](search_selection.py)从原回执提取路径和命中行号。本机模型只接收当前任务及这些坐标，用[既有选择器](../models/query_features.py)返回至多三个文件编号，不接收工具参数和源码正文。程序按原顺序保留选中文件的命中与邻行，其他文件列出路径和命中行号。`inspect_code` 点名段原样保留。编号无效、模型不可用或连同缺口说明和 JSON 封装节省不足 1000 字符时，保留原回执。两个阈值是初始取舍，尚未验证实际任务净收益。
- 已筛选的回执标记 `truncated=true` 和首段 `search` 缺口。用相同参数重查可按当前授权和文件版本取未经筛选的结果，仍受原工具上限约束。也可按坐标用 `read_batch` 核实。缓存和沙箱读取质量统计保留原始回执，工具完成事件按实际回传内容估算大小。筛选事件只记录结果类别、角色、耗时及选中文件数。
- 对已启用的普通请求和实际策略评测，按每次未进入模型筛选的搜索记录首个[跳过原因](../logger/retrieval_metrics.py)及角色。复用回执解码和同一解析器，混合搜读仅用搜索段判断长度。范围核验中止后只按工具名统计同批剩余搜索。已尝试的模型失败或未采用结果单独统计。LangChain 的模型回调看不到调用前的这些判断，日志不保存查询、路径、回执正文或工具参数。

复用 LangChain StructuredTool、ChatPromptTemplate、ChatOllama 及原有严格编号校验、Git 授权、只读缓存和[缺口编码](read_delivery.py)。通用检索器、切分器和消息裁剪无法核对这些工具的路径、行号、段号与共享回执，不增加文档加载、HTML 解析、模型或回调依赖。见[筛选边界](../../tests/test_search_selection.py)和[实际交付与重查回归](../../tests/test_swe_driver.py)。

### Gemma 精简补读、差异与测试回执

在工作台 Codex 的 `gemma_code` 策略中勾选 G 后，[会话驱动](../models/swe_driver.py)在标准工具返回、权限与监测核验完成后，调用[工具材料选择](material_delivery.py)。实际策略评测含 JP-001 独占组沿用这一处理。固定评测、分叉和审查员保留原文。沙箱和缓存仍保存原结果。没有可删内容，或结果为空、失败、遮盖、截断、带续读编号时保留原件。模型只选[候选序号](../models/material_selection.py)，无效答复、超时、取消或监测中断时停止，不自动重跑测试。

- `read_batch` 和 `inspect_code` 的代码段最多提供 24 个候选块。保留搜索段、文档、段号、定位、首尾行、关键控制流及其邻行。Python 用标准库 `tokenize` 识别跨行条件，分词失败保留该段。标签不明、含段间引用或续读请求时不删减。发生省略时标记受影响的段为 `[序号 truncated]`。
- 为减少短片段省略后重查原文的机会，G 选材后用 [estimate_output_tokens](../logger/swe_tools.py) 比较原件与候选副本的 `contentItems[0].text`。复用 LangChain Core 的 `count_tokens_approximately`，计入序列化和省略提示开销。净减少至少 32 个估算 Token 才交付精简版。低于门槛时返回原件，采集开启时记录已调用但未采用（`unused`），不登记精简签收。该门槛只用于代码补读，不改变 Git 差异或测试回执，也不代表实际模型用量或整题收益。
- `git_diff` 只允许省略差异块中以空格开头的上下文，保留状态、文件头、区间及全部增删行。两类工具均标出 `… [truncated]`、省略行数和重查提示，外层 `truncated=true`。选材省略不签发分页编号。同一次角色调用内用相同参数可重新核对当前原文，仍执行原有授权、快照和分页检查。省略部分不能视为已核实。
- `run_tests` 的原始 pytest 日志仅在沙箱内处理。仅当多个测试目标与成功回执逐项一致时，才可将重复的目标名替换为本次 `path` 列表中从 1 开始的序号。保留通过数，失败、跳过、单目标和已有四步摘要的 `verify_python` 均不改写。不会为补充材料重跑测试。

[执行证据](execution_evidence.py)用宿主原件核对测试目标、计数和差异坐标，用实际发送的 JSON 摘要核对签收。工具精简量仅在 CLI 成功回显相同内容后登记。复用 `StructuredTool.invoke`、`decode_reply`、`encode_read`、`iter_check_targets` 和现有脱敏。LangChain 的 `ToolMessage`、`trim_messages` 和 `PythonCodeTextSplitter` 不提供 Git 行前缀、测试目标或 CLI 回显核验。见[工具交付回归](../../tests/test_material_delivery.py)。

### 审查覆盖

审查使用 `git_diff(include_status=true)` 核对允许清单内的现存文件。对完整状态中的已跟踪文件，须逐个获得未截断、未遮盖的 Git 文本差异块，允许单文件补查。未跟踪文件逐个用 `read_batch` 单传文件路径核实全文。同一只读批次并行取得的全文与首份状态一起登记，早于该批的无清单读取不补记。后续清单变化或原生命令使旧证据失效，二进制、无法补齐或无可见改动应报受阻。

普通工作台的只读审查遇到全局差异截断时，宿主按完整清单逐文件读取已跟踪差异，再核对清单。单文件沿用 4,000 字符上限。差异及清单齐全且在 8,000 字符批次上限内时，宿主通过原工具调用交付带 `review_bundle` 标记的完整差异，CLI 仍须回显实际交付的正文。状态变化、片段缺失或超过批次上限时沿用逐文件补查与阻塞规则。该标记只由普通工作台的审查宿主生成，沙箱、其他角色和评测沿用原回执契约。

仅在原始签收与覆盖齐全后，宿主在原只读沙箱内用 `git_status`、逐文件 `git_diff` 和单文件 `read_batch` 复核清单、已跟踪差异及未跟踪全文。按既有批次上限执行，每批前后检查取消、超时和监测。复核失败或摘要变化不放行，复核不能补签。摘要只保留在本次调用内存中。计时纳入只读沙箱，不消耗模型响应或续读编号。沿用 `decode_reply` 与原样签收，LangChain 的工具成功事件无法证明返回范围和版本。见[执行证据回归](../../tests/test_execution_evidence.py)和[批次回归](../../tests/test_swe_driver.py)。

### 检索命中后自动阅读

未知位置时可用 `search_code(query="get_agent", auto_read=true)`，兼查已知位置则用 `inspect_code(query="get_agent", items=["workbench/agents/README.md#角色注册"], auto_read=true)`。只接收单个字符串，可限定路径、整词，不与非零邻行、逐对查找或符号检索组合。默认仍为原字面检索。

对当前授权范围内的唯一 Python 定义展开正文并保留引用，其他唯一行取最内层定义、Markdown 章节或邻行。有歧义、搜索未完成或涉及锁文件时保留字面结果。自动正文占搜索段预算。仅在搜索段完整、点名段完整且原文可见时移除重叠邻行，保留命中行和原行号。点名项仍按原分段规则核对并可续读。复用 StructuredTool、[同一快照与 AST](source_tools.py)、标题及分段预算，LangChain BaseRetriever 和 PythonCodeTextSplitter 无法确认源码授权或同名歧义。见[搜读回归](../../tests/test_source_tools.py)与[缓存隔离](../../tests/test_tool_cache.py)。

`inspect_code` 和 `read_batch` 超出整批预算时先尝试无损去重。同文件的连续编号行可引用前段已完整展示的原文，自动展开的邻行可由同一快照中点名的正文覆盖。只有整批去重后能放下才采用，保留命中行、空项和原段号。遇到错误、遮盖、截断标记或去重后仍超限，按原始选段分页。沿用同一套分段和引用逻辑，LangChain 的消息裁剪无法核验行号和续读范围。

[代码梳理实验](../context/README.md#评测前的代码梳理)复用公开题面绑定、可读清单和快照。LangChain 检索结果不能证明文件仍有效，故[预检索](retrieval_scope.py)核对副本、候选和文件摘要后才按角色排序。缓存不提供读写权限，失效时使用当前检索结果。日志仅按角色记录选中片段中匹配缓存的文件数，准备片段不代表已发送。

工具只在宿主授权范围内操作。角色建议和检索结果不能扩大读写范围。

两个合并读取工具的 `items` 均优先使用 `目录/README.md#完整标题`、`文件:符号` 或 `文件:起行-末行`。标题重名时核实当前行段，标题改名时重新定位。裸路径仍请求整文件，仍受批次上限约束。沿用 LangChain StructuredTool 和[现有选段及续读](source_tools.py)，没有隐式改写参数或额外调用。见[公共工具说明回归](../../tests/test_agent_tools.py)。

## GP-001 和 GP-002 评测副本

[GPWorkspace](gp_workspace.py) 仅供宿主在当前 [evaluation_workspace](../models/codex_workspace.py)
创建的临时 Git 副本中使用。按请求复用同一实例，每步前后检查授权与文件快照。资料限于答卷模型、
业务调用位置、公开构造样例和公开用例。宿主按题目选定一种 `Run(_Record)` 编辑方式，
同一实例不能混用。两题各在自己的副本创建 `tests/test_gp_run.py`。模型不能扩大路径范围、指定命令或测试目标。
拒绝占用已有测试、链接、额外顶层操作
及未允许的调用。修复时先核对上轮文件，再从初版重新生成源码，审查展示相对初版的两份差异。

GP-001 的 `apply_additions(field, tests)` 仅接受一行新增字段声明与逐行的独立 pytest 函数。
字段声明只允许简单内建类型、常量和直接使用常量参数的 `Field`。宿主按初版 AST 在最后一个字段后插入声明，原有校验原样保留。

GP-002 的 `limit_catalog()` 复用 [parse_symbols](../retrieval/code_index.py)，核对六个公开文件的真实符号后返回目录。
模型每次从中选择一到四个不同路径，`read_limit(paths)` 按所选顺序提供初版源码片段和原行号，每批至多 14 KiB。
资料包含模型、API、存储、评测入口和两份公开测试。返修时另读当前差异。LangChain 的 BaseRetriever
和 PythonCodeTextSplitter 不能校验授权快照或保证原始符号边界。

目录首次解析的初版片段仅在本次副本实例内复用。`verified_catalog()` 在下一角色选材前重新核验授权和全部已读文件。角色仍独立选择，复用不传递判断和验证结论。每批按原顺序、白名单和字节限制返回，修改后的实际差异独立读取。见[初版复核与失效](../../tests/test_gp_workspace.py)。

模型通过 `apply_limit_patch(path, before, after, tests)` 指定相对路径、初版及修改后的完整单行声明和测试。
宿主核对初版 `Run.sdk_version` 的唯一字段、类型、构造和原有上下限，复用 `apply_limit` 按 AST 的 UTF-8 字节位置
只替换 `max_length` 数字。输入限制为 1 到 256 之间且有变化的整数，是否满足题面由独立评测判断。

宿主复用公开构造样例，预置 pytest、ValidationError 和 `_payload(**changes)`。
夹具只取已设置的数据，固定示例编号为 `current` 后再按传入参数更新。片段不合规时仅反馈
类别和片段内行号。宿主校验两份完整文件后再写入。

复用 [read_snapshot](file_snapshot.py) 和 [仓库检查](tool_scope.py)。LangChain 的文本切分器
不能确认 Python 类边界或校验可执行语法，故用标准库 AST 和编译检查限定改动，用 difflib 包含未跟踪
的新测试。静态检查只约束提交形态，宿主不执行作答代码。验证通过 [call_tool](agent_tools.py) 复用
LangChain StructuredTool、关闭网络的验证沙箱和 [run_tests](check_tools.py) 双目标通过记录。
固定执行新测试及 `tests/test_quiz_eval.py::test_only_questions_reach_model_and_no_telemetry`。
GP-002 独立验证 `verify_limit(tests)` 同时增加第三个目标 `tests/test_gp_verify.py`，独占创建，
结束或取消时核对文件身份及内容后清理，保留开发补丁原样。GP-002 每条方案对应一个独立测试函数，
完整通过数须等于开发测试函数数、一个既有回归和本次独立验证函数数之和。
仅接受完整通过计数。明确的 pytest 用例失败可反馈，超时、跳过、截断、缺证和副本变更均停止。
见[隔离与回执测试](../../tests/test_gp_workspace.py)。

## Gemma 角色工具

[GemmaTools](gemma_tools.py) 每次角色调用单独创建。目录由 [tool_specs](agent_tools.py) 的当前角色权限、参数契约和固定子集生成。可用的只读动作包括 `read_batch`、`inspect_code`、`search_code`、`git_status`、`git_diff` 和 `check_diff`。项目经理没有后两项。手动 Gemma 只给已授权的单独测试角色开放 `run_tests`。宿主用 `--test-target` 确定本轮可用的文件或节点，工具拒绝扩大范围、重复运行和额外参数。不提供通用命令或写入入口。

沿用 `call_tool`、LangChain `StructuredTool.invoke`、原沙箱及[回执校验](tool_reply.py)。模型收到 `ok`、`empty` 或 `error` 的 JSON，正文按原规则遮盖并沿用下方各工具的上限。参数错误或确定的测试失败保留错误码。结果未知、验证回执截断或监测中断时停止。本次授权的全部目标逐项通过时，`has_verified` 才成立。失败后其他验证成功也不能恢复通过状态，空白检查不能替代测试。

LangChain 的 `render_text_description_and_args` 接收完整工具实例，无法直接展示已核准的沙箱契约子集。工具回调只覆盖沙箱内的函数执行，宿主在调用前后检查授权和监测，复用[白名单日志](../logger/README.md)和固定错误标签，记录耗时，不记录参数与结果正文。见[模拟回归](../../tests/test_gemma_tools.py)。

## 角色执行证据

本轮可见改动路径可附最多三处相对 HEAD 的 `head_hunks` 差异定位，详见[角色交接](../workflow/intent/README.md#角色输入与验证证据)。

[collect_evidence(role)](execution_evidence.py) 按本轮请求和角色隔离。只允许绑定一个实际使用标准工具的 [App Server 会话](../models/swe_driver.py)。退出后 `snapshot()` 返回冻结的 `VerificationEvidence`。未绑定时返回 `None`，包括非标准通道、纯模拟答复和另有验证规则的 Gemma。已绑定但没有完整结果时不能证明通过。

- 宿主复用 [decode_reply](tool_reply.py) 和 [pytest 目标校验](check_tools.py)。只有 `run_tests` 或四步完整的 `verify_python` 返回全通过记录，且对应完成事件确认成功、内容匹配时，才累计 `tests_passed`。失败、缺项、跳过、截断或确认不符时不保留通过目标。`verified_targets` 仅列去重后的相对测试文件名，不能据此推断文件内所有用例都已执行。
- 失败同样须核对签收。仅当 pytest 退出码为 1、失败摘要无混合错误或跳过、失败节点与实际目标及工具上限相符，且 CLI 确认对应失败时，`has_test_failure` 才成立。环境故障、未执行测试和结果不明不能据此返修。补丁或原生命令会清除此前的测试失败依据。签收歧义、验证摘要不匹配或会话未完成时，`is_confirmed=false`，该角色本轮后续成功也无法恢复。
- 后端开发同轮调用 `verify_python` 时，若预检通过、Ruff 或 mypy 返回 `check_failed` 和退出码 1、诊断位置属于本次源码范围、后续步骤明确未执行，宿主记录一次已知失败。它不提供 pytest 证据，也不触发重试。失败后须成功修补至少一个对应诊断文件，并在最后一次修改或命令后完整通过覆盖原源码和测试目标（含节点）的 `verify_python`。每次失败单独核对，签收全部匹配后，最终 `failed` 只计仍未解决的失败。首次工具失败仍保留在监测记录中。宿主复用[组合步骤与目标校验](check_tools.py)，仅在本轮内比对范围，不把诊断和节点写入快照。
- 原生补丁或命令开始和结束时均清空先前测试与差异读取证据。通用命令、退出码或模型文字均不能证明测试通过。`changes` 计成功补丁数，`changed_paths` 只取本轮补丁与后续 `git_status` 或 `git_diff(include_status=true)` 完整可见状态的交集，缺少状态时留空。`diff_read` 只证明本轮成功调用了 `git_diff`，截断时仍须分段核查。

LangChain 的 StructuredTool 回调看不到 CLI 原生补丁及宿主签收，保留标准工具原授权和沙箱，在同次收包时核对。最终复核会查询本地 Git，不增加模型调用。原参数、节点、命令、正文及签收指纹不进入持久化证据。见[离线协议测试](../../tests/test_execution_evidence.py)。

## 标准工具

[工具正文上限](tool_reply.py)按脱敏后的字符数计算。`read_batch` 与 `inspect_code` 各 8000，`search_code` 的字面和符号搜索均为 6000，其他工具仍为 4000。JSON 封装和转义不计入正文预算。按工具名核对沙箱和复用结果，按整行或分段截断时即使不足上限也可能标记 `truncated`。复用 LangChain `StructuredTool.invoke`、现有分段和 Pydantic 回执校验。`ToolMessage` 和 `PythonCodeTextSplitter` 无法验证工具权限、当前快照与各段截断标记。见[上限及脱敏](../../tests/test_agent_tools.py)和[回执边界](../../tests/test_tool_reply.py)。

[搜读质量](tool_cache.py)按角色记录上述三种工具的成功返回次数，包含空结果。截断率按明确截断标记计算。有效覆盖率指非空且未截断的返回占比，无法衡量对需求的语义覆盖。重复读取率以同一调度会话、工作区及工具的归一化查询键为准，从第二次成功返回起计入，包含同批和跨角色调用。重复与截断可重叠，文件变化后的必要复读也计入。失败沿用原统计。只在会话内保留查询摘要用于去重，持久化仅保存计数，旧任务或无有效样本时不补零。LangChain 的缓存命中与调用回调无法判定这些查询是否相同。见[缓存计量](../../tests/test_tool_cache.py)和[调度回归](../../tests/test_dispatch_monitor.py)。

宿主将预检索命中的 Python 定义与本次内存快照中的 AST 名称、首尾行逐项核对。项目经理优先看调用关系，开发可从已解析的同文件引用补一个直接依赖，测试优先看用例，审查优先看接口和调用方。只对明确命中或部分命中准备片段，歧义检索仅提供坐标。若有[同名建议](../retrieval/README.md#同名定义的核实顺序)，角色在预算内优先看到主建议及同名备选，仍须核实。TypeScript 保留坐标和接口提示。沿用 [parse_symbols](../retrieval/code_index.py) 和[首轮片段过滤](../context/source_context.py)。LangChain 的 BaseRetriever 不能核实当前可读清单及原始行号。只复用检索坐标，每个角色从本轮已核验快照选取内容，不发起额外模型或动态工具调用。

[首轮资料](../context/source_context.py)在已监测、启用标准工具的工作台角色调用中尝试[预检索](retrieval_scope.py)。宿主向[检索模块](../retrieval/README.md)提供清单内已跟踪的工作台 Python、监测台 TypeScript/TSX 和公开测试快照。点名文件还须匹配可读清单，明确限制范围时跳过扩展。源码坐标、接口、补查提示和既有点名片段共用 1800 字符预算。出现缺口由本角色按权限补查。LangChain 的消息组装不核验 Git 文件身份，因此沿用工具清单和文件快照。

[开发配置](../../backend/config/README.md)启用后，普通工作台和 SWE 工作台由[适配器](../models/codex_model.py)在同一次角色调用中使用 [App Server](../models/swe_driver.py)。在本机 codex-cli 0.178.0-alpha.5 验证了实验协议 `thread/start.dynamicTools`，用 `jobpilot` 命名空间接收 `item/tool/call`。不部署 MCP 服务，不改全局配置。普通工作台保留模型配置，SWE 默认核验校准模型。两者均核验固定的 `low` 档位。协议、监测或回执不匹配即停止，不自动重发。

标准工具共 20 项。每个角色只注册下列子集，调用也按这份名单校验。共同的五项为 `search_files`、`search_code`、`inspect_code`、`read_batch`、`git_status`。差异检查指 `git_diff`、`check_diff`。Python 验证指 `run_tests`、`run_lint`、`type_check`、`verify_python`，仅在有执行权限时提供。

| 角色 | 共同工具以外的能力 | 最多项数 |
|---|---|---|
| 项目经理 | `find_symbol` | 6 |
| 后端开发 | 差异检查、Python 验证、`find_references` | 12 |
| 前端开发 | 差异检查、`check_path`、有条件的 `verify_frontend` | 9 |
| 测试工程师 | 差异检查、Python 验证、有条件的 `verify_frontend` | 12 |
| 代码审查 | 差异检查、`find_references` | 8 |

[工具注册](agent_tools.py)先过滤角色及写权限，再把共同五项放在前面。其余已授权工具使用 `deferLoading=true`，模型可以通过 Code Mode 的 `ALL_TOOLS` 发现并在同次调用中使用。保留工具定义、参数校验、监测和独立验证。LangChain 的 StructuredTool 负责执行，无法指定 CLI 如何呈现动态工具。[注册测试](../../tests/test_agent_tools.py)核对五个角色的共同定义与专属名单，[协议测试](../../tests/test_swe_driver.py)核对延后呈现的验证工具仍须经过原授权与回执检查。

本机 codex-cli 0.178.0-alpha.5 的离线对照使用空临时配置、虚构输入和本机模拟 Responses 服务。仅调整注册顺序时，CLI 在工具说明中按名称重新排序。延后呈现专属定义后，五个角色请求的首项工具定义相同。逐角色模拟一次专属调用并核对返回、工具名单及原协议编号。升级后可用 `app-server generate-json-schema --experimental` 检查 `DynamicToolNamespaceTool` 是否仍支持此字段，并复测。只比较内存中的工具及消息内容，不持久化原始请求。输入长度和公共前缀均不代表实际缓存命中，复测看同题 `cache_calls` 的首响输入与命中、后续轮数和最终判分。

### 监测台前端验证

`verify_frontend()` 仅用于[入口明确授权全量验证](../workflow/README.md#标准工具)的监测台前端开发、返修及覆盖对应验收编号的独测。宿主逐步核对当前请求、角色、计划项、执行权与监测，排除只读、分叉、独占定位和评测。调用者不能指定路径、命令、环境、步骤或用例。仅授权个别用例时不得调用。复用 StructuredTool、Pydantic、现有验证沙箱和签收校验。LangChain 回调无法核实进程隔离、工具链和实际构建产物。

[固定入口](frontend_check.py)按顺序在独立沙箱中执行[逐文件测试、严格类型检查](frontend_tests.py)和[内存构建](frontend_build.py)。各步前后核对前端文件内容、依赖文件大小和修改时间，排除顶层 dist，拒绝链接跳转和不支持的配置。依赖仍以受信本机安装为前提。只签收同一版本的三步摘要，遇失败、取消或结果不明即停，不重发。详见[环境限制](../monitor/frontend/README.md#受限环境验证)及[入口测试](../../tests/test_frontend_check.py)。

### 截断与续读

[读取宿主](agent_tools.py)对版本摘要等不能参与普通清单缓存的组合搜读，以及旧指纹核查异常后的合法读取，仍在同一分页上下文内执行一次。保留缺口，不生成可复用缓存戳。续读预检异常仍拒绝。拼接候选超过总预算时交还沙箱从原快照分段，同参回放须为当前角色重签编号。复用 StructuredTool、既有回执校验和 ContextVar，LangChain 的 BaseCache.lookup 不提供当前角色授权、源码坐标或快照核查。

[后续搜读](read_delivery.py)按每个编号签发后的首批搜读统计。同批重发同一编号只记一次。只在当前角色同一项目内比较成功请求，优先处理同编号续读、同文件显式行号相交、同文件其他读取。其余按其他读取、仅搜索、全部失败归类，结束前没有后续搜读单列。Git 与验证不参与。只根据请求范围判断关联，不能证明已经取得所需原文。未用编号不会触发额外读取或扩大权限。见[续读回归](../../tests/test_read_delivery.py)。

[分段预算](source_tools.py)先扣标签、空项、错误与分隔符，按短段优先分配，按请求顺序返回。短段在当前均额的 115% 以内可借用余额，但后续段至少保留初始均额的四分之三。单段独占也不能越过工具总上限。[分页](read_pages.py)优先保留完整首尾行，中间标出省略的实际行区间。搜索保留完整前缀并提示缩小范围。

- [工具回执](tool_reply.py)的 `gaps` 按段号标出单段超限 `file`、批次挤占 `batch`、检索过长 `search` 或独占预算也放不下的单行 `line`。段号从 1 起，组合搜读首段为检索。只展示文件的原行号，跨文件检索结果不提供源码坐标。截断段字符数按分段器收到的内容和保留的原文计，不含省略提示，搜索已受扫描上限约束。
- [角色宿主](read_delivery.py)给可续读文件区间签发一次性 `next_reads`。例如将返回的 `id` 单独作为 `read_batch` 的唯一一项，可加 `:120-140` 只补缺口中必要原文。成功后剩余区间换发编号。编号仅用于 read_batch，不能作为 inspect_code 的文件选段。区间越界会提示当前允许的起止行，原编号仍可用。缓存仅存原始回执及内部定位，不缓存角色编号。只请求超长单行导致零行返回时，报告超限并消费原编号，其他行按原路径定位。混合批次有错误时不签发编号，必要项须单独重查。失效、无进展、达到额度或没有编号时，缩小范围重新定位，不能用缺失内容完成核验。不会自动追加工具或模型调用。
- [续读登记](continuation.py)用 ContextVar、Lock 与 secrets 隔离工作目录和角色调用。每角色最多 128 个在用编号、64 次续读，原缺口及其分支共用 8 页和 64,000 正文字符上限。每次重走原选择器和当前沙箱授权，核对完整源码摘要，变更后拒绝接续。只从已核实片段计算行号，正文中的控制字样不授予权限。角色退出即释放。
- 监测的 `read_recovery` 区分按段的截断次数和按请求的续读次数。未补齐数为签发数减已替换或完成的编号数，包含按需未读和失效。重复字符按引用压缩前的工具原文统计，相同查询且整段正文相同才计入，不代表实际发送或可节省的输入量。续读正文用 LangChain `count_tokens_approximately` 扣除空消息估算，不含元数据，不能作为实测费用。
- 复用现有 StructuredTool、Pydantic 回执和只读快照。LangChain 的 PythonCodeTextSplitter、MarkdownHeaderTextSplitter、BaseRetriever、BaseCache 和 InMemoryStore 不同时提供原行号、按角色单次消费及当前权限复核。见[端到端补读](../../tests/test_read_delivery.py)、[并发和额度](../../tests/test_continuation.py)与[行区间复用](../../tests/test_source_reuse.py)。

### 固定组合与复用边界

- [等价查询](source_tools.py)与沙箱共用 `normalize_path` 和读取项解析。检索路径、`read_batch`
  和 `inspect_code` 的文件部分可以使用等价的相对路径、分隔符或根内绝对路径。读取顺序、
  行号提示、符号名、章节原文及配对关系保留。无效参数仍按原请求判错。归一化只用于同批合并和
  [请求内复用](tool_cache.py)的键，跨角色仍核验当前工具授权、Git 清单和实际读取内容。
- [只读批次](agent_tools.py)中多个不同请求对同一文件执行检索和读取时，仍逐项核对身份并读取快照。
  同路径且完整正文相等才复用行列表和 [parse_symbols](../retrieval/code_index.py) 结果。一次性沙箱在组结束时清空，
  [调度内只读会话](#本次调度内的分段复用)在调度结束时清空。LangChain 的 `RunnableLambda.batch` 负责调度独立组，
  `StructuredTool` 负责工具调用，两者不核验查询等价性或文件内容。组内解析复用不计入 `read_counts()` 命中。
- 离线复核使用 `uv run --locked pytest -q tests/test_tool_cache.py::test_role_batch_replay`。
  [固定样例](../../tests/test_tool_cache.py)的两个角色共 7 次搜读，逐项比对单独执行回执。在
  `a1e4268` 和当前实现分别回放相同请求，两批作业数由 5、2 变为 4、2，实际工具执行由 7 次降至 4 次，
  文件快照由 7 次降至 6 次，符号解析由 6 次降至 1 次，命中由 0/7 变为 3/7。仅衡量这组含路径别名的
  进程内调用，未启动 CLI 或模型，不能推算真实请求的耗时或 Token 节省。

- `search_files(pattern=["*.py","README.md"])` 一次遍历清单，按原清单顺序给出并集。最多 8 项。多词正文检索、已知位置的组合读取及状态与差异的查询方式见下文。同一批只读调用内，程序识别需要工作区状态的 Git 操作，只复用一次成功的可见改动清单，状态和差异仍分别出具回执。切换批次即重新获取。
- 已授权且需要全部四项时选 `verify_python(path=["workbench/workflow/entry.py"],tests=["tests/test_development.py"])`。两组各限 1 至 8 项。首步在只读沙箱核准两组目标并做全局 `check_diff`，随后宿主固定按 `run_lint`、`type_check`、`run_tests` 逐项使用独立验证沙箱。每步前后检查监测与时限。返回已完成、首项失败和未执行项，监测中断立即停止。只需部分时使用单项。每个角色须独立验证，禁止由其他角色的结果代替。组合验证是一个工具请求，子检查仍有各自的成本。
- 同一调度内，授权后的字面量并集查询按词去重，兼容单值与单项数组。配对检索只有同一词或同一路径时才可合并为并集，异词异路径保留配对。文件名查询按原匹配规则统一大小写和斜杠。保留参数校验、读取项顺序、首错顺序、符号检索限制和路径复核。跨角色只复用经当前只读沙箱重新核实的脱敏结果，接收方仍得到完整回执。不同角色的决策、状态与验证结论不共享。详见[跨角色复验](../../tests/test_tool_cache.py)。
- [回执契约](tool_reply.py)按原始字节和嵌套正文分层校验，禁止重复键、多余字段、矛盾状态、无效退出码或错误复用。任一项失效整批标记内部错误，不写缓存，不拆分重发。复用标准库 JSON、Pydantic 严格校验和已有工具错误码。LangChain StructuredTool 校验调用参数，JsonOutputParser 容忍不完整 JSON，无法直接校验两层沙箱回执。见[回执边界](../../tests/test_tool_reply.py)及[固定检查](../../tests/test_check_tools.py)。
- 复用已有工具注册和 LangChain StructuredTool.invoke。Runnable.batch 的默认并发不满足分步隔离及失败即停。BaseCache 的提示词和模型键无法替代可读清单、文件摘要和请求作用域。组合规则无需另调模型，不增加依赖。
- 仅由 `read_batch` 组成的批次及独立 Ruff、mypy、pytest 步骤先取完整 Git 清单并检查原有大小、条数上限，随后与本批规范路径取交集，只对点名文件核验身份。实际读取仍核验路径、链接及快照。组合预检、差异、搜索和混合批次继续使用完整可读清单。复用[沙箱](agent_tools.py)和[路径检查](tool_scope.py)，LangChain 参数契约不提供 Git 身份。见[点名校验与沙箱隔离](../../tests/test_agent_tools.py)。
- [计时](tool_cache.py)按角色记录只读批次及组合预检、Ruff、mypy、pytest 的启动次数和等待毫秒数。单独运行的后三项同样计入对应项。只读批次含 Git，合并调用只计一次。步骤失败计时，未执行为零次，未采集不补零。复用 `perf_counter` 与计数快照差值，覆盖宿主调用沙箱的时间。LangChain 工具生命周期位于沙箱内部，无法计入进程启动与回执校验。不存参数、路径及输出。

### 并行和失败处置

同一 `tool_session` 内，[类型检查](type_cache.py)复用锁定的 mypy 2.4.1 增量分析。每次仍在独立验证沙箱中实际执行 mypy。首次用 `--incremental --sqlite-cache` 在当前工作区 `.mypy_cache` 下创建随机子目录。只有明确成功后宿主才保留配置、锁文件及缓存分片摘要。再次使用前通过 `read_snapshot` 核验完整性，在沙箱中按当前格式用 `CacheMeta.read` 和 `hash_digest` 复查源文件，避免同秒等长改动漏检。无会话、缓存不可用或输入无法确认时走原全量检查。退出时核实身份，只清理本次子目录。升级 mypy 时需复核缓存格式与失效回归。

复用原 StructuredTool 和验证步骤。LangChain BaseCache 不具备模块依赖与文件版本信息，RunnableParallel 不能保证上一项失败后不启动后续步骤。组合验证仍按预检、Ruff、mypy、pytest 顺序执行。开发自检和测试工程师各自运行，缓存不提供通过结论。见[变更、隔离与失败测试](../../tests/test_check_tools.py)。

- [只读沙箱](agent_tools.py)将同批 Git 状态、差异和空白检查归为一组，其他只读操作归为另一组。两组都有任务时，先校验并固定一份可读清单，复用 LangChain `RunnableLambda.batch` 和线程上下文，关闭跟踪，并发上限 2。各组内部串行，按请求下标还原结果。单组直接执行。验证和写入不参与并发。
- 无匹配、参数错误、确定的检查失败各自保留语义。符号检索遇到 Python 解析失败仍返回 `parse_failed`，在同一次扫描中附最多 8 个同名文本位置，优先列解析失败的文件，不能当作定义证据。解析之外的读取和授权异常不提供该备用结果。复用[原扫描与行号](symbol_context.py)，PythonCodeTextSplitter 不提供失败快照中的原行号。见[失败用例](../../tests/test_symbol_context.py)。
- 超时、工具不可用、内部回执错误、验证进程输出超限均停止调度，禁止自动重发。已并发启动的只读操作可结束，余项取消。单纯文件过大可改查更小的已授权范围。检查失败或读取不全不能推定成功。见[并行和失败边界](../../tests/test_agent_tools.py)。

保留单项读取和直接依赖查询的内部契约。Python 引用仅做静态定位。状态含未跟踪文件，差异与空白检查只覆盖相对 HEAD 的现存已跟踪文件，不能证明删除或排除路径无变化。保留原生补丁与已授权的必要补查。

- 同时找调用方和读已知实现时，用一次 `inspect_code(query=["Role", "get_agent"], path="tests", items=["workbench/agents/role_agents.py:get_agent", "workbench/agents/README.md#角色注册"])`。第 1 段按普通文本检索，支持邻行，`path` 只限定搜索。其后按 `read_batch` 语法读 1 至 7 项。各项独立核验可读范围，某段失败保留其他已取得的片段并标记整体失败。共用一次只读沙箱、同文件快照和 8000 字符的分段预算。复用 [StructuredTool 契约](agent_tools.py) 与 [检索、读取和分段逻辑](source_tools.py)。LangChain 的 RunnableParallel 无法保证多个操作使用同一文件快照或按原行号共享截断预算。见[工具边界](../../tests/test_agent_tools.py)与[快照测试](../../tests/test_source_tools.py)。
- 首个补丁按[开发角色约束](../agents/prompts/README.md)核对目标原文、调用方和验收反例。预读片段中跳过和截短的行标为 `… 省略 L起行-末行`，不得把两侧拼成连续上下文。涉及缺口时按范围补读，保留原生补丁、自检、独立测试和审查。复用现有 tokenize 筛选和 AST 行号，不额外调用模型。
- [首轮代码片段](../context/source_context.py)只用于已监测、开启标准工具且有[本轮定位](../agents/README.md#工作台本地排序)的工作台角色。复核相同根目录、阶段、可读清单、文件身份和 SHA-256 后，按优先级附带候选和同文件一跳定义。每个符号最多 1200 字符，整段最多 1800 字符。用标准库 `tokenize` 按行省略字符串、注释和长数字，复用工具凭据遮盖。已知私钥标记、不可读、快照变化、解析失败或检测到禁止摘录的表达时不附片段。裁剪片段仅供核查，不能作为授权、完整源码或测试结论。
- 有预检索资料时为后续候选各预留 200 字符，其余情况预留 260 字符。后续有目标的直接调用或已绑定的成员调用时共多预留 160 字符。修复、测试和审查优先展示本次调度观察到变化的定义，长定义尽量保留签名与变化行附近的代码。纯移位只刷新坐标，不占用变动名额。首次读取没有变化依据，仍须独立核对差异。
- 测试角色的首个用例未直接调用目标时，[预检索](retrieval_scope.py)可在第三个片段补入直接调用目标的测试辅助函数，保留原用例与分派点名项。复用索引的 `is_test_case` 和调用绑定，LangChain 文本切分器无法区分用例和辅助函数。辅助函数不计为用例或实测证据。见[分派回归](../../tests/test_dispatch_context.py)。
- [首轮补查建议](tool_plan.py)和片段共用 1800 字符。通过 LangChain 当前调用的配置按材料顺序传递可见的 `locations[].item`，忽略历史和自由文本。复用 `CodeLocation`、工具范围和批量限制，跳过无效、重复、已完整展示的定义。补查按原序号提示。条件允许时，较长且未完整展示的定义附上当前改动或调用处附近的行范围，忽略交接中的旧行号。补读仍须确认内容和作用域。建议不打开交接路径，不执行工具，也不增加权限。LangChain 批处理接口不掌握角色可见范围和源码省略行。见[分批与去重](../../tests/test_tool_plan.py)。
- 在原始消息完成预算检查后，复用 LangChain `AIMessage`、`get_buffer_string` 的 XML 转义，将片段和建议置于执行指令之后、历史和任务材料之前。保留原始输入和契约，普通策略使用摘要时跳过追加，强制选材基于压缩后消息复核。超预算时不追加，独占组的必需证据放不下则停止。二者不写入共享前缀、摘要、持久历史或监测日志。评测中同一项目经理接续拆分任务时可沿用该临时线程的上下文。二者计入 `reference_chars`，无需额外模型请求。见[快照边界](../../tests/test_source_context.py)和[输入预算](../../tests/test_development.py)。
- 使用 `search_code(query="get_agent", symbol=true, path=["workbench/agents", "tests"])` 一次查询 Python 定义、同名引用行和测试线索。限一个非关键字标识符，`context_lines` 须为 0。仅在指定范围内扫描 Python 文件，不跟随导入或搜索锁文件。同名文本可能来自注释或其他作用域，需独立核实。复用 [AST 索引](../retrieval/code_index.py)、扫描限制和分段预算。LangChain 的 PythonCodeTextSplitter 无法同时提取限定名、原始行号和同一快照中的同名文本。见[组合检索](symbol_context.py)和[回归用例](../../tests/test_symbol_context.py)。
- 核对授权后，可把交接的 `locations[].item` 合并给 `inspect_code` 或 `read_batch`。例如 `workbench/agents/role_agents.py:get_agent@42` 优先按当前 Python 定义读取，行号已变仍能定位。无定义时仅在指定行命中末级标识符才返回标为同名文本的邻行，须核实作用域。符号有歧义、解析失败或路径受限时保留错误。复用同一 StructuredTool、快照和整批预算，不自动读取交接中的文件。见[批量核实](../../tests/test_source_tools.py)。
- 同时查状态和差异时，使用 `git_diff(include_status=true)`。只取得一次可见改动清单，按状态和差异分段，合计最多 4000 字符。可选 `path` 只限定差异。两段均为空时返回空。默认仍只查差异，单查状态用 `git_status`。
- 查找实现时可用 `search_code(query="def run", path="workbench", context_lines=2)`。前后各取 0 至 5 行，默认 0。命中行号后用冒号，邻行用短横线，重叠行不重复。沿用扫描预算和原行号，锁文件不扩展邻行。LangChain 的 PythonCodeTextSplitter 按语法切分，不能直接给出精确的命中行窗口。
- `search_code` 和 `inspect_code` 的字面检索默认仍在所有指定路径查全部词。需要分范围时，例如 `inspect_code(query=["Run", "prompt_version"], path=["workbench/evaluation", "tests"], paired=true, whole_word=true, items=["workbench/evaluation/quiz_models.py:Run"])`。按等长数组逐对查，最多 8 对，合并返回命中行。各对没有单独的空结果或完成标记，截断时须补查。交叠范围只扫描一次，`items` 单独核验。缓存保留词与路径的对应关系。整词模式用标准库 `re.escape` 匹配字面量，要求两侧均无 Unicode 单词字符（含下划线）。两项开关均不能与 `symbol=true` 合用。
- 字面检索和组合搜读对同文件多行只写一次路径，包括未达预算的短结果。保留原行号、命中与邻行标记。路径触发脱敏时保留逐行遮盖。`read_batch` 和 `inspect_code` 在分配预算后，若同一快照前段已完整展示某项的连续编号行，则该项可简写为 `[3 ok]` 和 `L2-7 见[2]`。整文件、带定位提示的读取、遮盖行、未展示或部分重叠的区间不作简写。每项仍独立校验并保留空项、错误和截断状态。复用 StructuredTool、清单、快照及分段预算。LangChain 的 `BaseRetriever.invoke` 不提供逐词路径授权和原行号，`PythonCodeTextSplitter` 无法判断同一快照在截断后实际展示的行，`Runnable.batch` 也不能合并已经发出的请求。见[搜读对照和遮盖](../../tests/test_agent_tools.py)、[整词和范围](../../tests/test_source_tools.py)、[缓存隔离](../../tests/test_tool_cache.py)。
- [验证工具](check_tools.py)的 `path` 接受单值或 1 至 8 项数组。pytest 限测试文件或节点，Ruff、mypy 限 Python 文件。逐项校验整批后按规范路径去重，同类目标用一个进程，整批沿用 90 秒与 512 KiB 输出限制。需要隔离的目标分开调用。多目标 pytest 复用锁定版的重叠选择器处理。多目标和单个显式节点均用 `-rfEp` 短摘要核对通过数和每个目标的通过记录。缺少证据或某一目标全部跳过均报失败。单个整文件沿用原摘要规则。
- [角色指令](../models/codex_model.py)提示同一角色避免重复查询未变的内容，截断或证据不足时补查。独立测试、审查仍各自核验。一次多目标请求只产生一次实际工具调用，仍按原工具名计量。LangChain `Runnable.batch` 默认并发执行多次调用，无法合并进程的启动和检查开销，因此把已核验的目标作为一次 `StructuredTool` 调用的参数。
- `search_code` 的 query、path 各可传单值或最多 8 项，按单行字面量取并集。路径支持文件、目录、清单内的 glob。标准库 fnmatchcase 逐段匹配，`*` 不跨目录，`**` 匹配零层或多层目录。`search_files` 的无目录模式在各层匹配文件名。兼容反斜杠及库内绝对路径。合法未命中返回空，显式读取缺失文件或越界仍报错。
- `read_batch` 的 items 按序接受 1 至 8 项，如 `a.py:Run`、`a.py:2-8`、`README.md#启动` 或完整文件名。单次复用同文件快照与 AST。单项出错保留其余片段并报告失败。已获准读取的起始行越界时附带文件行数。正文含标签最多 8000 字符，按段动态分配并保留完整行，超限时见[截断与续读](#截断与续读)。常见凭据行会遮盖，不能以此授权处理敏感材料。
- 显式 `search_code(query="langchain", path="uv.lock")` 只查根目录 Git 跟踪的锁文件。快照限制 2 MiB，以标准库 tomllib 解析，用锁定的 packaging 校验包名和版本。普通文本检索不能隔离包来源、下载地址和其他字段，故只返回标明为摘要的包名和版本，不生成行号。原文不进入普通读取、通配符或差异清单，涉及锁文件的结果不跨批缓存。
- [工具契约](agent_tools.py)复用 Pydantic 严格参数和关闭追踪的 LangChain StructuredTool。Runnable.batch 默认并发调用，不能管理 CLI 内部的 RPC 身份和合用沙箱。按线程、轮次、调用编号和实参核对，同角色 40 毫秒内最多 12 个只读调用合并为一批，相同参数去重，逐项响应和计量。验证先清空读队列，单次独立使用工作区写权限。宿主固定根目录、权限和禁网设置。输出状态 `ok`、`empty`、`error` 分别表示命中、无匹配、失败。批次异常不拆分重发。
- [请求内复用](tool_cache.py)用 ContextVar 隔离，至多暂存 64 项脱敏检索和读取结果。按根目录、工具和参数匹配，每批重建可读清单，复核本次依赖的路径和实际读取内容的 SHA-256。显式读取只依赖点名文件，搜索复核当前目录或通配符展开的路径，清单查询仍核对完整范围。无关文件增删不使点名读取失效。不共享错误、验证、Git 状态或判断。请求结束清空。
- `read_counts()` 返回本次调度的成功复用数和搜读请求总数，未启用会话返回 `None`。总数逐项计入通过入口参数校验的可缓存搜读工具请求，含执行失败，不含 Git、验证和预检索。重复数只计成功的同批等价去重和跨批沙箱复核命中，不能据此推算实际减少的模型调用。原命中率仍只计全命中。每次角色调用另存 `read_stats` 汇总。按全命中、失败、部分复用（沿用选段或逐文件检索）、旧结果或版本失效、仅文件或 AST 可用、无候选的顺序归类，每次只计一类。文件、选段、检索、AST 的复用按每次请求中的不同路径分别计数，可相互重叠。清单变化只统计带旧指纹的成功复查。复用 StructuredTool 校验和既有沙箱回执，LangChain 的 `BaseCache.lookup` 按模型输入查缓存，无法证明工具结果已复核。见[计量回归](../../tests/test_dispatch_context.py)。
- [会话适配器](../models/swe_driver.py)保留缓存命中后的原回执。CLI 签收与 LangChain 工具回调均无法证明模型看到了正文，同参查询也需要传递本次结果。按原调用分别计量，见[协议测试](../../tests/test_swe_driver.py)。

### 工作台源码范围

[工具清单](tool_scope.py)按白名单开放角色、上下文、日志、模型、监测台、检索、工具和工作流模块，以及工作台根目录的包入口、说明和架构。评测目录只开放监测台使用的 `evaluation.py`、`evaluation_store.py`、`question_bank.py`、`quiz_models.py` 和 `quiz_store.py`。检索题库、参考答案、隐藏判分脚本和工作台内的测试目录均不在授权清单中。历史副本沿用原目录限制。[预检索](retrieval_scope.py)再按文件类型、跟踪状态和大小收窄范围。

清单只允许普通 Git 仓库当前工作区，按跟踪和未忽略文件清单选择常用源码文档，限制项目目录并排除链接、敏感配置和隐藏判分文件。复用[文件快照](file_snapshot.py)，单文件上限 512 KiB。[检索](source_tools.py)复用[静态索引](../retrieval/code_index.py)，扫描上限 1024 个文件和 16 Mi 字符。LangChain MarkdownHeaderTextSplitter 和 PythonCodeTextSplitter 无法同时保留原行号、标题范围及符号绑定。[验证工具](check_tools.py)固定命令参数和超时，限量读取输出，测试失败只提供摘要及位置。现有 SWE 校准命令没有同样的输出限制，不能直接处理工具输入。

离线回归见[路径范围](../../tests/test_tool_scope.py)、[工具边界](../../tests/test_agent_tools.py)、[检索](../../tests/test_source_tools.py)、[验证](../../tests/test_check_tools.py)、[会话](../../tests/test_swe_driver.py)。

## 验证命令的等待

Windows 角色用 `Test-Path -LiteralPath ... -PathType Leaf` 核实未知文件后再读取。已确认缺失的工作台架构由[资料加载器](../agents/README.md#工作台资料隔离)提前说明。可能没有匹配项时优先在已核实文件中用 `Select-String`。这些提示不替代执行结果，权限、读取或检查失败仍按原有事件记录。

测试工程师确定验证范围时须独立核对改动、未跟踪测试和相关用例。开发自检、独立测试和单独测试沿用授权判断，仅在获准执行时提供长检查的等待提示。支持对应工具时，建议 `exec_command` 首次等候 30 秒，外层 `functions.exec` 以 120 秒为首次返回间隔。在同一工具单元内用空输入等待仍在运行的原进程，保留各段输出并逐项核对退出状态。这些参数只影响中途返回时机，不能延长既有时限、绕过取消或重跑未知结果。实际使用由角色和可用工具决定。

复用 LangChain 的请求级阶段配置和现有 CLI 工具。LangChain 的 Runnable 超时和重试无法控制工具内部返回间隔，重发也可能导致重复执行。见[分阶段指令测试](../../tests/test_development.py)。

## 本次调度内的分段复用

SWE 用 [`measure_overlap()`](tool_cache.py) 计量 `read_batch` 明确指定的行区间。复用沙箱已核验的完整分段和 `Part.digest`，按工作区、规范路径和文件全文摘要区分版本。只有逐行编号连续且在请求范围内的正文才计入，末行超过文件长度时按实际返回计。复核通过的缓存命中及同批等价请求按原请求次数计。失败、截断、遮盖、折叠、续读和无法核实完整分段的批次不计，整文件、符号与标题选择不计。

`lines` 为累计读取行数，`overlap` 为此前已读取的同版同行次数，`cross_role` 为其中先前有其他已知角色读过的次数。角色只取自[宿主调用阶段](execution_evidence.py)，未绑定时不推断角色。LangChain 的 `BaseCache.lookup` 无法证明文件版本和角色归属。只输出上述三个计数，不保存路径和原文，不据此跳过独立测试或审查。见[同版交集与排除场景](../../tests/test_tool_cache.py)。

沙箱读取已缓存文件的新版本时，仅对最多 8 个已缓存的明确行选择器比较同一坐标的完整行。范围和正文都相同才可保留，记片段复用和部分命中，不计整文件命中。路径授权、缓存寿命和文件大小约束不变。全文、符号、标题、搜索与语法树按新快照重算。旧续读编号仍然失效。

混合读取中，已复核的未变片段与新片段一同传递。[模型侧](../models/README.md)不使用跨调用的正文引用。同一份回执内部的重复行仍按原规则折叠。

其他批次可能已读到修改后的文件。即使原参数完全一致，也优先尝试用各文件最近已收录的同版完整片段重建结果，复核通过后才更新同参条目。片段不全时仍核对原指纹或重新计算，不按补丁摘要猜测新正文。达到 64 项后，按写入顺序淘汰最早的条目和对应片段，保留新结果。见[同长度变更与满容量回归](../../tests/test_tool_cache.py)。

[批量读取](source_tools.py)对完整、未脱敏、未截断且未折叠为引用的成功段记录长度。[沙箱回执](tool_reply.py)核对各段长度和逐文件摘要，避免把源码中的标签误认成分隔符。[调度缓存](tool_cache.py)沿用 64 项限制，按工作区、所选文件和版本匹配。后续 `read_batch` 可重排选择项、只取部分文件或读取已完整覆盖的行区间。复用 [原工具](agent_tools.py) 的分段预算、行号、引用和脱敏逻辑。沙箱复核当前授权和本次涉及的文件内容，宿主只传指纹，不回传旧正文。存在缺行、文件变化或权限变化时按原请求执行。每次请求仍独立检查授权并计量，角色不共享判断或验证结论。

LangChain `StructuredTool` 继续校验并调用工具，`BaseCache.lookup` 和文本切分器无法证明行号覆盖与文件版本一致。[虚构仓库测试](../../tests/test_tool_cache.py)中五个不同请求仍进入五次只读沙箱，四次复核命中，回执与逐次独立执行相同。该结果不衡量真实模型耗时和 Token。另见[畸形分段回执测试](../../tests/test_tool_reply.py)。

[只读沙箱](read_worker.py)在同一次调度、同一根目录和同一环境内按需启动。复用标准库 Popen、非阻塞管道和现有 Codex 禁网只读配置，每批独立随机标识、30 秒超时和严格回执校验。异常关闭，不重发。验证和验证预检仍单独启动。LangChain 的 Runnable.batch 不管理沙箱进程和逐批授权，BaseCache 无法验证文件快照。见[会话隔离与故障测试](../../tests/test_read_worker.py)。

[源文件复用](source_tools.py)限沙箱内存。每次重新授权并读取快照，正文相同才复用文件对象、AST、选段或逐文件字面检索结果。最多保留 64 份不超过 65536 字符的文件，每份最多保留各 8 个完整选段和检索结果。混合批次重新计算分段预算和脱敏，修改过的文件重新计算。只减少重复解析、选段或扫描，不能据此认定磁盘读取或模型 Token 减少。调度结束退出沙箱，不持久化源码。见[跨工具一致性](../../tests/test_source_reuse.py)和[逐文件失效](../../tests/test_tool_cache.py)。
