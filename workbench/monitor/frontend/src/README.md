# 监测页面源码

[请求历史](History.tsx)在每张有日志的卡片里、时间下方右对齐显示耗时、Token 和工具调用次数。沿用该请求的 `Trace.elapsedMs`、`tokens(trace)`、`Trace.toolCount` 和 [现有格式化函数](labels.ts)。缺失的耗时和 Token 显示破折号，零值照常显示，日志窗口外的任务仅显示已保存的信息。窄栏按整项换行。详情标题栏的「恢复默认布局」复用 [DockReset](MonitorDock.tsx)，复制请求编号可在「请求与需求」或原任务面板中使用，错误筛选仍在事件日志中。直接展示已有日志投影，无需额外读取或 LangChain 回调。见[页面回归](pilot-flow.test.ts)。

[角色管理](RoleManagement.tsx)进入 `#agents` 时复用同源 `request` 和 `useTaskRead` 读取角色注册表的公开字段，离开时取消在途请求，失败后可手动重试。表格展示名称、职责和执行权限。打开角色的[推理强度设置](RoleSettings.tsx)后读取当前档位和服务端核实的选项，可保存已验证的档位或恢复默认。保存带原配置版本和当前模型，回执与提交内容匹配后才提示成功。配置冲突或结果无法确认时，重新读取服务端状态后才能编辑。保存后的配置供新任务使用。只读审查 Agent 的设置入口沿用已有只读权限。[导航回归](navigation.test.ts)核对刷新直达、空列表和异常响应，[设置回归](agent-settings.test.ts)核对逐角色保存、读取、档位不可用、冲突和回执校验。浏览器复用现有请求与 React 状态，实际模型能力及任务配置由后端核验。

[返修历史测试数据](task-fixtures.ts)用标准 `structuredClone` 复制计划。浅拷贝会让测试修改共享任务和依赖，导致同一进程中的后续用例读取到错误状态。[流程回归](execution-flow.test.ts)核对各次调用与原计划相互独立。该测试数据不进入产品运行流程。

[RAG 定位对比](RagComparison.tsx)复用 Gemma 对照样式、`ratio`、`duration`、`formatCount`，用独立的 `useTaskRead` 和同源 `request` 读取 `GET /api/rag/comparison`。[对比契约](rag-comparison.ts)复用 `count`、`isObject` 和 `isGemmaModel`，仅同模型、同样本组且后端配对摘要一致的轮次进入对照列。LangChain 的提示、文档加载与解析切分、检索、模型和回调接口均不参与浏览器的历史汇总展示。Gemma 历史检索报告没有这组提示送达及配对摘要，故分开校验。见[切换和失败隔离回归](rag-comparison.test.ts)。

[知识接口](knowledge-api.ts)用现有来源映射识别 `procedure`，供[知识库与试搜](KnowledgePanel.tsx)展示「自动提炼」及来源筛选。分类和验证依据由后端提供，页面不根据标题或关键词推断。见[知识回归](knowledge.test.ts)。

[代码评测](SwePanel.tsx)按 JP 工作台作答的 `rag_learning: true` 标识独立实验，缺少请求或计量归档时仍保留。标记与 `rag_assist.status = off` 互斥。[报告校验](swe-report.ts)通过 `hasLearning` 在 `pairedCases` 阻止整轮与直连配对，阶段、工具与逐题结果复用同一判断。[Gemma 辅助](SweAssist.tsx)停用历史对照，[RAG 辅助](SweRag.tsx)按学习实验和普通组分别小计。LangChain 回调不判断评测分组，前端直接读取已有历史接口，不运行模型。见[轮次回归](swe-report.test.ts)、[计量缺失](swe-tools.test.ts)与 [GP 隔离](swe-gp.test.ts)。

[知识页面](KnowledgePanel.tsx)与[样式](knowledge.css)按需加载。[知识接口](knowledge-api.ts)复用同源 `request`、`validText`、`count` 和 `isObject`，分别校验 `GET /api/knowledge` 的目录与开发统计、`POST /api/rag/search` 的命中项和分数。仅向检索接口发送去除首尾空白的单行问题，由[服务端](../../backend/knowledge_api.py)做最终校验。来源、正文与验证依据只按纯文本显示。沿用 `useTaskRead` 的取消与过期保护，仅这两个页面将超时设为 45 秒以等待本地模型首次加载，不轮询或自动重发。见[接口和交互回归](knowledge.test.ts)。

已核对 LangChain Core 1.9.5 的 `BaseRetriever`、`BaseLoader`、`BaseDocumentTransformer`、`ChatPromptTemplate`、`BaseChatModel`、`Runnable.with_listeners` 与 LangSmith `Run.latency`，以及 `HTMLHeaderTextSplitter`、`RecursiveCharacterTextSplitter`、`ChatOllama` 和 `QdrantVectorStore`。这些 Python 接口不负责浏览器的目录筛选、导航或证据展示。检索与排序保留在服务端，前端复用 React 和现有图标，不新增依赖。

错误案例的评测编号以 `e-` 开头，轮次复用[代码评测的 isId](swe-report.ts) 校验。运行日志与无采集批次的桌面故障编号以 `l-` 开头。这两种前缀的详情须没有训练样本、审核记录或转换结果。缺失请求编号时不构造链接。按题号搜索匹配标题，按轮次搜索匹配 `round_id`。案例库将列表与训练集的来源缺口合并为一条黄色提醒。相同的无效记录数只显示一次，两个读数不相加。请求失败仍单独提示。

[RAG 效果](RagEffects.tsx)复用[评测面板、指标卡和耗时格式](EvaluationParts.tsx)、[百分比](evaluation.ts)及 `useTaskRead`。进入页面或手动刷新时，[统计接口](rag-effects.ts)通过同源 `request` 读取 `GET /api/rag/effects`，用 `isObject`、`count` 校验查询总量、反馈、分组与各指标分母。窗口切换只读取同一快照。失败时不保留旧结果，任务历史缺失时仍显示查询记录。LangChain 的 `Runnable.with_listeners` 和 LangSmith 的 `Run.latency` 不负责展示请求级统计或核实任务分组，浏览器只渲染[后端观察统计](../../backend/rag_effects.py)，不执行检索或模型调用。见[组件与契约回归](rag-effects.test.ts)和[统计口径](../README.md#rag-效果)。

同一份周期快照中的 Gemma 统计沿用[辅助环节名称](model-settings.ts)、`Panel` 和现有比例校验。严格核对[分环节统计](../../backend/gemma_effects.py)的顺序、分母和缺失值，D/E 联合调用与桌面 B 单列。切换「命中与纠错」和「记录覆盖」只更新本地视图。样本不可用时保留其他有效面板。仅所有周期均无 `gemma` 且原契约完整时兼容旧版服务，明确提示重启。LangChain 的模型回调无法证明程序采纳或人工核验，界面仅展示后端已关联的证据。

RAG 效果、知识库、RAG 检索和错误案例库不依赖实时日志。在 [Monitor](Monitor.tsx) 进入 `#rag-effects`、`#knowledge`、`#rag` 或 `#cases` 时，[useEvents](use-events.ts) 释放或跳过 SSE，避免长连接占用同源请求名额。此时隐藏实时状态和接收控制，其他页面仍遵循用户的暂停选择。

[错误案例库](ErrorCases.tsx)在 `#cases` 按需加载，只读展示异常记录。复用 `useTaskRead`、[请求链接](request-link.ts)、阶段名称和耗时格式。首次进入、刷新和更改筛选后不预选案例，点击左侧列表项才获取详情。[案例接口](case-api.ts)复用同源 JSON 请求、取消信号与字段检查，保留既有响应契约校验。详情过期或读取失败时不沿用旧记录。见[模拟回归](error-cases.test.ts)。

[错误案例训练集](CaseDataset.tsx)和[样式](case-dataset.css)供案例库及训练样本页共用。[客户端](case-dataset.ts)复用同源 `request`、`caseDate`、`count` 和 `isObject` 校验 [API](../../backend/dataset_api.py)。`useTaskRead` 进入时读取 `GET /api/cases/dataset`，生成中每三秒查询，离开时取消。仅案例库显式点击可向同一路径 POST 固定生成动作。失败只复查状态，不重发。下载向 `/api/cases/dataset/download` 提交完整版本。JSON 客户端不能处理原始文件，使用同源 `fetch` 读取非空 NDJSON Blob，复用[题库下载](question-bank.ts)的对象 URL 创建和释放。LangChain 提示词及模型接口不处理浏览器下载和轮询，模型调用仅在服务端进行。见[契约与交互测试](case-dataset.test.ts)。

训练样本按后端记录的失败原因区分答复达到长度上限、空白答复、意外工具调用或推理内容等情况。配置模型不代表实际答复来源。无法核实响应模型或没有收到答复时，页面只允许查看或拒绝，后端仍需[校验纠正资格](../../../capture/candidate_answers.py)。已收到的空白答复可纠正。

桌面旁路仅支持 B 环节。列表、详情和审核回执的 `origin: "desktop"` 必须一致。详情同时核对 `metadata.source` 与 `feedback.desktop`，按候选卡号展示实际用材。编号从 1 开始，须唯一且在范围内。空数组仅说明未使用列表内材料，候选外用材单独提示。复用同源请求、React 表单和提案接口，成功答复可原样提交。后端负责校验原答与核验权限，页面不接触模型或训练流程。

[训练样本](TrainingSamples.tsx)按需加载，复用设置的 A–I 名称和 useTaskRead 单次读取。左侧筛选本地摘要。[单条审核](SampleReview.tsx)以编号和版本隔离表单，原文仅作文本显示，不写浏览器存储。[候选客户端](candidate-api.ts)复用 JSON 请求与取消信号，补充响应结构、版本和审核回执校验。错误只用固定提示，413、422 可编辑，其余提交异常需重新读取。见[契约测试](candidate-api.test.ts)与[页面测试](training-samples.test.ts)。

[辅助测试集对比](GemmaAssist.tsx)逐行显示测试集编号和名称。[前端校验](gemma-assist.ts)按[辅助报告契约](../../backend/assist_report.py)校验 `offline.assist`，检查卷别、组序、分母和用量。沿用只读刷新、完整编号选轮、`ratio`、`formatCount` 与 `duration`。旧响应没有辅助卷时仍能显示独立报告。选轮使用 React 本地状态，不发起模型请求。见[契约与组件测试](gemma-report.test.ts)。

[三方对照](gemma-compare.ts)校验 `offline.compare` 及共同排除项，复用原有分组、分数和用量校验。对照卷单列尝试数，核算平均耗时时保留不计分项。三列按完整编号选轮、按组别对齐，[逐题表](GemmaCases.tsx)只对齐同范围同角色的结果，旧单路汇总不补明细。[模拟对照](gemma-demo.ts)复用分组和渲染路径，在内存生成两轮独立样例，不读取实测。Python LangChain 模型、文档、检索与耗时回调不参与前端展示。见[模拟数据测试](gemma-demo.test.ts)。

[选材专项](GemmaEvidence.tsx)展示分项和失分详情。[验证与统计](gemma-evidence.ts)按 [EvidenceReport](../../../evaluation/evidence_report.py) 的题号、分卷、阶段和计量限制检查 `offline.evidence`。由 `evidenceRates` 按首个失分环节还原分项分母，由 `evidenceScore` 汇总非 E 组的主定义检索指标与全卷成本。旧档缺少选出与排名记录，保留完全正确率，不从整题通过率推算其余检索指标。参见[分卷样本](gemma-evidence-fixture.ts)和[契约及组件测试](gemma-report.test.ts)。

[Gemma 评测](GemmaPanel.tsx)通过 `#gemma` 懒加载，可见时用 `useTaskRead` 轮询[只读接口](gemma-report.ts) `GET /api/gemma`，沿用超时、失败保留和取消旧读取机制。页面展示辅助测试集、离线检索、选材专项和离线工具筛选实验。GP 报告由代码评测页读取。保留 `isGemmaReport` 对完整接口的契约验证。

[归档时间比较](gemma-assist.ts)复用原生稳定排序和 `Date.parse`，补齐 Python 时间戳中的微秒差异。`assistHistory` 合并三方和单路实测后按时间升序展示，同刻对照在前，默认优先选最新对照。`RetrievalPanel` 仍将专项与普通检索归档按时间倒序合并到 Gemma 列，同刻专项排在前面。React 通过完整编号保留手动选择，缺档不自动替换。专项隐藏普通检索两列的选择，切回时恢复。表头、检索质量、样本与成本共用同一套展示，复用 `ratio`、`formatCount` 和 `duration`。

普通检索复用 `validScore` 核对样本、比例和计量，同一报告内用 `known_tokens` 与 `unknown_usage` 判断能否展示差额。排序指标按各列实际样本展示，复算初排时标注来源。缺少排序依据时保留空值。LangChain 的检索、模型与回调接口不提供浏览器选列和归档展示，页面无模型请求。见[组件与接口测试](gemma-report.test.ts)及[导航测试](navigation.test.ts)。

[调用关联](trace.ts) 在请求内按角色和宿主调用编号分隔工具，复用原事件、链耗时及用量统计。[执行流程](execution-flow.ts) 将有编号的调用与[调度和回执](task-api.ts)关联，按次生成节点和工具分组。窗口截断时只保留可见证据，缺号、角色冲突或重复启动不猜配。见[交错调用](trace.test.ts)和[返修关联](execution-flow.test.ts)。

项目经理的规划调用由 [开发入口](../../../workflow/intent/intent_router.py) 校验并保存，没有执行回执。页面复用 [TaskState.phase](../../../workflow/intent/task_state.py) 在[原任务接口](../../backend/task_api.py)中提供的阶段和成果字段。仅在同阶段最后一次调度有可核实编号时标注保存结果，早期澄清调用不沿用最新成果。需求文档须已就绪，计划还须有调度和子任务。单独的 LangChain 链结束事件不能证明成果已通过业务校验。展示结果不影响决策、授权或交付。见[页面回归](task-panel.test.ts)。

[单次调用详情](CallDetails.tsx)和[样式](call-details.css)复用现有节点、调度快照、工具明细、比例与耗时格式。[统计](call-metrics.ts)按字段核对可见的 `turn.completed`，缺项或子项超出所属轮次时不拼出完整值。工具复用已配对事件，排除运行中估时和倒序时间。核对了 LangChain 1.7.0 和 Core 1.9.5 的运行回调，直接使用 [log_chain_end](../../../logger/langchain_events.py) 已记录的根链和模型子调用耗时。回调不提供浏览器日志窗口的完整性判断和快照关联，前端只补展示统计，无新增请求、模型调用或依赖。见[统计测试](call-metrics.test.ts)和[交互测试](task-panel.test.ts)。

[任务面板](TaskPanel.tsx) 仅在 [503 明确标记缺失调用历史](../../backend/README.md#原任务人工决策) 时暂停当前详情的自动重读。手动重新读取可恢复，其他读取故障沿用原轮询。页面复用原生 fetch 和 React 状态，无需模型调用。

[实际分派](DispatchDetails.tsx)按角色展开[工具明细](../../backend/README.md#原任务人工决策)，沿用同一任务查询和纯文本渲染。计数、耗时及明细总和由 [dispatch.ts](dispatch.ts) 校验，缺测不展示，零毫秒且确实执行的步骤保留。前端仅使用聚合值，明细不参与授权。见[任务详情测试](task-panel.test.ts)。

搜读质量复用 [ratio](evaluation.ts) 展示百分比和原始计数。只在 `read_quality` 四项完整且分母符合[接口约束](../../backend/README.md#原任务人工决策)时显示，历史调用缺失该组时保留原有缓存明细。见[任务接口测试](task-api.test.ts)。

可选的 `read_recovery` 沿用同一计数校验和百分比展示逻辑。段数、区间数和请求次数分别显示，不用截断段数推断截断率。页面只接收聚合值，不能据此发起续读或获得文件权限。见[工具明细回归](task-panel.test.ts)。

可选的 `read_followup` 用 [hasCounts](dispatch.ts) 校验八项计数。七类首批搜读结果之和须等于 `read_recovery.opened` 且大于零，另计的 `confirmed` 不得超过签发总数。首批按编号续读次数不得超过全部成功续读次数。未记录时不显示。沿用任务接口的纯文本展示，不接收路径、选择器或编号。见[接口边界测试](task-api.test.ts)。

[角色对比](swe-breakdown.ts)复用已有响应分类计算单次调用内最长连续搜读，不合并不同调用，缺失轨迹时留空。[评测面板](SwePanel.tsx)按本侧有缓存记录的已判题统计公共预热占未缓存输入的份额。复用已有配对及缓存计数，LangChain 链级回调不提供 CLI 响应序列或预热分母。见[阶段测试](swe-breakdown.test.ts)与[缓存测试](swe-cache.test.ts)。

[模型标识](ModelBadge.tsx)复用事件流和 [readAssistConfig](assist-api.ts)。[型号提取](labels.ts)按请求与节点反向读取最近的模型请求，遇到恢复或新请求边界即停止。通用轮次事件不推断供应商。只有旧的 Gemma 或来源缺失的轮次需要补读同源配置；配置始终单独标注。前端不访问模型，LangChain 回调和型号过滤由后端负责。见[组件测试](model-badge.test.ts)。

按请求组织来自同源接口的开发事件，在浏览器中绘制流程图、显示详情和筛选日志。题库页面只解析用户主动选择的文件或输入文本，前端不直连模型和数据库。

- `main.tsx` 挂载 `Monitor.tsx`，统一管理请求选择、节点选择和筛选条件。`History.tsx` 展示可搜索的请求历史。
- [系统设置](ModelSettings.tsx)仅在 `#settings` 挂载。[样式](model-settings.css)复用监测台主题变量。[模型接口](model-settings.ts)复用 `useTaskRead`、`json-request.ts` 与 `isObject` 读取同源 `/api/model-settings`。保存只提交主 Agent、辅助模型、`gemma_stages` 和原版本。九项小写键 a–i 必须齐全且均为布尔值，逐项比对保存回执。失败不自动重试。顶栏按需重读缺失型号的配置，进入辅助任务重新读各任务型号。LangChain 的模型、文档、检索及回调接口不能处理浏览器设置交互。清单、授权和持久化由服务端负责。见[设置测试](model-settings.test.ts)。
- 「Gemma 辅助环节」使用九个 React 受控复选框和 `aria-describedby` 分别说明[A–I 的作用](../../README.md#系统设置)。A–H 使用 `retrieval_override`，I 使用 `summary_override`，未指定时跟随辅助模型。新启用或更换有效型号时核对本机 Gemma，离线仍可保留或关闭已有选择。「全选」「全不选」和单项改动都先更新草稿，保存或撤销沿用原入口。
- [Navigation.tsx](Navigation.tsx) 集中维护[两级导航](../README.md#页面导航)的名称、地址和开放状态。预留页只展示静态说明和相关入口，不挂载业务组件。启用页面时保留原地址，将对应项改为实际视图并在 [Monitor.tsx](Monitor.tsx) 接入组件。原生链接和 `hashchange` 同步当前页面，其余地址片段交给 `readRequestPin` 校验。
- 概览、实验和对比复用同一评测组件，切页回到顶部并保留已有读取。浏览器路由和视图状态由 React 管理，Python LangChain 的模型、加载、检索和回调接口不处理浏览器导航，无需新增依赖。[导航测试](navigation.test.ts)覆盖预留入口、页面直达、对照选择、暂停与返回。
- `evaluation.ts` 与 `task-api.ts` 校验交付状态和提交编号。质量评测及原任务面板只读展示服务端结论，浏览器不核准交付，不修改历史流程记录。
- [日常开发](DailyPanel.tsx)在 `#swe-daily` 复用 `useTaskRead` 读取同源 `GET /api/daily`，切换时暂停 SWE 报告请求。任务下拉复用 SWE 的工具栏和原生选择器样式，保留状态及关键字筛选，区分工作台任务与桌面交付登记。桌面选择从同一列表读取核验数据，「已核验交付」只筛选工作台任务。[数据校验](daily-report.ts)复用任务枚举、编号、计数和时间校验，单独核对交付与提交号的关系。缺少用量显示「—」，不参与合计。LangChain 回调不判断任务快照的交付状态，浏览器只展示后端核对结果。见[契约测试](daily-report.test.ts)与[视图测试](daily-panel.test.ts)。
- [单任务详情](DailyDetail.tsx)通过[详情契约](daily-detail.ts)读取同源接口。[日常表格](DailyTable.tsx)复用 SWE 分区样式，导航定位各分区，阶段工具只关联匹配的调用记录。[辅助表格](DailyAssistance.tsx)汇总已记录的模型调用和检索，逐条记录可展开。选中任务或列表版本变更时重新读取，只展示编号和版本相符的结果。复用调度资料、用量格式化、运行监测链接和请求取消。
- [代码评测](SwePanel.tsx)与[样式](swe-panel.css)由两个视图共用。`#swe` 继续展示独立 SWE 对比。评测总览、阶段对比、工具对比、角色对比和逐题验收共用置顶选择与导航，复用 `useTaskRead` 读取[同源历史报告](../../backend/README.md#代码评测报告)。[对比选择](swe-comparison.ts)用原生 localStorage 只保存两侧轮次编号。左侧固定直连，右侧固定工作台。`compareCases` 按题号、需求、版本和用例数匹配，[报告校验](swe-report.ts)用 `measuredCases` 按指标筛选本侧 `isJudged` 的记录。只有两侧样本数都等于 `pairedCases` 中该指标的共同覆盖数且非零，才允许标差异。总览仅在整套题均可比时标差异。LangChain 监听器提供链级记录，无法配对本机历史报告或判断前端指标的可比性。[组件测试](swe-report.test.ts)与[选择测试](swe-comparison.test.ts)覆盖选择联动、刷新恢复、缺测降级和版本变化。
- [EvaluationPanel.tsx](EvaluationPanel.tsx) 和 [evaluation.css](evaluation.css) 按需加载。[evaluation.ts](evaluation.ts) 校验[评测接口](../../backend/README.md#质量评测接口)返回的计数、时间、版本及结果，按日期或版本汇总。复用 `quality.ts` 的失败分类及 `useTaskRead` 的超时和旧请求丢弃逻辑，间隔为零时仅主动刷新。[测试](evaluation.test.ts)覆盖分母、缺失值、分组与无效数据。
- [GP 计量校验](swe-gp.ts)复用安全整数、角色和入口检查，校验角色阶段、各侧总量和操作计数。[GP 面板](GpUsage.tsx)复用角色名称、耗时、占比及既有表格样式。浏览器只读取历史，不运行模型；Python LangChain 的模板、加载器、HTML 切分、转换、检索与模型回调不能校验历史报告的材料摘要或渲染前端。见[GP 校验与组件测试](swe-gp.test.ts)。
- [Gemma 辅助区](SweAssist.tsx)只取右侧 JP 轮次的 `platform.gemma_assist`，由[辅助计量校验](swe-assist.ts)复用 `count`、`isObject` 核对阶段、成功次数和精简送达计数。JP-001 的运行时 Gemma 可带 `comparison`，由[报告校验](swe-report.ts)复用 `isId` 核对基线编号。旧报告无此字段时保留原有统计。后端负责配对和计算，前端复用 `formatCount`、`ratio` 分别展示[两项估算和整轮收益率](../README.md#代码评测)，独立于工具精简统计。沿用[报告测试](swe-report.test.ts)核对格式、历史切换与缺测。LangChain 的模型回调提供原始用量，无法判断浏览器所选轮次和展示范围。
- [RAG 辅助区](SweRag.tsx)复用右侧 JP 轮次选择和历史读取，仅对有请求编号的工作台结果接收可选 `rag_assist`。[校验与汇总](swe-rag.ts)复用 `validText`、`count`、`isObject`，按 `recorded` 条目计算，区分未知、未开启与真实零次。按调用顺序展示[评测专用知识](../../../knowledge/trial.py)的版本、命中和自报采纳，复用 `roles`、`duration`、`formatCount` 和整题验收标签。LangChain 提示词与模型回调不提供浏览器轮次选择及交付核对，前端不运行检索、分词或计费。见[报告回归](swe-report.test.ts)与[GP 隔离回归](swe-gp.test.ts)。
- 运行时策略按题展示[跳过原因](gemma-skips.ts)，按点名定位、全库预检和搜索筛选分组。每次跳过仅展示首个原因，独立于调用、失败和节省量。旧报告缺少 `skips` 时显示未记录，空对象表示无跳过记录。JP 和 [Gemma 接口](gemma-report.ts)共用固定原因、正安全整数和合计校验。普通请求的日志在运行监测中查看，Gemma 页仍只展示离线报告。LangChain 回调无法观察调用前的跳过判定，前端只读取宿主计数。见[接口测试](gemma-report.test.ts)和[按题展示测试](swe-report.test.ts)。
- [阶段与角色统计](swe-breakdown.ts)复用 `usageMean`、`toolGroups` 和 `cacheRoles`。`stageComparison` 按响应内工具标签并集归入十个平铺阶段，工具可分项计数，响应不可重复计量。全程使用原始阶段和去重工具总数。缺少逐响应明细不推断组合，新旧验证标签混用时关闭相关行差异标记。`roleComparison` 另按实际角色累计，复用[调用校验](swe-cache.ts)的 `cache_calls` 与逐响应记录。角色面板下方用 `cacheStats` 单独汇总本侧已判题的缓存记录。JP 直连有三条 `cache_calls` 时按主子顺序展示，`callLabel` 同时供工具展开使用。多线程耗时是全局相邻计量更新间隔，不展示独立首响时延。见[阶段和角色测试](swe-breakdown.test.ts)与[缓存测试](swe-cache.test.ts)。
- [工具校验](swe-tools.ts)复用角色、安全整数和对象校验，对照 [tool_counts 和 tool_trace](../../backend/README.md#代码评测报告) 核对阶段、总数、调用顺序与首响。`toolSubtypes` 优先采用后端协议子类，旧记录仅依据已保存的标签识别。`toolGroups` 映射默认八分类。只有工具面板提供行内明细，按分类、原始阶段、类型或操作展开。`toolComparison` 分侧汇总已判题明细，`toolMeans` 和明细共用 `traceRows`，全程直接统计原始工具列表。估算值沿用后端 LangChain `count_tokens_approximately` 的结果，前端不接收原文。见[工具测试](swe-tools.test.ts)与[操作测试](swe-subtypes.test.ts)。
- LangSmith 实验沿用评测面板和同源接口。前端核对场景唯一性、状态白名单和得分一致性，复用 `comparableRuns` 和 `passed` 筛选可比实验、计算改善和退步。浏览不调用 LangSmith 评测接口。旧接口缺失 `langsmith_runs` 时单独提示版本，其他评测仍可读。
- [QuestionBank.tsx](QuestionBank.tsx)、[BankEditor.tsx](BankEditor.tsx) 和 [question-bank.css](question-bank.css) 在 `#questions` 按需加载。[question-bank.ts](question-bank.ts) 按编号搜索和切题，使用浏览器文件接口和 Blob 导入导出，确认后按版本整批保存。React 按纯文本展示原文。[数据测试](question-bank.test.ts)和[页面测试](question-page.test.ts)覆盖过滤、编辑、预检和保存。
- [quiz-api.ts](quiz-api.ts) 复用 [request](json-request.ts)、`validText` 和 `isObject` 校验[同源题库及评测接口](../../backend/README.md#中文开发评测)，只在标签页保存选中的题库编号。[QuizResults.tsx](QuizResults.tsx) 与 [quiz-results.css](quiz-results.css) 在 `#quiz` 复用 `useTaskRead`、`duration` 和 `ratio` 显示进度及统计。[quiz-results.ts](quiz-results.ts) 核对同轮三模型的题目、标准和版本，24 组齐全后显示对比。未完成时组间最多延续轮询两分钟。
- [Codex 评审](../README.md#codex-评审)经用户确认后向同源 `/api/quiz-judge` 提交记录编号和确认标志。仅接受匹配记录的 202 回执，复用 `/api/quiz-runs` 轮询。按题号核对开放题全覆盖和证据原文，按记录独立显示规则分、语义分和分歧，统一评审模型及版本后才汇总。React 按纯文本渲染。[结果测试](quiz-results.test.ts)覆盖历史、分类、同轮对比、评审确认、轮询、重复提交、分歧筛选和异常回执。
- 行末删除复用同源 `request` 和 `useTaskRead`。确认后向 `/api/quiz-comparisons/delete` 提交轮次、目标模型、该行记录及已评审记录的编号和确认标志。核对回执的轮次、模型及数量，随后刷新历史，不自动重发。仅服务端返回的 `comparison_size` 可将已完成轮次的预期数量调整为 16 或 8 组。删除只涉及本机 SQLite 事务，不调用 LangChain 模型或 LangSmith 评测。
- 浏览器只汇总服务端已判定的成绩及耗时。核对过 LangChain 的 `ChatPromptTemplate`、`BaseLoader`、`BaseDocumentTransformer`、`HTMLHeaderTextSplitter`、`RecursiveCharacterTextSplitter`、`BaseRetriever`、`BaseChatModel`、`ChatOllama`、`Runnable.with_listeners` 及 LangSmith `Run.latency`。它们用于 Python 端的提示词、文档处理、检索、模型调用及计时，不提供浏览器确认或评审结果展示。当前环境未安装 `langchain-community`，前端没有新增依赖。
- [AssistPanel.tsx](AssistPanel.tsx) 和 [assist.css](assist.css) 提供[辅助任务](../README.md#辅助任务)。`useTaskRead` 只在进入页面或主动刷新时读取六项模型配置。[assist-api.ts](assist-api.ts) 校验同源 `/api/assist` 的任务、模型、耗时及字段。提交前后复用 [json-request.ts](json-request.ts) 中题库共用的原生 fetch 请求、`isObject` 和错误处理。模型调用与结构化输出由 Python 服务通过 LangChain 完成。前端只显示纯文本，复用 `duration` 并通过剪贴板 API 复制结果。页面无需文档加载、切分、检索、模型或链回调。[辅助任务测试](assist.test.ts)覆盖任务切换、配置异常、输入边界、重复点击、失败与离开页面时在途响应的处理。
- `request-link.ts` 解析 `#request=<完整请求编号>`，按精确编号定位。`mergeHistory` 合并日志和任务库，窗口外的任务只保留后端编号及索引顺序，不构造虚拟日志。未命中或链接无效时提示用户，点击历史项可切换请求，点击天线图标可清除定位。
- `use-events.ts` 订阅快照和增量，暂停时关闭连接。重连后整体替换窗口，避免重复计入。
- `History.tsx` 在侧栏标记实时窗口范围。`Monitor.tsx` 只在当前请求缺少开始事件且窗口截断时提示早期记录可能缺失。沿用 [LangChain 监听器](../../../logger/langchain_events.py) 生成的活动事件和[任务状态](../../backend/README.md#原任务人工决策)，不额外调用模型或重放工具。
- `trace.ts` 排除静默告警后计算最后活动时间，同一角色再次启动即等待新回执。`development-progress.ts` 的 `visibleResult` 统一阶段与子任务的静默展示，不修改快照或导出内容。`TaskPanel.tsx` 区分已知停止原因、近期活动和结果待核实，`unknown_result` 本身不能确认进程已停止。
- `trace.ts` 按请求编号汇总，从 `request.started` 读取日志摘要和来源。`request-link.ts` 按完整编号关联同源摘要，历史搜索和展示优先使用原文，保留原事件用于导出。`chat` 表示 Codex 对话，`manual` 表示直接调用，缺失时显示未标注。`candidateRoles` 和 `calledRoles` 按首次出现的顺序去重。所有出现过的角色用于搜索。
- `labels.ts` 复用[监测 API](../../backend/README.md)校验过的字段和固定文案。页面优先展示 `tool_action`，其次为 `tool_name` 和工具类型。用 `trace.ts` 的配对结果在同请求、角色、轮次和编号内补全名称和操作。名称、操作或类型冲突时分开显示。没有编号时仅按类型配对，同类并发可能不准确。失败原因 `failure_reason` 仅展示在失败结果上。展示和搜索不会改写接口事件或导出内容，也不从文案推断需求和命令。
- `tool-groups.ts` 在 `trace.ts` 配对后按所属阶段分组，截断窗口中缺少上级阶段的工具按调用方分开。历史执行图使用 React Flow 展示这些分组及预览。
- `trace.test.ts`、`labels.test.ts` 和 `tool-groups.test.ts` 用虚构事件覆盖多角色中断、工具配对、窗口滚动、中文文案、搜索、分组展开、日志定位与旧数据。
- [FlowPanel.tsx](FlowPanel.tsx) 提供「流程图」和「整体流程」。[PilotRequestFlow.tsx](PilotRequestFlow.tsx) 依同请求的有效阶段事件绘制角色和连线，[WorkflowOverview.tsx](WorkflowOverview.tsx) 用相同卡片样式展示四角色示例。两种图的连线详情统一由右栏的 [WorkflowEdgeDetails.tsx](WorkflowEdgeDetails.tsx) 展示，真实连线只显示对应事件的角色、时间和状态，示例详情单独标明来源。React Flow 继续用于历史执行图，LangChain 不参与界面绘制及交互。切换和数据隔离见 [流程回归](pilot-flow.test.ts)。[Details.tsx](Details.tsx) 展示指标、选中节点和阶段依据。`LogPanel.tsx` 支持日志筛选和展开。

整体流程在角色卡片上方用两条虚线示意开发 Agent 三次向总控上报中断、总控两次下发恢复指令，第三次中断后暂停等待核查。每条示例连线可点击查看交接内容。

两张流程图共用 [WorkflowViewport.tsx](WorkflowViewport.tsx)。浏览器指针捕获区分整图拖动和点击，滚轮以指针位置为中心缩放，按钮可缩放或适应画布。卡片、连线及其事件保留在原来的 HTML 和 SVG 中，详情留在视口外，切换请求或视图重建视口。历史执行图复用的 React Flow 12.12.1 以节点数据计算视图边界，这两张图直接使用已有 HTML 和 SVG 布局以保留标签、点击区域与键盘操作。LangChain 接口不参与浏览器缩放或布局。见[视口回归](workflow-viewport.test.ts)和[桌面操作](../README.md#查看执行流程)。

[MonitorDock.tsx](MonitorDock.tsx) 用 CSS Grid 保存四个停靠区的位置和尺寸，浏览器指针事件负责分隔线、停靠预览和换位。布局宿主高于以请求编号为键的详情组件，切换请求时保留布局与历史筛选。[PilotRoleDetails.tsx](PilotRoleDetails.tsx) 复用已按请求投影的阶段证据。右侧继续复用原节点详情、需求文档和任务回执。

[monitor-storage.ts](monitor-storage.ts) 封装布局和画布偏好的浏览器本机读写。面板布局在同一监测台共享，手动视口按有效请求编号及图类型隔离。组件校验保存值，缺失或无效时使用原有默认尺寸及适应逻辑。两类复位分别清除面板布局和当前画布的手动视口。沿用浏览器 Web Storage 和 React Flow 的视口接口，无新增任务同步接口。
- [quality.ts](quality.ts) 复用配对后的工具节点和脱敏事件，按角色、工具统计已确认结果，并计算首次退回后的模型用量及可见请求的首轮通过率。不会重复累计链耗时或缓存子项。[测试](quality.test.ts)覆盖未确认结果、旧记录、复测和不完整窗口。

## 问题清单

[TodoList.tsx](TodoList.tsx) 和 [TodoEditor.tsx](TodoEditor.tsx) 在 `#todos` 页面管理分类、子任务、筛选和编辑。[todo-list.css](todo-list.css) 复用监测台主题变量。切换页签不改固定请求编号，隐藏监测面板时暂停任务轮询，保留同一条事件订阅和已有表单。

[项目清单](todo-catalog.ts) 只记录人工核对的项目问题，维护时保留唯一、稳定的英文编号。[todos.ts](todos.ts) 复用开发计划的优先级类型，将本地新增项和对项目条目的字段修改保存在 `jobpilot-todos-v1`。未编辑的字段跟随项目清单更新。同源窗口监听浏览器存储事件，保存前再核对该项，避免覆盖已变化的记录。读取异常时只读显示初始清单，写入失败时显示错误并保留原值。

分类按功能组织，每项另有独立的[开发阶段](../README.md#开发顺序)。项目任务继承分类的默认阶段或逐项指定阶段。旧版手动新增项缺少 `stage` 时归入「未分阶段」，仍可编辑和保存。筛选值 `urgent` 仅匹配尚未完成的 P0，不作为任务优先级写入。阶段和优先级均不影响运行时分派或原任务权限。

已核对 LangChain 1.7.0 的 `TodoListMiddleware`。其 `write_todos` 工具用模型生成的计划替换当前列表，只含内容和状态。跨请求的人工问题清单需要分类、优先级及独立持久化，在前端复用 React、原生 dialog、Web Storage 和现有图标。无新增依赖、提示词、文档处理、检索、模型调用或计时回调。[测试](todos.test.ts)覆盖排序筛选、无效数据、本地更改合并、写入失败、旧版本编辑和请求切换。

## 原任务历史

[研发状态](pilot-status.ts)校验[生成契约](pilot-contracts.ts)和安全整数。复用同源请求与轮询，后端同号阶段优先。首读或失败时避免将历史结束记录当成当前结果。成功查无同号记录才使用原日志推断。日志仍是工具用量、事件详情和导出的唯一来源。

[任务提示](TaskGuidance.tsx) 只读取同版 [TaskView](task-api.ts)。`defect_batches` 为必填数组，按宿主顺序验证测试来源、开发目标、已完成修复轮数和待修编号。批次下标对应退回回执的 `round`。测试按测试编号匹配，审查按整组目标核对，重复的审查说明只显示一次。缺失或冲突时提示无法核实。原文仅作纯文本，页面不读取内部缺陷对象，也不从日志、工具失败或回执措辞推断退回。复用只读任务快照，不增加请求或模型调用。LangChain 运行回调不提供原任务的修复批次或授权状态。见[接口反例](task-api.test.ts)和[组件回归](task-panel.test.ts)。

- [task-api.ts](task-api.ts) 使用浏览器 `fetch` 同源读取 [任务列表和详情](../../backend/README.md#原任务历史)，禁止缓存和重定向。沿用 [workflow.ts](workflow.ts) 的角色、任务字段和依赖引用校验，额外核对任务库的 32 位十六进制编号、版本、可空字段和时间线。
- [Monitor.tsx](Monitor.tsx) 在执行流程及节点详情之后、事件日志之前挂载 [PlanDetails.tsx](PlanDetails.tsx)。没有流程图的历史任务由 [TaskPanel.tsx](TaskPanel.tsx) 展示同版快照的目标、范围、验收和原编号子任务。按编号关联 `receipts`，分轮次以纯文本呈现角色回执。没有原任务时保留日志摘要。复用 `useTaskRead` 区分加载、失败和空结果。
- [development-progress.ts](development-progress.ts) 的 `planRows` 只用原任务 `completed_ids` 标记已保存的完成回执。实时记录中的请求、当前编号、角色、依赖和优先级一致时才显示运行提示。静默超时、已知停止原因、读取失败和连接中断时不推断运行或完成。
- [use-task-read.ts](use-task-read.ts) 用 `AbortController` 丢弃旧读取。定期刷新编号索引，当前请求流程对象或请求状态变化时立即重读详情，拒绝版本回退。人工时间线来自任务库，事件日志仍由 `exportLog` 仅导出 `trace.events`。

[接口测试](task-api.test.ts)和[历史任务组件测试](task-panel.test.ts)共用[虚构快照](task-fixtures.ts)。在前端目录运行 `npm test`，核对历史任务没有操作控件、等待和就绪状态只提供历史核对提示，以及刷新前后的回执、依赖、修复轮次和人工时间线。

Node 的类型擦除不支持 TSX，也没有浏览器 DOM。[测试页面](monitor-test-page.ts)用已锁定的 TypeScript `transpileModule` 和 Node `registerHooks` 临时加载组件，用 React `act` 和 React DOM `createRoot` 挂载 `Monitor`。测试模拟节点、日志快照、流程增量与 `fetch`，刷新通过卸载后按原链接重新挂载模拟。测试结束恢复全局对象。未连接真实服务，不验证样式、键盘焦点和浏览器刷新行为。桌面操作见[查阅旧任务](../README.md#查阅旧任务)。

## 流程数据契约

[dispatch.ts](dispatch.ts) 复用任务编号、角色表和对象校验，核对调度建议与实际记录。[DispatchDetails.tsx](DispatchDetails.tsx) 在子任务区域展示原任务快照的建议与调用指标，独立于事件日志。未生成计划时调度建议为 `null`，已生成计划须有建议。实际调用列表可为空，两项字段都须提供。页面直接按原文换行显示验收条件。旧操作只作时间线展示，拒绝带可执行权限或令牌的快照，验证见[接口测试](task-api.test.ts)和[组件测试](task-panel.test.ts)。

[execution-flow.ts](execution-flow.ts) 将同一请求的事件、流程和原任务汇总到一组节点。请求视图与任务面板共享 `useTaskSnapshot`，不额外轮询。带编号的调用以保存顺序为准，实时记录以同一编号衔接。修复批次取自对应回执，按原测试项和审查调用分别判断复测与复审。角色报告完成与任务签收分开，单凭回执正文不推断结果。无编号旧记录按角色聚合并保留回向连线。计划项不补造事件、时间或回执。流程图省略意图识别节点，相关原始事件、工具、统计和导出仍可查。见[流程回归](execution-flow.test.ts)和[页面交互回归](task-panel.test.ts)。

[pilot-progress.ts](pilot-progress.ts) 复用 `buildTraces` 的请求归属与事件顺序，为总控视图、详情徽章及历史筛选提供同一个状态。项目经理和规划复核使用固定阶段事件，直连须有同请求的复核通过与接手证据。总控单次调用结束只保留在调用和日志视图。状态投影不需要 LangChain 模型或回调，由 [Pilot 流程回归](pilot-flow.test.ts)检查回执缺失、异号、阶段顺序、错误与中断。

[流程面板](FlowPanel.tsx) 复用原卡片的图标、时间、状态和编号布局。接收与分派横向连接项目经理，有效回执从项目经理向上连接总控横栏。复核状态显示在横栏，有复核事件时可点击查看同一请求的日志。确认接手后，Codex 直连由横栏向下连接。历史执行画布以 React Flow 处理可拖动的调用节点，总控视图通过共享视口统一移动和缩放卡片与连线。卡片显示实际事件时间，点击按阶段筛选原有日志。无阶段证据的卡片保留未确认状态。

纵线靠总控横栏的一端显示已有证据支持的动作。项目经理一侧显示总控复核及实际结果，只收到有效经理回执时标明未见复核记录。Codex 一侧在确认接手后显示桌面宿主完成的交接。点击动作说明可筛选同一请求的对应日志。

画布复用 React Flow 的 `Handle`、`onNodesChange` 和 `fitView`。连线以节点编号和固定端点关联，已知卡片尺寸随受控节点一起传入，避免实时刷新丢失端点。React Flow 不约束业务列顺序，`spaceColumns` 只补充最小列距，拖动位置仅在本次查看期间有效。浏览器布局不涉及 LangChain 模型或回调，直接复用现有日志与回执。

[development-progress.ts](development-progress.ts) 复用 `buildTraces` 的意图、角色节点和结束状态。仅有日志时，开发和测试按执行意图、本次授权、实际调用及各自唯一的执行回执确认「已回执」。只读审查还须见到分派成功才标记「已答复」。不从模型耗时、请求摘要、实例创建或角色顺序生成需求、任务、优先级或交付结论。

[EventBatch](../../backend/monitor_events.py) 沿用 `/api/stream` 的 `snapshot` 与 `append`，在 `events` 同级提供可选的 `workflows` 数组。每项是一个请求的完整展示数据，省略不可用字段。结构见 [workflow.ts](workflow.ts) 和[后端契约](../../backend/README.md#开发流程)。

| 字段 | 内容 |
| --- | --- |
| `request_id` | 复用 `isRequestId`，必须与窗口中的完整编号相同。独立事件不关联 |
| `stages` | 数组。每项含唯一的 `stage`、`status` 和可选脱敏文本 `summary`，可说明进展或受阻原因 |
| `document` | 可选对象。按需提供字符串 `goal`、`scope`、`acceptance`、`questions`、`reverse`、`counterexample`、`conflict`、`feasibility` |
| `tasks` | 可选数组，后端按调度顺序返回。每项含唯一正整数 `id`、`title`、`role`、`priority`（P0、P1、P2）、前置编号数组 `dependsOn`、`acceptance`、`status` 和可选 `summary`。空数组代表没有子任务 |

阶段按 `intent`、`enhancement`、`validation`、`document`、`breakdown`、`prioritization`、`development`、`testing`、`review`、`delivery` 展示。阶段和任务接受 `pending`、`running`、`completed`、`blocked`、`failed`、`skipped`、`unknown`。后端负责验证依赖、执行权限和实际结果。

`readWorkflows` 使用请求编号精确匹配。快照替换全量，增量按请求覆盖，不沿用被替换的文档或任务。编号重复或结构错误的请求提示数据无效，保留可用日志。离开事件窗口的资料不再保留。前端不将流程资料写入日志、导出或本地存储。后端仅提供固定词表摘要和已校验的统计，不传原始输入、模型原文、命令或凭据。

继续消费 [LangChain 监听器](../../../logger/langchain_events.py) 通过 `Runnable.with_listeners` 和 `Run.latency` 产生的事件和耗时。`langchain-core` 1.9.5 的 `Runnable.astream_events` 会执行链，流中可含输入和输出，无法用于浏览器只读观察。这里不涉及提示词、文档加载、HTML 解析、转换、切分、检索或模型调用。

[阶段测试](development-progress.test.ts)和[执行图测试](execution-flow.test.ts)使用虚构日志和可选流程数据检查跨请求隔离、回执、只读角色、错误、快照替换、增量更新、返工顺序、当前步骤和拖动间距。桌面操作见[查看执行流程](../README.md#查看执行流程)。

## Pilot 送验

[阶段](pilot-progress.ts)按[固定事件](../../../logger/llm_log.py)展示预检原因和恢复条件。阻塞保留回执和轮次，推进后清除。正式独测缺证或混含失败不可续测。直连只验收，失败回 Codex，不计原生开发。[人工释放](../../../workflow/workspace_write.py)结束送验或返修，不再显示审查运行。见[回归](pilot-repair-progress.test.ts)。

工作台关闭时，只有独测已通过且待审或原审查受阻时才显示审查未认领。启用后实际认领清除提示，已签收证据沿用原记录。

独测接手后，[总控栏](PilotRequestFlow.tsx)和[测试详情](PilotRoleDetails.tsx)按本次调用已记录的逐项事件统计通过、失败和未核实数量。没有清单总数时不推断完成比例。逐项记录只表示进度，整轮结果以正式回执为准。证据读写、检查、通信、回执解析、签收或执行异常只展示固定原因和恢复条件，保留原认领或接手记录，不展示工具输出或异常正文。

未签收的认领或接手可在[原宿主核实](../../../workflow/pilot_tester.py)后收到 `pilot.tester.recovery_claimed`，即使原进程退出前没有写出异常事件。须确认原进程及子进程已退出、故障已排除，核对原编号、同一候选树、原检查清单、预算和授权，由原宿主明确决定。监测台不派发续测。恢复和受阻后的 `pilot.tester.retry_claimed` 共用同一候选的一次机会。新认领清空本次计数和提示，等待接手，旧事件保留在同号日志。调用归属和迟到回执由宿主按调用编号核实。
