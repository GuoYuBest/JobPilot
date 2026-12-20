# 代码检索

[JP-001 独占定位实验](../evaluation/README.md#jp-001-独占定位实验)和 [Gemma 选材专项](../evaluation/README.md#gemma-选材专项)共用 [rank_file_candidates](search.py)。复用现有 BM25 和 BGE 文件内排序，精确点名也做两路召回，各自按排名交错合并，去除重叠定义，最多八项。任一路缺失均停止。通用检索器的静态回退不适用于此实验，日常检索保留原策略。

[请求作用域](project_ranking.py)分别限制预检索候选选择与[工具输出筛选](../tools/README.md#gemma-筛选长搜索结果)的调用次数。两者沿用同一设置，搜索回执、角色判断和补读结果不写入定位缓存。

[工作台目录](../README.md) · [代码定位](code_search.py)和 [AST 索引](code_index.py)

在授权范围内定位实现、接口、直接调用方和相关测试，标出同名定义和缺失证据。

[检索器](retriever.py)可通过可选的 `on_initial` 观察首次原话匹配的前五个限定名，位置在辅助选择和最终截断之前。[离线评测](../evaluation/retrieval_eval.py)只在静态组记录这份共用初排。观察者不接收源码、题库或参考答案，不修改返回数量，不额外搜索。

[Python 索引](code_index.py)从同一棵 AST 记录类体开头连续的具名注解字段末行。字段和其他语句共用末行时不提供该边界。只保留坐标，供[首轮选材](../context/source_context.py)核对当前快照。LangChain 文本切分无法区分类字段与方法内的局部注解。见[索引回归](../../tests/test_code_index.py)。

[SourceIndex](index.py) 的 `direct_bases` 复用 [PythonLinks.finish](python_links.py) 解析接口继承时核对的类与导出别名。仅记录同一快照内、不同于自身的直接基类，缺项不推断。LangChain 检索和切分无法区分继承与字段引用。独占选材可据此标注已入围的依赖，不增加检索候选或读取权限。

`Symbol.member_operations` 复用 [静态调用绑定](code_index.py) 和已有成员行号遍历，只记录校验、导出方法的固定名称，以及绑定到 `pathlib.Path` 的文本和字节读写方法。LangChain 文本切分无法核对导入别名和参数类型。该字段只表示同一符号内存在相应调用语法，不证明代码已执行或文件内容来自指定模型，未识别的动态调用也不能据此排除。

[文档检索](section_retriever.py)沿用 LangChain 的 `BaseRetriever`、Markdown 分段及
`Document.metadata["source"]`。分段器不解析链接归属，故以 `posixpath` 在已加载的项目相对路径内
匹配文档链接的目标文件和标题。页内链接只关联同一来源。不会打开链接或扩大可读范围。
用户点名的标题与用例编号、正文引用的用例编号仍按原规则匹配。见[来源与跨章回归](../../tests/test_project_context.py)。

[监测测试主题](project_ranking.py)同时核对用户原话与角色任务。只有原话明确指定单个监测后端文件且测试主题唯一时，才允许精简已校验版本的默认资料。测试说明和质量表共用范围判断。范围和冲突说明只可阻止缩写，不参与排序或召回。全量要求、跨主题词或命中待省略行的连续四个汉字时保留相关资料，通用角色名“独立测试”除外。Python 和成功只在主题冲突检查中按通用词处理，仍参与章节排序。

LangChain 的 Markdown 切分不判断授权目标或中文短语是否指向同一主题。对连词开头的二字重合，继续核对后一个汉字。对通用词加状态谓语的四字重合，核对谓语后的两个汉字，允许中间有“为”。仅在所有对应后文均可核实且不同的情况下排除该项误匹配。其余主题、编号与全量要求仍单独检查。见[测试资料选择回归](../../tests/test_project_context.py)。

## 调用

在仓库根目录运行。示例只做静态查询，改用 `use_gemma=True` 可启用本机辅助。使用者须先按角色和任务核准输入快照。

```python
from pathlib import Path

from workbench.tools.retrieval_scope import load_sources
from workbench.retrieval import CodeRetriever, RetrievalRequest

sources = load_sources(Path.cwd())
result = CodeRetriever(sources).retrieve(
    RetrievalRequest(
        task="定位 Run 答卷模型与相关调用",
        role="backend_developer",
        scope=tuple(sources),
        max_results=10,
        use_gemma=False,
    )
)
print(result.status, result.matches, result.missing)
```

## 数据和权限

1. [宿主](../tools/retrieval_scope.py)复用 [Git 工具清单](../tools/tool_scope.py)和[快照校验](../tools/file_snapshot.py)，读取清单内已跟踪的 `workbench/` Python 模块、根目录 `tests/test_*.py` 和 `workbench/monitor/frontend/src/` 下的 TypeScript、TSX 与相关测试。保留敏感文件、隐藏测试、SWE 判分及检索题库隔离。单文件上限 256 KiB，共计至多 512 份、8 MiB。配置、模型、用户给出的路径均不能自行增加可读文件。
2. [请求](models.py)的范围须与索引快照一致。角色标识不授予权限。普通筛选只提供本轮任务和候选的限定名、形参或类型及引用编号。模型生成的词不能指定文件、触发工具或排除宿主限制。
3. [检索入口](retriever.py)按快照建立[索引](index.py)，[静态搜索](search.py)复用现有 Python AST、标识符匹配、SQLite FTS5 BM25 和源码行号。先用原话搜索。精确命名、指定路由、同名歧义或候选少于两项时跳过扩词和普通筛选。指定单个文件时可先走[文件内混合检索](#文件内混合检索)。开启辅助后，其他任务可由 [Gemma](../models/README.md)扩展业务词。扩展后仍有多个候选且无歧义才从最多 8 项中[选择](selector.py)至多 3 个主定义。模型有效空选保留为空，异常时按原文静态检索，不自动重试。LangChain 的通用检索器和 Python 文本切分器无法核实作用域、直接调用和原始行号。
4. 为主定义扩展直接调用、接口、测试及普通引用。总上限 1 至 20 项。返回 `name`（相对路径与限定名）、`line`、`end`、`relation`、`is_interface` 和 `endpoints`。辅助函数和间接关联的 `related_test` 只提供线索。静态引用不能证明测试执行通过。

## 接口和调用关系

- [Python 关联](python_links.py)复用已有 AST、导入绑定和局部变量分析，跟踪显式包导出、直接构造实例的方法调用、参数及返回类型。识别 Pydantic、Protocol、TypedDict 等接口类型。运行时分派、字符串前向注解和多次赋值的对象仍需人工核实。
- [FastAPI 路由](routes.py)收集装饰器、工厂内处理函数及可确定的路由挂载前缀，用 Starlette 的 `compile_path` 和 `PARAM_REGEX` 匹配方法和路径。点名 `GET /api/tasks/{request_id}` 时，优先返回对应处理函数，再列出同一快照内的请求方和测试位置。动态前缀、运行时注册和范围外常量可能无法关联。
- [前端索引](typescript-index.ts)需要宿主的 Node.js 24 和[监测台已锁定的 TypeScript](../monitor/frontend/package.json)。使用[独立严格配置](tsconfig.json)，沿用监测台编译器依赖。LangChain 文本切分无法解析导入别名、类型绑定和 JSX 调用，故使用 TypeScript Compiler API 的虚拟文件系统与类型检查器，识别函数、组件、方法、类型、接口、`test` 和 `it` 用例。测试用行号命名，不输出标题。
- [Python 适配器](typescript.py)将授权快照通过标准输入交给固定脚本。脚本仅解析文本，不执行目标源码，不加载目标依赖。只接收快照内可核对的结构化坐标和关联。缺少 Node、编译器不可用、超时或解析失败时保留可用部分，报告前端缺口。
- `fetch`、`EventSource` 和项目的 `json-request.ts` 可关联同源 `/api/` 请求。Python 测试客户端和前端请求仅在方法和路由唯一时提供直接调用证据。调用方、接口或测试辅助函数关联到的二级测试单列。缺失服务端定义时保留能定位的前端请求。

## 结果与补查

| 状态 | 含义 |
| --- | --- |
| `found` | 已返回的主定义均有直接调用和测试线索，仍须核实语义 |
| `partial` | 命中部分定义、缺少调用或测试、存在解析缺口或主候选截断 |
| `ambiguous` | 存在同名定义、多个可能处理器或请求方法不确定 |
| `not_found` | 在当前快照中未选出定义，无法据此判定项目中不存在 |
| `failed` | 索引失败或输入文件全部解析失败 |

后四种状态均设置 `needs_codex`。当前角色收到范围概述、坐标与缺口，自行决定补查方式，不另起角色。结果对象另含已解析路径、检索耗时、模型调用尝试、失败次数和已知 Token 用量。索引构建、清单核验与下游补查耗时单独核算。

## 工作台接入

[系统设置](http://127.0.0.1:8765/#settings)的「Gemma 辅助环节」在仓库中默认全选。保存后新请求使用九项选择。全部取消后恢复 `static`。A 控制扩词，B 控制点名文件、全库和同名候选筛选。只开 A 时按扩词后的静态顺序定位，只开 B 时沿用原始查询。C 单独控制长搜索回执。点名 Python 文件的[定位提示](code_search.py)只让模型筛选宿主提供的候选，空选沿用静态排序。全库预检索按上文扩词和筛选。初步定位时点名文件和全库预检索共用一次模型辅助机会（全库可含扩词和候选选择）。仅静态判断时，另一入口仍可检查同一副本内、路径和摘要一致的点名文件。两入口不重复扩展同一文件。已调用、空选、模型失败或调用后快照失效都不再重试。点名文件发生变化、消失或无法核验后，恢复原文也不再跨入口调用模型。这里复用已有请求锁、源码摘要与 GemmaSession 调用计数，LangChain 回调无法区分静态预检和不同快照。公开评测绑定的全库预检索保留静态限制。

[索引](index.py)借助标准库 `cached_property` 在首次词项查询时才对当前快照的全部定义分词。精确符号或路由直接命中时跳过这一步。复用 LangChain 提示模板和本机 ChatOllama，原话的搜索结果直接用于回退。LangChain 缓存无法核对授权清单与当前文件指纹。点名文件时，坐标、跟踪变动和片段使用同一组符合长度限制的候选。

[静态索引](index.py)在补充跨文件关系前保留原始 Python 定义的引用。一次调度只复用命中定义及其同文件直接依赖的坐标与绑定，不在预检索缓存保存正文或文档字符串。每个角色复核可读清单及当前内容后，按原行号从当轮快照取片段，继续独立排序和过滤。LangChain 的 `BaseRetriever.invoke` 返回文档，无法提供项目内的文件授权复核或 Python 名称绑定。见[分派上下文测试](../../tests/test_dispatch_context.py)。

已监测的标准工具角色在需求分析、开发、修复、独立测试和审查阶段可使用预检索。模式为 `static` 或 `gemma_code`，宿主沿用输入预算，摘要调用、任务拆分、[未通过预检的请求](query.py)均跳过。普通请求使用原话，[隔离评测](../evaluation/README.md#检索与阅读优化对照)可绑定公开题面。点名文件须匹配既有清单，遇到读取限制时跳过扩展。普通和实际策略请求的[范围预检](query.py)复用既有修改对象和源码路径规则。单独约束改动文件、禁止修改既有测试等不限制读取，仍保留原路径、数量核验、明确的禁止查看和摘录限制。通用 LangChain 检索器无法区分这些项目约束，权限判断由宿主完成。检索结果仅含坐标和关联，宿主再从本轮快照提取[过滤后的 Python 片段](../context/README.md)，共用 1800 字符预算。每个角色重新核对清单和内容指纹。文件变化后静态重查初步定位，扫描期间变化就放弃该批坐标。

普通 Codex 工作台的受监测标准工具请求，在 `gemma_code` 下默认使用本机 Gemma 处理 A–I。A–C 负责检索、定位与长搜索筛选。D–F 对当前快照另做[关联选材和交接补选](../tools/retrieval_scope.py)。[检索器](retriever.py)只提供已经入围的定义、关联和同文件直接依赖，最多 16 个签名卡，不缓存正文或文档字符串。精确命中也可有补充候选。G–I 沿用[强制选材](../models/README.md#强制选材)。无可处理资料时跳过相应调用。关闭后走静态检索和常规上下文策略，不改变主角色、自动分派或工具权限。JP-001 独占组继续使用自身的定位和补读限制。

[请求内排序状态](project_ranking.py)为[首轮代码快照](../context/source_context.py)保留首次开发时已定位定义的起行及逐行 SHA-256 摘要，最多 16 个定义，每个最多 1024 行，超过行数的定义跳过。按副本路径和限定名隔离，调度结束即释放。LangChain 检索结果不维护跨阶段的行号对应关系。定位提示只引导角色补查必要缺口。

[代码定位](code_search.py)每次从当前快照取行号。仅整体移位的定义保留正常相关性排序，正文变化和新增的已命中定义可优先进入跟进阶段。已记录的变动行随之后的整体移位同步调整。见[跨阶段回归](../../tests/test_code_search.py)。

[Python 索引](code_index.py)沿用 AST 中的调用表达式和导入绑定，分别记录首次直接调用和首次成员调用行。后者可用于定位已绑定类型或带明确类型标注的参数的读写，例如反序列化。单独的类型标注不计入调用，跨文件推断出的附加关系不生成行号。LangChain 通用检索接口无法区分这些引用。仅在[首轮快照](../context/source_context.py)选择片段和建议补查范围时使用，结果分类与权限不变。见[成员调用回归](../../tests/test_source_context.py)。

见[模拟集成测试](../tests/test_retriever.py)、[角色提示验证](../../tests/test_development.py)和[真实仓库评测](../evaluation/README.md)。

### 文件内混合检索

启用 Gemma 检索时，自然语言点名一个已核验的工作台 Python 文件且包含 2–64 个生产定义，才考虑[混合召回](search.py)。上限用于控制单次 CPU 编码成本，超过时保留原流程。全库入口只补单项静态命中或没有词项命中时按文件顺序给出的候选。先进入点名定位的角色通过[宿主回调](../tools/retrieval_scope.py)复用相同召回逻辑。两条入口共用一次判断，不重试。公开任务、明确符号、重复限定名、路由、列全、范围受限、任务过长及敏感摘要等跳过扩展。大写业务专名须在 AST 文档摘要中按原词出现，仅有调用或引用时跳过扩展。保留原有检索权限和快照复核。

1. [符号评分](code_search.py)复用原始 SQLite FTS5 BM25 与 AST，取本文件内的词项排名，不加调用关系奖励。[语义模型](semantic_rank.py)通过 `open_ranker().scores` 在 CPU 上独立检索限定名、签名与 AST 文档摘要，避免只在词项已命中时才有机会参与。复用本机缓存的 BGE、LangChain HuggingFaceEmbeddings、输入长度验证和计量，无下载、持久向量库或交叉编码器。通用文本切分和文档排序不能核对源码坐标和权限。
2. 原始分值不可直接相加，按名次交替选取，去掉重复和重叠范围，最多 8 项。全库入口若仅有一项静态命中，且为文件内词项首位，次名不足其 40% 或没有次名，语义也排前三，则保留静态结果。此规则复用原词项候选的相对门槛，不是置信概率。
3. Gemma 只接收任务与原有符号卡，最多选 3 项，不接收 BGE 使用的正文摘要。BGE 不可用时沿用原通道，Gemma 异常回到静态，正常空选仍按各入口原语义处理。BGE 加载及打分使用 `semantic.loaded`、`semantic.scored`，不可用记 `retrieval.lexical`。耗时计入检索，Gemma 调用数和 Token 不含 BGE。见[混合检索回归](../tests/test_file_retrieval.py)。

### 普通主定义的选择

全库扩词后仍有多个无歧义候选时，[选择器](selector.py)复用 [Gemma 会话](../models/README.md#检索辅助)，不再将选择要求拼入用户任务。系统提示要求单目标优先只选直接实现，多项输入或处理步骤不自动算作多个目标。多目标仍可选至多三个，不按第一名强行截断。业务对象不符或证据不足可返回空数组。有效空选仍需角色补查，调用失败回退原静态结果。相关调用方与测试由索引另行扩展。见[模拟用例](../tests/test_gemma.py)。

### 同名定义的核实顺序

开启辅助的全库预检索中，原话点名 2–3 处同名 Python 或 TypeScript 定义且预算放得下全部定义时，可由 [Gemma](selector.py) 建议先核实一处。遇到文件、限定名、路由、明确并列或要求保留全部、解析缺口、快照中存在重复限定名时保持静态结果。重复类可能隐藏同名成员，因此即使记录的重复项看似无关也跳过建议。复用[搜索筛选的列全判定](query.py)。跨语言时使用相同的已核准快照，带 HTTP 请求、路由绑定或含美元符号的限定名不参与。复用 AST、候选签名、直接调用编号、任务分词和敏感信息过滤。只附加与定义说明或正文重合的任务原词，每组至多两条，不发送整段说明和实现。匹配词也可能来自注释，不能证明语义一致。

沿用 LangChain 提示、ChatOllama 及编号校验。另由宿主核对单选项有区别于其它候选的匹配词，空选、多选、证据不足或失败均保留静态结果，不重试。主建议记作 `definition`，其余同名坐标记作 `alternative`，与关联项去重。始终保留 `ambiguous`、`unique_definition` 和 `needs_codex`，不据此提供源片段或确定修改目标。点名文件、普通候选及关闭辅助的请求不使用同名建议。见[回归用例](../tests/test_candidate_cards.py)。
