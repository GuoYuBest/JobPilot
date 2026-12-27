# 开发角色

日常工作台默认由 Gemma 在定位、选材和历史压缩时按需参考[开发经验](../knowledge/README.md)。本机 CLI 对已授权的 Codex 开发默认检索，前后端开发和返修角色可在动态提示中收到一条适用参考。执行授权、当前任务和验证要求均以本轮宿主核验为准。独立 JP 实验沿用单独的冻结资料。

在[强制 Gemma 策略](../models/README.md#强制选材)下勾选 H 时，[交接精简](handoff_summary.py)只处理按接收角色校验过的副本。对可行性说明、直接依赖和历史修复的改动说明选句，用省略号标示缺口。引用目标、结构化坐标、授权、范围、验收、缺陷、验证、根因及原始任务状态不改。含旧定位行的说明整段保留，带数字、否定或风险等标记的句子不参与删减。词表不能保证识别任意自然语言中的限制，正式约束应写入专用字段。通用摘要器不能保证引用与原文一致，因此复用 LangChain 消息和模板，模型只返回编号。见[边界测试](../../tests/test_material_selection.py)。

开启[本地采集](../capture/README.md)后，G 和 H 将进入选材的完整片段按序明文写入 `originals`，对应的模型预览写入 `candidates`。预览仍按原规则遮盖和截断。G 跳过受保护的工具回执，H 只采集接收角色可见且参与选材的句子。模型回调无法还原预览前的片段，因此由[选材入口](../models/material_selection.py)提供原文。样本库另存实际请求消息、输出约束、收到的文本答复和通过校验的选择编号。开发日志和监测台不展示这些正文。

沿用 LangChain 的消息模板、模型用量与 Token 估算。H 比较最终交接副本和原文，全部省略后恢复原文且其他字段未变时记为未采用。交接准备记录前后估算量。G 先记录是否备好精简副本，只有 CLI 核实签收才记录交付和估算量。见[采集回归](../../tests/test_capture_material.py)。

仅在 [JP-001 独占定位实验](../evaluation/README.md#jp-001-独占定位实验)内，动态提示跳过常规代码定位，避免重复选材。项目规则、角色授权与任务材料仍由原调用方传入，当前源码由宿主在最终输入预算内附加。

[角色调用](role_agents.py)为点名文件传入[宿主混合召回](../retrieval/README.md#文件内混合检索)回调，保留请求内一次选择和静态回退。

[角色调用](role_agents.py)复用 LangChain 的 `set_config_context` 传入本次选模建议档位、定位及计量容器。只从本轮材料的文档、直接依赖、开发项和独立验证提取非空证据字段名，供[阶段指令](../models/role_contract.py)选择读法。历史和自由文本不参与。角色实例不保存请求状态。由[工作流](../workflow/intent/README.md#项目经理分派)核准分派和恢复范围。

本目录定义可跨项目复用的开发 Agent 角色。具体技术栈、目录范围和检查命令由目标项目规定。在 JobPilot 中遵循[项目规则](../../AGENTS.md)。

## 角色与提示词

[prompts/](prompts/README.md) 维护各角色的专属提示词和共享规则。[角色配置](role_prompts.py)按职责选取共享规则，例如 `ROLE_PROMPTS[Role.PROJECT_MANAGER]` 只包含项目经理的专属指令和公共规则。调用时，角色调用入口将本次读取的项目资料拼入同一条系统消息。修改项目文档后，再次调用已有 Agent 即可生效。

为便于复用相同的输入前缀，[角色调用](role_agents.py)用 langchain-core 1.9.5 的 `PromptTemplate` 先放资料权限说明、项目规则和本次选中的其余文档。标明资料结束后，依次放公共规则、角色指令及适用的专用规则。文档作为参数原样填入，花括号不会被解释为模板。各角色仍按职责检索，所选文档可能不同，不为增加公共前缀而扩大读取范围。模板不保存本次资料或模型答复。[模拟测试](../../tests/test_role_agents.py)验证五个角色在资料相同时共享前缀，实际缓存命中以模型上报为准。

角色入口生成一条 `SystemMessage`。公共段只含资料权限说明及带来源的根目录 `AGENTS.md`，截至本次发送的规则末尾。[资料读取](../context/project_context.py)在同一次读取中按文件保留边界，避免正文里的标题或分隔符改变分段。模板不提供来源位置，因此将公共段转义前的字符数写入 `additional_kwargs["jobpilot_project_prefix_chars"]`，供模型适配器定位。该数字不进入 XML 正文，不赋予项目资料任何权限。架构章节、模块资料和任务指令仍按本次调用处理。

通用角色保留完整根规则，工作台使用[按来源核验的角色版](#工作台资料隔离)。公共段开头的 `PROJECT_NOTICE` 供[模型适配器](../workflow/README.md#项目规则去重)与本次工作目录下的规则一起核对。角色材料和用户消息不能指定 CLI 的加载选项。

| 角色 | 调用标识 | 能力标识 | 职责和交付内容 |
| --- | --- | --- | --- |
| 项目经理 | `project_manager` | `requirements` | 澄清需求，明确验收标准、任务依赖和建议分工 |
| 后端开发工程师 | `backend_developer` | `backend` | 设计服务接口、业务逻辑和存储，说明错误语义、兼容性和自测情况 |
| 前端开发工程师 | `frontend_developer` | `frontend` | 设计页面交互和接口对接，检查加载、空结果、异常和重试状态 |
| 测试工程师 | `test_engineer` | `testing` | 独立设计测试用例，报告执行情况和缺陷复现步骤 |
| 代码审查员 | `code_reviewer` | `review` | 只读审查给定改动，按影响列出问题、位置、证据和修复建议 |
| 主 Agent（Pilot） | `pilot` | `coordination` | 根据宿主提供的目标、阶段、回执和异常建议下一步，仅允许宿主显式调用 |

## 角色注册

只读注册表 `ROLE_REGISTRY` 以 `Role` 为键。[意图路由](../workflow/intent/README.md)使用角色标识、`capability` 和 `description` 判断职责范围。完整的 `prompt` 由对应 Agent 使用，`ROLE_PROMPTS` 从注册表生成。能力标识不授予工具权限。

新增角色时，在 [prompts/](prompts/README.md) 编写专属指令，在[角色配置](role_prompts.py)中增加 `Role` 成员和对应的 `RoleDefinition`，写明能力标识、中文名称 `name`、适用范围和明确的职责边界。同步更新角色测试和说明。路由和[角色管理接口](../monitor/backend/README.md#角色管理)在进程重启后从同一注册表读取角色。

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

## 离线调用

在项目根目录运行 `uv sync --locked` 后，用 `uv run python` 执行以下示例。模拟模型返回预设文本，用于验证调用方式。实际使用时传入支持系统消息的 LangChain 聊天模型实例。

```python
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from workbench.agents import Role
from workbench.agents.role_agents import get_agent

model = FakeListChatModel(responses=["模拟答复"])
agent = get_agent(Role.PROJECT_MANAGER, model)
result = agent.invoke({"messages": [{"role": "user", "content": "梳理任务按状态筛选的验收标准"}]})
print(result["messages"][-1].content)
```

## 工作台资料隔离

[角色资料组装](role_agents.py)仅为显式开启[评测经验](../knowledge/README.md#代码评测隔离)的当前开发或返修角色附上命中参考。沿用系统消息资料区和预算，是否送达另由模型入口核实。

工作台角色组装时由角色入口启用 `include_missing_notice`。仅当本轮需要读取工作台架构、且 `Path.stat` 确认文件不存在时，才在检索后的参考资料段说明缺失及处理要求。此提示计入 `reference_chars`，不改变根规则。未选中、空文件或检索未命中不能证明文件缺失。非文件、权限或读取异常仍报错。LangChain 的 `Document` 和 `BaseRetriever` 只处理已加载的内容，无法区分这些文件状态。见[开发入口测试](../../tests/test_development.py)。

开发入口固定传入 `ProjectContext(workbench=True)`。五个角色只接收通用根规则、可用的[工作台架构](../ARCHITECTURE.md)及职责所需的通用测试与验收章节。缺少独立架构时不回退到根架构。当前项目显式模块须经宿主核准并位于 `workbench/` 下。原话、历史、角色线索和本地排序均不能扩大资料来源。

[工作台资料筛选](../context/workbench_docs.py)复用 LangChain 的 `ExperimentalMarkdownSyntaxTextSplitter` 定位二级标题，在检索前限定来源，空查询和无命中也不返回范围外章节。分段器不判断文档用途，故以受信文件和标题清单限定范围。通用测试章节只替换已核对的专用表述，发现未隔离的专用内容就停止加载。原文件保持不变。

工作台读取完整根文件并计入原始字节上限。五个角色共用同一份角色版规则，用户查询和阶段不影响此选择。保留前言和必读资料路径。对已核验的技术栈、职责、服务、复用、开发、日志和交付章节，合并重复说明并保留操作条件、权限、禁止项和检查要求。命名表去掉示例。入口分派与本地提交由入口主 Agent 负责，子角色保留再分派、提交和推送禁令、授权、独立测试和只读审查、返修上限等约束。任务验收原文不参与根规则精简。

角色版复用[章节切分](../retrieval/section_retriever.py)和 LangChain Markdown 分段器保留子标题、表格和代码围栏。分段器无法核实章节版本，故按标题和完整章节的 SHA-256 匹配，计算时只把 CRLF 统一为 LF。增改章节、未知版本或无法无损切分时保留相应原文。更新角色版前须核对整章差异及角色责任。发送前以相同方式复核公共段，缓存命中仍以模型回报为准。见[规则测试](../../tests/test_workbench_docs.py)。

在宿主指定阶段，若工作台根规则的已核对章节齐全，[角色指令](prompts/README.md#维护方式)省去这些章节已提供的重复说明。普通讨论和未核实的版本继续使用完整角色指令。只影响角色段，不改变根规则、权限及消息分段。

## 按任务选择项目资料

以下示例展示通用角色的调用方式。工作台开发入口另按[工作台资料隔离](#工作台资料隔离)限制来源。

不传 `context` 时使用 JobPilot 根目录，与启动程序时所在的工作目录无关。调用方通过 [ProjectContext](../context/project_context.py) 为某次请求指定可信项目的绝对路径和相关模块。以下示例在 JobPilot 根目录运行。

```python
from pathlib import Path

from langchain_core.language_models.fake_chat_models import FakeListChatModel

from workbench.agents import Role
from workbench.agents.role_agents import get_agent
from workbench.context.project_context import ProjectContext

model = FakeListChatModel(responses=["模拟审查意见"])
reviewer = get_agent(Role.CODE_REVIEWER, model)
context = ProjectContext(root=Path.cwd(), modules=("backend/config", "backend/logger"))
result = reviewer.invoke(
    {"messages": [{"role": "user", "content": "根据现有说明，列出数据库日志审查要点。"}]},
    context=context,
)
print(result["messages"][-1].content)
```

| 项目资料 | 读取规则 |
| --- | --- |
| `AGENTS.md` | 每次完整读取根目录规则，避免漏掉跨角色约束。缺失或为空时停止调用 |
| `ARCHITECTURE.md` | 存在时默认读取。与架构无关的任务可指定 `include_architecture=False` |
| 模块 `README.md` | 后端、前端、测试角色默认分别读取已有的 `backend/`、`frontend/`、`tests/` 说明。显式传入 `modules` 会替换默认选择，传入空元组可跳过。重复目录只读一次 |
| `tests/acceptance.md` | 项目经理和测试工程师默认在文件存在时读取。其他角色可用 `include_acceptance=True` 指定读取，设为 `False` 则跳过 |

文档使用 UTF-8，支持 BOM。显式指定的模块说明和验收清单必须存在且非空。文档总量上限为 64 KiB，超限时调用失败并提示缩小范围，避免静默截断约束。模块路径不得包含上级目录或隐藏目录，文档不能经链接重定向。

## 按章节检索

以下文档筛选和显式路径定位沿用原有边界。标准工具宿主可在提交给 Codex 前追加[工作台检索结果](../retrieval/README.md)。两条路径共用 [AST 解析](../retrieval/code_index.py)、[候选描述](../retrieval/code_search.py)与[本机调用](../models/query_features.py)。静态索引通过可选的 `on_tree` 回调将同一次解析结果交给路由和类型关联模块，避免重复解析。静态索引区分调用表达式与普通引用，可按需收集同一作用域的重复定义。调用方单独判断文件授权。测试指南仅精简已核对的当前章节。

[角色提示词](role_agents.py)使用末条用户消息和本轮任务标题、需求目标及两者的验收条件检索。历史和摘要不参与匹配。宿主用 LangChain 的 `AIMessage` 在本轮原话前放入任务材料，并用 `set_config_context` 单独标记本次是否提供。历史消息仿写标记不产生材料或授权，实际权限由角色和本轮配置决定。查询文字只能在上表已核准的文件内选择章节，不能指定读取路径、工具或权限。每次调用重新核验文件并计入原始字节总量，之后才执行[章节检索](../retrieval/section_retriever.py)。直接调用 `load_project_context(role, context)` 可查看全文，传入 `query` 可对照选取结果。

`AGENTS.md` 不参与查询筛选。其余文件按来源路径、原有标题和原文顺序展示。文档前言、通用规则、安全边界和跨模块约束随命中章节一起保留。以文档标题下的首层章节为单位，子标题、表格和代码块一起选取。按中文相邻两字、英文词、上下文相关词和用例编号匹配。

排除表达只影响章节选择。查询按标点、换行和转折分句，顿号并列的对象一起处理。“验证任务收集，排除历史记录”保留任务收集。“不应出现历史记录”和“历史记录不应出现”都排除历史记录。“不再加载”也支持这两种语序。“纳入”和“加入”共用去向判断。例如“不能把历史记录加入结果”和“历史记录不应加入最终输入”都只排除历史记录。“不得排除提交”和“不允许删除提交防重规则”仍检索提交。

每份文档按实际命中决定保留范围。只有排除对象命中时，保留其余章节，包括未点名的汇总说明。“本次”等引导语不会清空排除条件。

显式验收编号和 Markdown 标题锚点从原始查询提取，不受排除表达影响。提取普通关键词前，检索器用 `re.Pattern.sub` 将带锚点的行内链接替换为占位符，保留它在分句中的位置。这样，指向历史记录的链接即使写作“清单”，也不会因链接文字命中业务汇总表。锚点中的“离线”也不会单独召回其他离线验收。

查询和章节引用共用标题与用例定义行索引。指定 C01 时定位到开发上下文验收，避免反查提及 C01 的汇总表并展开其他业务编号。只在已读材料中沿选中章节和共用约束展开关联条件，循环引用只处理一次。例如[开发上下文验收](../../tests/acceptance.md#开发上下文离线验收)明确要求同时核对 D01–D10，因此保留两个完整验收章节。

工作台对默认附带的 `tests/README.md` 和 `tests/acceptance.md` 按文档保留命中章节、通用约束、测试临时目录及其关联章节。非空查询无命中时只带必保内容，无内容的文件省略。复用 LangChain `Document.metadata` 标明这两类默认参考资料，`BaseRetriever` 和 Markdown 分段器本身无法判断必保范围。白名单筛选后单独剩下的二级标题仍参与检索。空查询仍可查看范围内全文，显式要求的验收文件保留原回退策略。见[工作台检索用例](../../tests/test_project_context.py)。

工作台测试角色先按原文完成检索和关联验收展开，再用[已核验的测试说明](../context/workbench_docs.py)缩短默认附带的「测试临时目录」「监测接口与前端」两节，保留测试入口、隔离与清理要求及验收编号。沿用 LangChain Markdown 切分和章节 SHA-256 核对，分段器本身不能确认说明是否等效。未核验的章节、空查询、点名章节及直接查询 `tests/README.md`、`conftest.py`、`--basetemp` 时保留对应原文。验收文档和根规则不参与这一步。更新测试说明后先复核章节差异再维护摘要与摘要值，见[保留条件测试](../../tests/test_workbench_docs.py)。

在 `static` 和 `gemma_code` 调度中，如果原话明确指定单个监测台后端 Python 文件，且该文件名只匹配一组测试说明，就只带入「监测接口与前端」中对应的已核验说明。复用[排序器](../retrieval/project_ranking.py)的路径判断和文件词项。LangChain Markdown 分段器无法判断同一标题下哪些命令属于同一组，因此按原文版本归组。若出现其他主题线索、显式验收编号、跨端或多文件目标，沿用各组说明。完整测试边界、通用检查、临时目录要求及已选验收原文仍保留。见[主题与回退测试](../../tests/test_project_context.py)。

其他来源标题规则无匹配时保留全文。没有可分章节或无法无损切分的文件同样保留。标题含义模糊、未标注的依赖或同义表达仍可能影响匹配，编写说明时应将共用条件放在前言或明确的通用约束标题下，关联验收标明编号。检索完成后沿用现有预算与历史摘要流程，必保材料超限仍停止发送。

### 工作台本地排序

仅已记录的开发请求按[开发配置](../../backend/config/README.md)启用[本地排序](../retrieval/project_ranking.py)。直接加载资料或未启用本地排序时按标题筛选。排序不能删减根规则。用户明确给出 `workbench/monitor/backend/` 或 `workbench/monitor/frontend/` 路径且未同时提及业务目录或业务主题时，跳过同名的默认业务模块说明。显式指定的模块始终核验，不按用户文本补开文件。

仓库使用 `static`。启用 `gemma_code` 时，[角色选材](../retrieval/README.md#工作台接入)复用当前代码索引。两种模式均使用第 2 步的原话为文档排序，跳过提词与语义模型。[静态定位](../retrieval/code_search.py)只在工作台需求分析、执行、修复、测试和审查时提供最多三个不重叠的候选坐标。当前原话须在正向操作分句点名 Git 跟踪的相对路径。范围限 `workbench/monitor`、`workbench/monitor/backend`、`workbench/agents`、`workbench/workflow/intent`、`workbench/logger`、`workbench/workflow` 各目录直属 Python 文件，排除否定目标。最多四份，每份 256 KiB。历史、交接、模型输出及 import 均不能指定读取文件。每次复核[快照](../tools/file_snapshot.py)，仅在同一次调度内按路径和内容摘要复用解析结果。

角色入口复用现有项目资料区，`RecursiveCharacterTextSplitter` 和文档检索器不能解析 Python 作用域。[静态索引](../retrieval/code_index.py)使用标准库 AST 与相对导入解析，保留装饰器和限定名。基于源码词项 BM25、精确符号和标识符匹配排序，对候选内的一跳引用及有词项证据的调用方加权。静态引用可能漏掉动态分派或误判运行时绑定。未命中、文件不可用或索引失败时保留角色原有核查手段。日志只记固定事件及耗时，提示只增加坐标及核实说明。不得据此删减验收或扩大授权。见[索引](../../tests/test_code_index.py)和[角色提示测试](../../tests/test_code_search.py)。

`gemma_code` 勾选 B 后，在相同的授权范围内按 AST、BM25 和一跳引用选出最多 8 个有匹配证据且范围不重叠的符号。此阶段放宽静态排序的相对分数门槛，保留正分要求。仅向[本机 Gemma](../models/query_features.py)提供本轮原话、限定名、类型或形参和候选内引用编号，省去函数体、注释、历史及角色答复。模型只能在候选中推荐最多 3 个互异编号。程序用 Pydantic 严格校验完整 JSON 整数数组和编号范围，映射回可信符号及行号。不会用模型文字打开文件或发起操作。

一次调度最多选择一次，按项目根目录、目标清单与文件内容摘要复核后跨角色复用。点名定位与[全库预检索](../retrieval/README.md#工作台接入)共用一次判断。精确命名、指定路由或候选少于两项时跳过模型。空选、超时、模型不可用、答复无效或文件变化时按当前快照静态定位，不重试。角色核查实际实现与调用方，错漏时用本角色权限内的搜索和读取工具补查，保留独立测试和只读审查。复用下文第 1 步的回环客户端、提示模板、上下文预算、15 秒超时上限和追踪隔离。独立代码评测的候选选择依赖题库，不能直接提供开发请求内的候选授权和快照校验。监测只记录选中、空选或失败以及耗时。

角色系统消息只提供坐标。[工作台适配器](../tools/README.md#标准工具)在同一调度中可一次性取用同一目录与阶段的候选和内容摘要，复核后提供有限的代码片段。候选最多补至四处，仅在已选文件内利用 AST 的直接引用关系，不按交接内容或导入路径另开文件。下个角色重新核对当前快照。LangChain 角色回调、共享指令和本机定位模型不接收这些代码片段。

在修复、测试和审查阶段，[定位计划](../retrieval/code_search.py)优先提供本次调度观察到变化的定义。按项目根目录和文件隔离已有 AST 缓存，首次读取没有比较依据。内容变化时按当前静态门槛取最多八个命中，与先前选中且当前仍唯一可核实的同名变化定义一起排序。优先新增和内容更新，其次是仅移动的定义，仍最多给出三个不重叠坐标。已有同文件一跳补充也按此顺序筛选。变更本身不能授权新路径或无关符号。

`current_source_plan` 一次性返回候选与对应文件摘要，并为变化项给出当前行号。同名定义按共同前缀定位第一处差异，尾部删除时取当前末行，新增或仅移动取起行。测试读取后审查仍可用最新线索，消失或重名的定义不再沿用。坐标只供复核，无法判定变更人，也不能代替 Git 差异。复用 [AST 索引](../retrieval/code_index.py)和已有快照，无额外文件读取或模型调用。LangChain 文本切分器不保留这些作用域和跨阶段的行号关系。见[隔离与复验用例](../../tests/test_code_search.py)。

可选文档排序模式及共用步骤如下。

1. [Gemma](../models/query_features.py) 每次调度至多分析一次当轮原话。复用 `get_assist_llm`、`create_ollama`、LangChain `ChatPromptTemplate` 和 `invoke`，只发往本机回环地址，超时上限 15 秒。隔离外层回调和追踪。通用 JSON 解析器允许补全残缺内容，故用 Pydantic 严格校验完整数组。至少三个有效词才参与评分，词项还须匹配正向查询。失败改用原文，不重试。
2. 复用 `RecursiveCharacterTextSplitter` 生成最多 300 字符的评分片段，相邻片段可重叠 35 字符。锁定环境没有社区 BM25 检索器和 rank-bm25，使用标准库 SQLite 内存 FTS5 的 `bm25` 对中英文去重词项排序。工作台路径明确时优先选择监测台相关片段。保留文件名中的特征词命中、点名的测试链接、显式章节、编号、锚点与关联约束。其他片段要有至少两个匹配词或提词命中，分数达到首位的 78% 才选入。按完整章节返回。工作台命中后，其余有共用章节的文档可只保留前言和共用内容。缺少可信匹配或 FTS5 不可用时沿用标题规则。
3. [可选语义排序](../retrieval/semantic_rank.py) 在 CPU 上使用已缓存的 BGE 和交叉编码器。复用现有 BGE 私有加载器、维度、前缀和分词上限常量、LangChain `HuggingFaceEmbeddings`、`measure_vector_norm`，避免启动业务日志。升级时同步验证这些私有接口。联合排序按词项 60% 和余弦 40% 加权。LangChain `BaseCrossEncoder` 只定义评分接口，使用 Sentence Transformers `CrossEncoder.predict` 对前六个片段按名次加分。缺模型或超长时逐级退回，不下载模型。

同次调度复用提词和按词项与原文摘要索引的排名，重新核对权限及文档。角色不共享对话、授权或验收结论。模型借用期间最多缓存 512 份按内容哈希索引的向量，只重算新增和变更片段。最后一位使用者退出即释放。开发日志只记固定事件和耗时，不记文本或向量。见[排序](../../tests/test_project_ranking.py)、[提词](../../tests/test_query_features.py)、[语义](../../tests/test_semantic_rank.py)测试。

### 复用与验证

- 使用 langchain-core 1.9.5 的 `BaseRetriever.invoke` 和 `Document` 保存来源及所选标题。检索器只在本轮使用，禁用检索的外层回调和远程追踪。角色链沿用 `with_listeners` 统计耗时与失败。通用 `Blob.from_path().as_string()` 会读取整个文件，不能执行累计字节上限，因此沿用项目的受限二进制读取。
- LangChain 的检索器和 Markdown 切分器不判定中文排除表达的作用范围或验收编号的引用方向。[日志摘要](../logger/event_labels.py)只按固定主题归类，不保留逐章匹配所需的词和引用。因此在检索器内用标准库 `re` 区分排除对象、结果去向和禁止删除的要求，复用定义索引解析编号。复杂嵌套否定仍可能有歧义，关键验收宜明确写出编号。
- langchain-text-splitters 1.2.0 的 `MarkdownHeaderTextSplitter` 会去除缩进和行尾空白。改用 `ExperimentalMarkdownSyntaxTextSplitter(strip_headers=False)`，逐字核对切分结果与原文，遇到分隔线丢失、围栏不完整等情况回退全文。
- [资料测试](../../tests/test_project_context.py)覆盖原文、排除表达、汇总表、关联条件和读取限制。[角色测试](../../tests/test_role_agents.py)覆盖同一角色并发、文档更新和日志隔离。[模拟独立测试](../../tests/test_development.py)对照全文和检索结果，另将含前置或后置排除的固定虚构需求送入模拟 CLI，核对权限前缀、XML 转义、验收原文和回执契约。运行方法见[测试说明](../../tests/README.md#开发角色路由与上下文预算)。数字只代表本机输入估算，不代表模型累计用量或耗时。

## 开发角色的上下文与授权

[路由器](../workflow/intent/intent_router.py)核验角色、阶段和本轮授权后，通过 [invoke_role](role_agents.py) 单独调用每个角色。langchain-core 1.9.5 的 `with_listeners` 合并配置时会再次读取外层链，可能覆盖传给 `invoke` 的请求编号、阶段或执行角色。每次通过 `set_config_context` 重新绑定本轮角色配置，保留 Agent 自身的日志监听器。只读调用的执行角色为空。历史、摘要和任务材料都不能设置这些值。

项目经理定稿和拆分时，[Codex 角色契约](../models/role_contract.py)区分宿主已核验的本轮执行授权和当前角色的只读职责。授权提示取自路由器核验的本轮宿主授权，澄清后的只读规划使用仅规划提示。该状态复用每次调用的 `set_config_context`，只用于生成这两个阶段的提示。写入、测试和工具权限仍由各阶段的宿主检查独立决定。

每次调用独立复制历史消息，保留可信来源编号。当前任务材料作为参考消息排在历史之后，本轮原话始终是末条用户消息。角色入口复用 LangChain Core 1.9.5 的 `RunnableLambda` 和消息类型，读取项目资料后直接调用绑定的模型。工作台角色会话由 Codex App Server 创建。直接在 Agent 上添加 `SummarizationMiddleware.before_model` 无法计入后续拼入的系统消息、权限说明和回执契约。开发模型统一在[最终输入](../context/README.md#最终输入与摘要使用记录)上调用 `prepare_context`，按每个角色的实际输入分别判断是否压缩。只压缩能回查的历史前缀，保留项目规则、澄清、验收条件和当前需求原文。关闭配置时沿用原始输入。其他通用聊天模型不自动接入开发上下文库。

调用获得非空答复后，可在[会话库](../context/README.md#上下文存储与追溯)通过 `usages_for_request` 按角色和阶段查看实际使用记录。普通角色阶段为 `role`，规划、执行、验证和修复沿用各自阶段。相同摘要由不同角色或同一角色多次使用时，各次调用都可独立回查。预算、摘要或持久化失败会停止流程，保留已有回执。结果未确认时禁止重跑。模拟覆盖见[开发入口测试](../../tests/test_development.py)。

## 使用边界

独立测试调用通过 LangChain 的 `set_config_context` 传入 `jobpilot_single_development`。仅当宿主在本步提供的 `development` 列表恰有一个开发项时置真。该值每次调用重新计算，只供 [CLI 适配器](../models/codex_model.py)选择验证指引，不从用户原话、历史或项目资料推断，不影响权限或验收标准。

- [get_agent](role_agents.py) 接受 `Role` 成员或上表的调用标识。首次使用时绑定角色提示和模型，使用 LangChain Core 的 `with_listeners` 接入[开发 LLM 日志](../logger/README.md)。Pydantic 校验请求上下文，项目代码只负责选择文档、限制读取范围和管理角色实例。
- 模块用锁保证同一进程内每个角色只初始化一次。不同角色可以共享模型，也可以分别使用不同模型。重复获取同一角色时须传入首次绑定的模型对象，换用其他对象会抛出 `ValueError`。
- 模块不在单例中保存项目文档或会话历史。对话只接受用户消息和助手历史消息，调用方按需提供代码片段与验证记录。项目资料会随系统消息交给所选模型，只能使用获准提供给该模型的资料。禁止从用户输入直接构造项目路径。
- 各角色独立调用，项目经理只建议分工。通用 Agent 不绑定文件或命令工具。[开发入口](../workflow/README.md)注入本机 Codex CLI 聊天模型。只有前端、后端和测试角色设置了 `can_execute=True`，还需要本次授权、执行意图和允许写入的开发配置。新角色默认只读，角色提示词不能授予执行权限。
