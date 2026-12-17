# 测试与验收

本目录存放自动化测试和业务验收场景。[数据库测试](test_qdrant_store.py)使用 Qdrant 内存集合和临时磁盘目录，LangChain 测试使用确定性的模拟嵌入。无需启动服务或配置模型密钥。

## 测试临时目录

Windows 工作台子角色带有 `JOBPILOT_CODEX_CHILD=1`。该进程只使用项目内测试目录，优先 `output/temp/`，已有目录拒绝写入时改用 `output/tests/`。使用随机名称实际创建并移除空目录，避免 Windows 把权限错误当成重名反复尝试。仅在这次 pytest 随机临时目录内，通过 `pytest.MonkeyPatch` 让 Windows 的新建目录继承父目录权限，避免 Python 的仅属主权限阻止受限进程读写自建的虚构数据。退出时还原。不会修改现有文件权限、角色权限或用户配置。使用 `-p no:cacheprovider` 避免项目缓存目录的额外写入。

[conftest.py](conftest.py) 复用 pytest 的临时路径工厂和退出清理钩子，配合标准库 `TemporaryDirectory`。LangChain 回调仅覆盖模型链，不能管理整个测试进程。普通测试默认在系统临时目录的 `JobPilot/` 下独立运行，受限时改用 `output/temp/`，两处都不可写就停止。通过和失败退出均清理本次目录，清理失败报告路径。强制终止可能留下文件，禁止按名称批量删除历史目录。

禁止在项目根目录创建随机测试目录。请省略 `--basetemp`。旧命令指定根目录下的 `jobpilot-tests-*`、`jobpilot-pytest-*`、`pytest-of-*` 或其子目录时，未创建的目标自动改用本次隔离目录，已存在的目标会中止测试，防止 pytest 清空原文件。其他显式临时路径仍由 pytest 管理。需要保留报告时使用 `uv run --locked pytest --junitxml=output/tests/result.xml`，并发运行使用不同文件名。

## 岗位收集、HTML 解析与向量检索

[HTML 解析测试](test_html_parser.py)使用虚构页面验证正文清洗、章节和列表、Markdown、JSON-LD 优先级、损坏数据、空正文、来源校验、并发隔离及日志脱敏。运行 `uv run --locked pytest tests/test_html_parser.py tests/test_job_retrieval.py tests/test_settings.py tests/test_logger.py`。解析器通过不代表已完成真实网站采集或向量入库。

[岗位解析测试](test_job_parser.py)验证[招聘岗位解析](../backend/job_parser/README.md)的字段证据、缺失与冲突、薪资范围、经验标签和专项要求分离、多岗位隔离、损坏数据、并发和日志脱敏。运行 `uv run --locked pytest tests/test_job_parser.py tests/test_html_parser.py tests/test_logger.py tests/test_settings.py tests/test_job_retrieval.py`。虚构页面仅验证解析阶段，J01–J05 的完整收集流程仍待验收。

[岗位管理存储测试](test_job_store.py)使用虚构岗位和临时 SQLite 文件验证独立进程读取、证据保留、入口归属变更、并发冲突、整批回滚、提交中断和日志脱敏。运行 `uv run --locked pytest tests/test_job_store.py tests/test_settings.py tests/test_job_parser.py tests/test_logger.py tests/test_job_retrieval.py`。独立进程还核对登录过期后仍生效的关闭证据及其快照编号。

[岗位导入测试](test_job_import.py)用虚构 HTML 和本地 SQLite 验证 J02、J03 的后端行为，包括四来源三岗位、编号隔离、官方详情关联、疑似重复、重新发布、迟到快照、字段证据、身份冲突、并发和日志脱敏。另核对重新发布后的关闭依据，在临时库用 SQLite 触发器模拟疑似关系写入失败，重开检查回滚范围与历史保护。

[来源核验测试](test_job_availability.py)使用虚构岗位和临时 SQLite 文件验证 J04 后端判断、核验顺序、明确重新开放、失败与未找到的区别、冲突回滚及日志脱敏。运行 `uv run --locked pytest tests/test_job_availability.py tests/test_job_import.py tests/test_job_store.py`。未覆盖网页展示、渠道批次统计或真实平台。

[岗位拆分测试](test_job_split.py)使用虚构岗位和临时 SQLite 文件，验证多入口拆分、重开后追溯、核验隔离、身份歧义、并发冲突、失败回滚、提交结果待核实、日志脱敏和版本升级。运行 `uv run --locked pytest tests/test_job_split.py tests/test_job_availability.py tests/test_job_import.py tests/test_job_store.py`。未覆盖网页或投递防重。

[岗位管理后端离线验收](acceptance.md#岗位管理后端离线验收)运行 `uv run --locked pytest tests/test_job_store.py tests/test_job_import.py tests/test_job_availability.py tests/test_job_split.py tests/test_job_retrieval.py tests/test_embedding.py tests/test_qdrant_store.py tests/test_qdrant_connection.py tests/test_settings.py tests/test_job_parser.py tests/test_html_parser.py tests/test_logger.py`。为补充同一标准岗位关联多个快照的场景，导入测试复用 [JobRetriever](../backend/retrieval/README.md) 和 LangChain 的 `DeterministicFakeEmbedding`，用 [open_store](../backend/database/README.md) 打开临时本地 Qdrant 集合。检查导入后集合仍为空，再按快照 UUID 显式新增两份文档，验证重复写入保护，重开后核对独立召回和城市过滤。模拟向量仅验证检索契约，未评估真实模型效果。

[嵌入测试](test_embedding.py)用模拟模型与本机构造的分词器验证查询前缀、截断边界、输出校验、并发复用、释放、异常恢复和脱敏。[岗位检索测试](test_job_retrieval.py)用模拟向量及真实本地 Qdrant 验证条件新增、复合过滤、排序、阈值、召回数量、异常与损坏快照。

[解析岗位分段入库](../backend/retrieval/README.md#解析岗位分段入库)运行 `uv run --locked pytest tests/test_embedding.py tests/test_job_retrieval.py tests/test_qdrant_store.py tests/test_qdrant_connection.py tests/test_settings.py tests/test_job_parser.py tests/test_html_parser.py tests/test_logger.py`。虚构 HTML 配合模拟嵌入验证旧配置默认值、切分参数校验、无重叠拼接、重叠区间回查、快照原文无重复、WordPiece 词边界、512 token 预算、尾段检索、列表隔离、冲突和异常脱敏。Qdrant 内存与临时磁盘测试验证每个快照只占一个名额、并发条件新增、逐行回读、模式冲突与重开。该组测试不加载真实模型，真实 GPU 需另用模块示例验证。

[本机大模型测试](test_local_llm.py)使用虚构输入与模拟响应。运行 `uv run --locked pytest tests/test_local_llm.py tests/test_settings.py tests/test_logger.py -rs`，核对普通、流式与结构化输出、取消与中断、配置限制、并发释放和日志隔离。官方集成的 HTTP 契约用例必须在装有 `langchain-ollama` 的环境中通过，跳过时该项未验证。真实模型、GPU 和 BGE 共存的检查步骤见[本机大语言模型](../backend/llm/README.md#验证)。

在仓库根目录运行 `uv run --locked pytest tests/test_embedding.py tests/test_job_retrieval.py tests/test_settings.py`。以下用例无需模型缓存或实际 GPU。

| 验证范围 | 前置条件与操作 | 通过标准 |
| --- | --- | --- |
| 推理设备 | 模拟 CUDA 可用、不可用、检测异常和模型实际落在 CPU 上，另显式选择 CPU | 默认使用 CUDA，不可用或设备不匹配时明确失败。CPU 配置可单独加载，不复用活动的 CUDA 模型 |
| 嵌入长度 | 模拟分词器每字一个 token，分别将岗位标题、换行、描述或查询指令、查询连同首尾标记凑到 512，再多加一字 | 512 可入库或检索。513 在推理前拒绝，不写入、不查询数据库 |
| 模型释放 | 阻塞一次推理，同时退出最后一个模型上下文 | 退出等待该次推理返回，旧句柄随即失效，模拟模型只推理一次 |
| J01 的城市过滤 | 本地集合混入异地岗位、其他模型及非岗位记录，按深圳检索，默认取一条后再扩大数量 | 先过滤再按相似度取结果，未配置默认数量时要求显式传入正整数 |
| 并发与超时 | 四个线程新增同一岗位。另分别模拟未确认写入、写入后回读超时和查询超时 | 并发仅一次写入成功。超时均抛错且不重试，回读超时后仍能按 ID 查到已写入岗位 |

准备[本机缓存](../backend/embedding/README.md)后，可在项目根目录运行 `uv run --locked python -m tests.check_job_retrieval`。验收 GPU 时须确认脚本报告已核对设备类型 `cuda`，并完成实际入库和检索。该[独立脚本](check_job_retrieval.py)使用本机实际模型、内存集合和 12 个虚构岗位，检查空集合与三座城市过滤，并对 8 个预设查询分别报告首位和前三命中数。排序未命中会逐条列出，退出码不代表全部首位命中。样本不代表真实招聘数据的效果，也未覆盖完整的 J01 岗位收集流程。

## 后端配置、连接和日志

[配置读取测试](test_settings.py)验证空值、带 BOM 的 UTF-8 配置、相对路径、网址和数值约束。[连接测试](test_qdrant_connection.py)验证本地持久化、召回数量、单例复用、冲突隔离和异常恢复。服务端连接和版本信息使用模拟数据，数据库测试覆盖条件写入的最低版本及写入、删除未获确认的情况。

[日志测试](test_logger.py)验证五种等级、请求隔离、配置单例、跨天轮转、过期清理和故障降级。用仅提供 `latency` 作为耗时来源的运行记录检查毫秒换算，并验证控制台和文件均不会输出测试中的独立令牌、联系方式、验证码或检索正文。

## 开发角色、路由与上下文预算

[项目资料检索](../core/roles/README.md#按章节检索)运行 `uv run --locked pytest tests/test_project_context.py tests/test_role_agents.py tests/test_development.py::test_independent_context_test_fits_original_budget_with_complete_contract -s`。用同一份模拟独立测试输入比较整份资料与章节原文，核对来源、跨章引用、文件限制、并发隔离和更新。输出为包含 XML 转义与回执契约的估算值。历史压缩和摘要追溯另见下方专项测试。

[角色测试](test_role_agents.py)用 LangChain 模拟聊天模型检查五个 Agent 的系统消息、规则即时更新、并发项目隔离、单例复用和日志脱敏。另用只提供项目名称的临时仓库验证[共享规则](../core/roles/prompts/README.md)可以跨项目复用，且每个角色只收到对应的指令。[项目资料测试](test_project_context.py)覆盖默认文档选择、路径校验、缺失文件和大小限制。实际模型的回答质量需要单独评估。

[角色上下文与授权](../core/roles/README.md#开发角色的上下文与授权)和[分类预算](../core/intent/README.md#分类上下文与预算)运行 `uv run --locked pytest tests/test_development.py tests/test_role_agents.py tests/test_intent_router.py tests/test_context_compression.py tests/test_codex_timeout.py`。覆盖输入预算边界、开关、缺少会话、嵌套授权隔离、摘要复用、来源回滚和调用追溯。恢复时保留澄清和验收原文，超限后保留回执并停止。

[意图路由测试](test_intent_router.py)使用模拟的结构化输出和 JSON 文本，验证五个角色的实际调用、历史消息和项目资料隔离、多角色去重、未知角色及错误能力拦截、澄清、执行限制、模型异常与日志脱敏。模拟结果不能衡量真实模型的意图识别准确率。

[开发入口测试](test_development.py)通过实际 LangChain 路由和 Agent，模拟 Codex CLI 子进程，验证 UTF-8 输入、模型选择、角色授权、沙箱参数、回执校验、缓存隔离、递归保护、超时和日志脱敏。单元测试不使用真实登录，也不证明当前机器允许写入工作区。

交接和返工场景覆盖新开发自检、旧快照兼容、修复根因、直接依赖、历史长度上限、重复问题与本轮证据完整性。用[事件测试](test_codex_events.py)和[监测接口测试](test_monitor_api.py)核对无匹配、命令组合、权限错误和标签归属。在 [监测前端](../core/monitor/frontend/README.md) 执行 `npm test` 验证分类及首轮通过率。

[需求和任务测试](test_work_plan.py)覆盖[验收案例](../core/intent/README.md#需求验收案例)的正常、边界、失败、等价表述和相反意图，检查缺项、重复条件、占位符、越权字段、编号后长度和旧文档兼容性。[开发入口测试](test_development.py)核对新契约只在分析时启用，案例随文档传至拆分、开发、测试和审查，文档无效时不启动开发。

以上测试及[监测接口测试](test_monitor_api.py)还覆盖待澄清与冲突、优先级与循环依赖、角色范围、同角色多任务、回执核对、只读审查、失败停机、流程摘要隔离及 SSE 增量与重连。运行 `uv run --locked pytest tests/test_work_plan.py tests/test_development.py tests/test_intent_router.py tests/test_role_agents.py tests/test_monitor_api.py`。模拟 CLI 与进程内接口测试无法验证真实模型质量、沙箱权限或浏览器呈现。

[开发项合并对照](test_development.py)固定原话、需求文档和角色，分别预设拆成三项和合为一项的规划答复。按请求统计首次开发启动事件，逐项核对下发的接口、校验和说明验收条件，回读两份计划。另检查[拆分规则](../core/roles/prompts/README.md#新计划的开发项划分)保留跨角色、分阶段、独立交付及授权范围不同的任务，拒绝无效依赖。该对照只衡量给定计划的模拟调用次数，未测真实模型的拆分选择或耗时。

运行 `uv run --locked pytest tests/test_development.py tests/test_role_agents.py tests/test_intent_router.py tests/test_project_context.py` 验证[复用要求](../core/intent/README.md#执行回执)。检查完成回执缺项、空白、占位、矛盾说明或截断时停止后续角色，受阻和失败可如实上报。有效记录按角色返回，不写入日志、不传给后续角色。角色测试另核对无模型调用的文档处理也必须检查 LangChain。模拟回执不能证明模型实际核对了候选接口。

请求追踪回归测试核对本轮编号和监测链接，覆盖编号缺失、跨请求错配、分类失败但有回复、开始记录写入失败、执行中途更换日志目录及分派异常。未获监测确认时检查后续执行次数为零，已返回的角色回执保留供核查。只读请求另外验证监测缺口提示。

[超时测试](test_codex_timeout.py)核对分类和只读角色保留总时限，仅本次获授权执行的角色改用活动监测。[执行监测测试](test_execution_monitor.py)用模拟时钟验证长时间活动、连续静默只告警一次和恢复后再次告警。用本地 Python 子进程验证输入阻塞时的失败处理、正常收尾、提前断流、非零退出和进程回收。开发入口另核对失败事件优先于成功回执并阻止后续角色。

对话入口测试另覆盖无前缀需求、指代上文、请求编号关联、来源白名单、独立关闭自动分派、禁止历史授权和跨请求隔离。脱敏摘要测试核对固定动作、主题、否定条件、上文引用和分类失败。多角色中断测试区分已匹配、已创建和实际开始处理的角色。工作台建设期间确认仓库配置关闭自动分派，日常 Codex 请求不进入工作台。入口分派测试使用显式开启的隔离配置和模拟角色。

## 开发日志与工具监测

[开发日志测试](test_llm_logger.py)检查业务日志隔离、并发、等级、降级和轮转。[事件流测试](test_event_stream.py)以本地 Python 子进程验证实时读取和超时。[Codex 事件测试](test_codex_events.py)覆盖命令包装、显式工具名、未知名称降级、工具结果、用量统计、错误行与敏感内容过滤。开发日志和监测接口分别检查摘要与工具名的白名单及事件归属，接口还覆盖过渡版主题、静默告警、通道故障、快照和增量。

工具诊断测试以虚构 CLI 事件验证 PowerShell 包装、组合操作、失败分类、旧记录和敏感字段隔离，检查终端、日志、快照和增量。前端[分组测试](../core/monitor/frontend/src/tool-groups.test.ts)覆盖多阶段、部分展开、全部展开和日志重新定位。浏览器验收时，用临时日志分别检查 41 次和 95 次调用，核对收起后计数不变、预览最多 5 条、各组独立展开、末项可选，按失败原因筛选后能查看对应调用。

## 通用检查命令

在项目根目录运行 `uv sync --locked` 和 `uv run pytest`。代码检查使用 `uv run ruff format --check backend core tests`、`uv run ruff check backend core tests` 和 `uv run mypy`。

## 监测接口与前端

[本地评测测试](test_evaluation.py)用虚构事件和独立临时目录核对按请求去重、轮转留存、用量、回执顺序、缺失证据、参数化基准分支、同源访问和失败提示。前端执行 [evaluation.test.ts](../core/monitor/frontend/src/evaluation.test.ts) 和 [quality.test.ts](../core/monitor/frontend/src/quality.test.ts) 核对分类、分组与口径。

如需单独记录工作流基线，在根目录运行 `uv run --locked --no-cache python -m core.monitor.benchmark`。命令复用 [test_development.py](test_development.py) 的模拟场景，按组统计并写入本机评测库。每个场景只计一次，所有参数分支都通过才算通过。失败、跳过或预期失败均不能计入通过数。收集错误或中断时不写成功记录。改变样本或验收标准时同步升级 [benchmark.py](../core/monitor/benchmark.py) 中的套件版本。普通全量测试不写本机评测库。

增加 `--langsmith` 后单独记录[本地实验](../core/monitor/README.md#langsmith-本地评测)。[隔离测试](test_langsmith_eval.py)使用虚构样本和真实 SDK，在追踪环境变量开启时拦截 DNS、TCP 和 HTTP，验证不联网、分支缺失、状态偏差、断言失败、SDK 异常回执、只读接口和历史留存。运行 `uv run --locked --no-cache python -m pytest tests/test_langsmith_eval.py tests/test_evaluation.py` 即可，不需要真实模型、密钥或上传权限。

[开发题库测试](test_quiz_api.py)使用虚构题目与临时 SQLite，核对批量导入、补齐内置题库、写入冲突、任务互斥、中断恢复及按库保留最近结果。[答题评测测试](test_quiz_eval.py)检查八套任务集的场景分布、标准答案和开放题交叉误判，模拟模型回答以验证评分、输入隔离和离线 SDK。[旧公开题库测试](test_question_bank.py)保留历史接口覆盖。运行 `uv run --locked python -m pytest tests/test_quiz_api.py tests/test_quiz_eval.py tests/test_question_bank.py` 和 `npm --prefix core/monitor/frontend test`。无需下载模型或公开题库。桌面验收见 [Q10–Q17](acceptance.md#工作台质量评测)。

[监测接口测试](test_monitor_api.py)验证开发日志读取、字段过滤、本机同源约束、归档轮转、增量推送、重连、断开及服务退出。[监测前端](../core/monitor/frontend/README.md)使用 Node.js 24。在根目录运行 `npm --prefix core/monitor/frontend ci`、`npm --prefix core/monitor/frontend test` 和 `npm --prefix core/monitor/frontend run build`，验证事件归组、跨角色工具配对、结果状态、用量和严格类型。浏览器检查可使用临时日志目录模拟追加，在暂停接收期间写入结束记录，恢复时应补齐事件且无重复。

## 开发上下文压缩、追溯与原任务人工决策

[原任务人工决策](acceptance.md#原任务人工决策)运行 `uv run --locked pytest tests/test_task_store.py tests/test_task_decisions.py tests/test_development.py tests/test_monitor_api.py tests/test_intent_router.py tests/test_work_plan.py tests/test_llm_logger.py`。[任务库测试](test_task_store.py)另起 Python 进程读取临时 SQLite 快照。[决策测试](test_task_decisions.py)用 FastAPI `TestClient` 检查同源、版本、角色和需求范围变更后的令牌失效。

[上下文存储测试](test_context_store.py)运行 `uv run --locked pytest tests/test_context_store.py tests/test_task_store.py tests/test_task_decisions.py tests/test_monitor_api.py tests/test_llm_logger.py`。使用临时任务库验证[原文、摘要和调用双向查询](../core/development/README.md#上下文存储与追溯)、多次压缩、会话和工作区隔离、版本竞争、进程中断回滚、任务兼容及脱敏。调用证据由测试提供，未调用实际模型或验证摘要质量。

[压缩测试](test_context_compression.py)运行 `uv run --locked pytest tests/test_context_compression.py tests/test_context_store.py tests/test_settings.py`。用 LangChain 模拟模型和临时 SQLite 库验证[完整输入预算与自动摘要](../core/development/README.md#调用前上下文压缩)、原文保护、分批和分段、父级与使用记录、并发隔离、授权清除、日志脱敏和失败停机。验证范围限于开发上下文模块，真实模型的摘要质量、实际 Token 消耗及下游调用记录须分别核对。

[最终输入及使用记录](../core/development/README.md#最终输入与摘要使用记录)运行 `uv run --locked pytest tests/test_development.py tests/test_codex_timeout.py tests/test_context_compression.py tests/test_context_store.py tests/test_monitor_api.py`。模拟 CLI 核对动态项目资料、XML、输出契约、严格预算边界、摘要调用的只读限制、跨请求复用、多阶段调用编号及反向查询。另覆盖取消、超时、失败事件、无答复、写入回滚和日志脱敏。未验证实际 CLI 的工具限制、模型版本或供应商计费。

[可信会话与续接](../core/development/README.md#可信会话与续接)运行 `uv run --locked pytest tests/test_development.py tests/test_context_store.py tests/test_task_store.py tests/test_task_decisions.py tests/test_monitor_api.py tests/test_llm_logger.py`。用模拟 CLI 和临时 SQLite 库核对宿主标识、禁用与缺失标识、分类及角色输入、并发隔离、原任务恢复、写入失败和日志脱敏。另起本地 Python 进程回读长答复与消息编号。未验证真实宿主是否提供稳定的线程编号或模型的摘要质量。

[C08](acceptance.md#开发上下文离线验收) 对应 `test_chat_history_requires_confirmed_execution`。两组各使用独立临时库，核对结束事件写入正常或中断后的任务状态、已存回执、调用次数，以及下一轮分类和角色输入中上轮问答的出现次数。

[C09](acceptance.md#开发上下文离线验收) 运行 `uv run --locked pytest tests/test_development.py::test_classifier_usage_keeps_version_sent_before_concurrent_compression`。用线程事件控制同一会话的两个模拟分类逆序返回，核对实际发送的版本、未完成问答隔离及超时后的调用总数。首版保留的近期答复和第二个请求附带的材料都是子版的直接来源，首版原文可沿父级找回。

[开发入口测试](test_development.py)用临时配置核对摘要模型、取消和超时差异。SQLite 触发器模拟执行、独立测试、修复及只读审查答复后的追溯写入失败。使用 `-s -k independent_context_test` 可对照 32000 兼容预算下的排除表达和链接选择。仓库配置另按 100000 测试阈值。

[开发入口测试](test_development.py)复用 LangChain 的 `create_agent`、`with_listeners` 和现有模拟 CLI，核对澄清、只读规划、并发确认、取消与原编号恢复。`FakeListChatModel` 只能提供预设回复，无法核对 CLI 的沙箱参数和写入后中断的结果。测试让模拟角色在临时文件追加标记后中断，按文件内容和调用次数检查有无重跑。另用开发日志处理器的 `doRollover()` 轮转并移除临时归档，核对无事件时的断点恢复与日志脱敏。修复次数由测试预设，仅验证保留。未覆盖真实模型、实际沙箱授权或桌面浏览器。

[开发入口测试](test_development.py)使用模拟角色验证 [D07–D10](acceptance.md#原任务人工决策)，覆盖对话和显式纯文本请求、依赖排序、独立测试、只读沙箱、跨角色分批修复、三轮上限、原编号恢复、异常停机及脱敏。与 [意图路由](test_intent_router.py)、[人工决策](test_task_decisions.py) 和 [执行监测](test_execution_monitor.py) 一起运行。另有预设计数用例验证旧快照兼容性。通过这些测试不能证明真实模型判断正确或具备实际写权限。

## 业务验收清单

[业务验收清单](acceptance.md)记录产品行为和岗位管理后端的离线验收范围。完整业务场景仍需单独验证。

| 场景 | 验证重点 |
| --- | --- |
| J01–J05 岗位收集 | 检索、去重、冲突与来源异常 |
| G01–G04 问候词生成 | 事实依据、草稿隔离、版本变化与模型故障 |
| A01–A09 一键投递 | 清单确认、并发防重、回执核对与中断恢复 |

## 通用测试边界

测试使用虚构岗位、测试简历、可控的模型响应和模拟渠道。验证投递流程时检查模拟渠道实际收到的请求及次数，禁止联系真实招聘方。测试结果须区分已通过、失败与未执行。
