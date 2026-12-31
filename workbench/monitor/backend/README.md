# 本地监控 API

## RAG 效果

### 定位回放对比

仅主工作区同源只读 `GET /api/rag/comparison`，不接收参数。与下方日常接口分开读取。[定位回放](rag_comparison.py)从 `output/tests/gemma-rag-YYYYMMDD-HHMMSS/` 读取 `delivery.json`。每个来源含三次待核验、对应的三次通过和一次撤回，另存一组八张卡片的倒序对照。仅正式文件不存在时接受已提交版本的旧 `observations.json`（两次待核验、两次通过、一次撤回，无倒序）。正式文件损坏不回退。目录日期标识轮次，工作区版本按归档原样标示。没有报告返回空列表，根目录读取异常返回 503，单轮证据不全或不匹配则整轮计入 skipped。与 Gemma 报告共用快照大小、目录扫描和轮数上限，达到限制返回 limited。

- 只纳入桌面 B 主定义定位的模拟审核、本机推理报告。按原始配对、低重合改写和候选倒序分开复算。核对标签、模型、实际请求采集一致性、提示编号、去提示后的请求摘要和撤回，拒绝重复计数。只输出受限轮次信息和汇总。每轮用自己的无纠正提示结果作基线。cohort 绑定模型和摘要前缀、组别、来源版本、规范化请求摘要、应选集合、基线选择及纠正类型。跨轮仅在同组同摘要时比较定位质量。摘要用于本机归组，无法独立证明原始归档真实。
- 目标命中按每次应选与实选集合交集累计，完全正确要求不漏选也不多选。delivered 只表示带纠正提示的成功请求。耗时为决策耗时，按次平均，包含冷启动等波动。Token 缺报单列。开关、模型训练、题库和日常历史均不因读取而改变。
- 复用 [read_snapshot](../../tools/file_snapshot.py)、[JSON 重复键校验](json_body.py)、Pydantic 严格类型与标准库统计。LangChain 的加载器、切分、检索和回调无法验证已落盘的配对及撤回关系，无需发起新推理。见[回归用例](../../../tests/test_rag_comparison.py)。

归档中的来源数按独立案例键计数。source 是来源代码版本，多个任务可以基于同一版本。配对摘要同时绑定案例键和版本。沿用桌面 B 历史协议，每次可从八个编号中选择至多三个。报告校验独立于当前模型提示，不导入推理客户端。

### 日常观察

每个时间窗口在 `gemma` 单列 [Gemma 经验统计](gemma_effects.py)，不混入 Codex 查询统计或回放报告。按保留期内首批开始时间归组，只读取已收尾、可投影且有实际模型输入的日常样本。A–I 分列，联合 D/E 只计一次，桌面 B 另列。样本库不可用时 `unavailable=true`，仍返回其他观察指标。单个请求的快照或回执关联损坏时整请求排除并计入 `invalid`。

- 命中率为匹配到唯一有效提示的次数除以已完成检索次数。历史缺字段、明确跳过与检索异常另列。命中超预算不算带提示。模型调用失败按查询后失败次数计，与命中可能重叠。
- 带提示结果采纳率仅统计成功调用中使用证据明确的部分。C、G 以签收为准，其他环节以实际采用为准。明确放弃或拒绝计未采用，无回执不推断。H 的同名字段仅衡量精简副本生成，桌面 B 没有采用证据。程序采用结果不能证明模型采用了提示。
- 带提示、未命中分别报告调用数、当前独立核验通过数与确认纠正数。复用当前版本审核和 [纠正分类](../../knowledge/corrections.py)，确认纠正数除以该组全部调用数，无核验返回 null。审核不均衡，无法据此推断总体错误率或因果改进。撤回、源版本改变及过期在下次读取生效。不会将统计作为自动入库依据。
- 复用 [只读采集快照](../../capture/sample_store.py)和 Pydantic。LangChain 回调不能证明工具签收、角色采用或后续审核，不补调模型。见[统计与撤回回归](../../../tests/test_gemma_effects.py)。

仅主工作区同源只读 `GET /api/rag/effects`，不接收参数。返回 UTC 生成时间、按保留期与最近七天（不超保留期，合并重复）汇总的 windows、跳过数 invalid 和历史读取失败标志 history_unavailable。无回执是空集，坏回执单独排除，回执库无法读取返回 503。工作台历史不可读时保留查询统计。不会返回检索词、条目版本、任务编号、缺陷内容或原始日志。

- [查询回执](../../knowledge/README.md)按发生时间归组，桌面与工作台分别统计。命中率的分母是有效查询数，桌面采纳率按采纳数除以明确反馈数，包括明确未用，不含未反馈。耗时只平均有计时的查询。网页试搜与独立评测不写日常开发回执。
- [观察统计](rag_effects.py)复算请求和调用编号的匿名摘要，关联现有回执。复用 iter_history 及 [measure](../../evaluation/evaluation.py) 的请求边界、独立验证和计量规则，用 [read_task_snapshot](../../workflow/task_store.py) 核对日常任务状态及返修。只计窗口内开始且已结束、有首个开发调用匹配的请求，单任务计一次。首次提供与未提供两组不因返修期命中换组，未进入该口径的查询计入 unlinked。
- 每项给出有效任务数 n 和均值或比例，分母为零返回 null。首次通过要求开发、独立测试和审查通过且无退回，明确缺陷算不通过，未核实不入分母。复发限定完成返修后同一请求的同一开发项再次出现完全相同的问题描述，未复验或无法确认不算未复发。返修计完成轮次，耗时为请求耗时（恢复包含等待）。主模型只计完整上报轮次的请求输入加输出，不重复加缓存或推理子项，不含辅助模型。
- LangChain 链回调可提供角色开始证据，无法核实桌面采纳、返修和请求级结果。直接复用已有调用关联、Pydantic、SQLite 只读连接和标准库统计，不调用文档加载、HTML 转换、切分、模型、向量索引或评测任务。没有同条件开关对照，不能推算因果提升。见[接口与回执回归](../../../tests/test_rag_effects.py)。

## 开发知识接口

主工作区通过[开发知识接口](knowledge_api.py)提供同源、禁止缓存的 `GET /api/knowledge`（条目和统计）及 `POST /api/rag/search`（仅 query 单行 1–200 字，最多五条）。两者返回 items、mode、skipped，来源不可核实或独立日志服务返回 503。试搜不写使用反馈。详见[数据边界](../../knowledge/README.md)。

## 错误案例

[案例接口](case_api.py)沿用仅本机同源、禁止缓存、禁查询参数、严格 JSON 与线程池边界，指定独立日志目录时禁用。GET `/api/cases` 返回摘要和异常来源数，旧批次首次读取可缓存同请求的脱敏摘要。POST `/api/cases/detail` 仅接收案例 id（1 KiB），返回事件和原始结果。日常案例保留原编号、版本、同请求样本资格和最新复盘。仅已通过的日常案例按需返回所选产物，训练 JSON 包含本机明文。

存在可核实的日常失败时，详情中的 `auto_draft` 基于同一案例已存证据返回待核验草稿。草稿的 `evidence` 通过事件类型、阶段、时间和角色关联同一详情里的证据，列表顺序或外部日志补充不影响定位。`evidence_gap` 提示旧版或截断证据可能不全。草稿不改变案例版本、人工 `draft` 或审核状态，无法用于审核或转换。独立日志和评测没有该字段。

工作台失败草稿可附只读 `repair_assessment`。`business_defect` 表示当前配对的独测或审查回执确认缺陷，且原任务已达到返修上限。`workbench_blocker` 依据宿主明确记录的签收能力冲突。`evidence_pending` 表示还需核实，包含原任务结果未知的情况。该字段仅说明处理方向，不创建或续跑任务，也不改变审核、资料取用及训练资格。

当前工作台案例详情可附 `repair_request_id`，仅展示由[可信入口](../../workflow/README.md#建立关联修复任务)已经登记并与同一原请求、案例编号匹配的关联任务。关联任务的详情可附 `repair_source_request_id` 返回原请求。页面只读取和定位已有记录，不接受执行授权。

[历史汇总](case_history.py)复用 iter_history、MonitorEvent、read_swe_history 和 read_issue_history，按原请求合并，缺失请求时分开保留各轮次、题号与执行组，匿名日志按事件分列。来源不全时返回 incomplete，单次请求最多展示 512 条监测及评测事件，超限提示缺口。日志 l- 和评测 e- 编号仅供查询，时间或原请求可能为空。只读投影不加入样本、复盘或 RAG，不复制评测原文。LangChain Core 1.9.5 的回调不覆盖离线归档和宿主错误，沿用现有 Pydantic 校验和标准库计数，不新增模型调用。

POST `/api/cases/review` 限 32 KiB，按[严格契约](../../capture/cases.py)提交 id、version 与 save、approve 或 dismiss。保存覆盖此前核验，独立核验后可取用，忽略或撤销须说明理由。不存在或过期返回 404，版本或状态冲突 409，证据或操作不合规 422，读写异常 503。结果不明先刷新核对。页面不可新建来源、指定日志、写入索引或发起训练。[联测](../../../tests/test_error_cases.py)核对隔离、并发版本及撤销。

`capture.failed` 沿用监测事件白名单，只展示固定告警。事件与评测接口不读取[独立样本库](../../capture/README.md)。

[材料精简](../../models/README.md#强制选材)的 `material.*` 事件复用现有 MonitorEvent 数值字段与固定消息白名单。模型调用有耗时，文本计量有前后估算值。另有 `material.reread` 和 `material.diff_reread` 标记源码或差异精简后的同参同文重查，用原精简签收的角色调用编号和工具序号关联，附完整回执估算量，不计入模型调用或 C 搜索重查。详见[开发日志](../../logger/README.md)。事件不向页面传输候选和结果正文。

仅 `codex.requested` 和 `gemma.requested` 可附带 [model 和 model_source](../../logger/event_labels.py)。`requested` 表示明确下发的型号，`configured` 表示 Codex 本机配置预期。两者均不能证明服务端最终执行版本。历史记录缺少字段、型号不可信或来源不匹配时省略字段对并保留事件。两种后端共用 `turn.started`、`turn.completed` 和 `turn.failed`。

## 通用训练集导出

[数据集接口](dataset_api.py)只允许本机同源操作，独立日志服务禁用。GET `/api/cases/dataset` 读取全库来源计数、缺口、排除量、主题、生成状态和版本。POST 同路径只接受 `{"action":"generate"}`，由后台线程调用一次受限 Codex。仅在用户点击后生成，页面轮询只读。POST `/api/cases/dataset/download` 只接受 version（64 位小写十六进制），返回 UTF-8 JSONL，逐行仅含 messages。两个请求均限 512 字节。

[来源归并](dataset_sources.py)复用案例汇总和脱敏事件。每个案例的每类问题至多计一次，各类有交集。排除已忽略或无法分类的记录。采集有缺口时仍统计明确的事件，提示来源不全，不推断缺失部分。评测只贡献固定技术类别计数。原文、身份、题号、日志和哈希均不进入生成提示。按所有来源和补充事件的本地摘要，在当前项目知识目录 datasets 下独占创建回执。来源变化后须手动生成新版。并发操作冲突返回 409，来源或回执不可核实返回 503。空结果、失败和未知结果均不自动重试。下载时重查当前来源、版本、样本结构和脱敏限制。

[生成器](../../knowledge/dataset_generator.py)复用 LangChain PromptTemplate、RunnableLambda、受限评阅入口和当前 Gemma 定位、交接补查、阅读及交接选材提示。通用解析器不能核实引文唯一性、编号范围或类别归属，故在本机逐项检查并去重。每类最多合成一题，每次最多 12 题。合成结果未经语义审核，独立于真实纠正、知识检索和训练。见[接口回归](../../../tests/test_case_dataset.py)与[合成样本校验](../../../tests/test_dataset_generator.py)。

## 训练样本

[桌面旁路](../../capture/README.md#桌面旁路采集)仅在 B 环节补证后出现。列表项、详情和审核回执增加 `origin="desktop"`，详情 `source.metadata.source` 为 `desktop`，`source.feedback.desktop` 返回使用编号、候选外标记与三项自报证据。工作台原契约不带这些新增字段。只有成功的桌面定位可以保留原答提案，独立核验要求不变。浏览器不能发起采集或补录。

[审核接口](candidate_api.py)复用本机同源门禁、禁缓存响应、严格 JSON 请求体与线程池。注入独立日志目录时禁用。与 [CLI](../../capture/candidates.py) 共用 list_candidates、process_candidate、审核校验和写入前的来源及版本比对。LangChain 的模型和工具回调不负责任务来源、独立审核或 SQLite 事务，无需调用模型。

- `GET /api/candidates` 同 CLI list，返回摘要、数量和无效请求计数。无查询参数。
- `POST /api/candidates/detail` 仅收 id，最多 1 KiB。同 CLI show，仅此接口返回单条原文与历史。
- `POST /api/candidates/review` 最多 1 MiB。提交 id、action 和[对应 CLI 字段](../../capture/README.md#训练候选审核)，包括当前 version，均在同一 JSON 对象。只返回已更新的摘要。
- 正常均返回 200。404 无有效候选，409 版本或状态冲突，413 超限，422 审核资料无效，503 服务不可用或读写未确认。错误只返回固定 detail。参见[隔离联测](../../../tests/test_candidate_api.py)。

## 事件与任务

服务在[监测入口](../README.md)启动，仅供本机同源浏览器访问[开发日志](../../logger/README.md)、[前端构建产物](../frontend/README.md)和原任务。事件接口只读。旧任务按[历史查询](../../workflow/README.md#原任务恢复)处理，页面不能直接访问 CLI、模型、工具或数据库。

## 入口与边界

- `monitor_api.py` 的 `create_app()` 默认使用 `development.logging.directory`，留空时读取 `~/.jobpilot/development`。静态目录默认为 `../frontend/dist`。仅宿主可在构造时替换目录。API 均不接受查询参数。
- 入口只监听 IPv4 回环地址，接受 `localhost` 或 `127.0.0.1` 的 Host。拒绝跨源浏览器请求。只开放页面、构建资源和下列接口。访问日志只记固定路由类别、状态码和响应头耗时。本机其他进程也能读取接口，请勿反向代理或共享端口。
- `monitor_events.py` 通过 Pydantic 严格校验时间戳、级别、请求编号、角色、工具类型及指标。复用角色枚举、开发日志的条目编号规则和[标签校验](../../logger/llm_log.py)。`message` 由事件对应的固定中文说明、已验证的摘要或操作标签、失败原因重建。文件中的原始文案、命令、路径、参数、堆栈及额外字段不会返回。
- 运行监测与质量概览共用 [MonitorEvent](monitor_events.py) 的事件白名单。检索词提取、检索降级、语义与精排模型加载及评分、请求摘要保存失败只展示固定文案和已校验的事件字段。新增日志类型时须同步登记并验证实时窗口和历史读取。未知事件仍计入跳过数。
- 总控流程使用 `pilot.plan.*`、`pilot.manager.*`、`pilot.review.*`、`pilot.developer.*` 和 `pilot.codex.*` 固定事件，仅按同一规划 UUID 关联。项目经理及开发 Agent 回执不会生成旧角色调用。开发 Agent 自检回执只进入待验收，直连阶段仍从原事件读取。见[请求追踪](../../workflow/README.md#请求追踪与交付)。普通 `request.finished` 只说明该次调用已经结束。历史缺少阶段证据时不补写。

## 角色管理

`GET /api/roles` 复用本机同源访问校验，按 `{id, name, description, can_execute}` 返回 Pilot、原生项目经理、开发 Agent、测试 Agent 和只读审查 Agent。项目经理、开发和只读审查 Agent 的公开描述来自[项目 Codex 注册](../../../.codex/config.toml)。测试 Agent 的公开描述来自与宿主注册参数共用的[固定 TOML](../../agents/pilot-tester.toml)。角色的实际可选及执行权限由宿主核实。见[监测接口回归](../../../tests/test_monitor_api.py)。

`GET /api/agent-settings` 返回当前版本、各角色的有效模型能力和已保存档位。`POST /api/agent-settings` 接收一个角色的 `role`、`revision`、`effort` 和设置时核实的 `expected_model`，使用 `effort: null` 恢复默认。接口复用本机同源和 JSON 限长校验。版本或模型变化返回 409；当前模型支持且符合项目策略的低、中、高档可以保存。独立日志服务禁用设置读写。保存只写角色偏好，新工作台任务在首次登记时固定配置版本。见[设置与快照回归](../../../tests/test_agent_settings.py)。

同号原生测试阶段复用现有事件白名单，`pilot.tester.*` 只返回固定状态文案和时间。真实请求画布在有效开发回执之后凭测试认领和阶段事件展示测试节点。通过显示待只读审查，缺少终态显示未确认。

## Gemma 评测

[排序统计](gemma_reports.py)在各组得分中提供 `ranking_cases`、`recall_at_5`、`rerank_recall_at_5` 和 `mrr`。仅返回可核实指标。新轮次复核名次范围、去重、命中数和静态前三项。旧轮次须核对本地固定题库 SHA-256、题号、目标数和实际主定义命中后才复算 MRR。初排重放附档 `output/tests/initial-<题库与源码联合摘要>.json` 限 128 KiB，包含 `snapshot` 与按题号列出的前五个原始限定名 `initial`。校验摘要、同一题集、静态主定义前缀、截断状态及清单范围后标注 `initial_replayed`。缺失或损坏时保留原报告，初排缺测。接口不运行检索或模型，也不暴露候选。见[检索评分与用例](../../../tests/test_gemma_reports.py)。

同源只读 [GET /api/gemma](gemma_api.py) 返回生成时间、当前 Codex 检索辅助的开关与配置型号（`enabled` 仅当主角色为 Codex 且 A–F 至少勾选一项时为真）、`runtime` 和 `offline`。不接收目录、查询参数、原文或命令，不访问模型服务。配置或日志不可读返回 503，报告目录不可用则保留运行统计。完整任务正文和候选内容均不返回。

- [日志汇总](../../logger/README.md#gemma-代码辅助)复用 `iter_history` 与 MonitorEvent，仅覆盖仍能读取的归档。启用请求、参与请求均按编号去重，角色重试计入调用次数。耗时为模型调用尝试的算术平均和最近秩 P95，用量缺报按次数列出。历史定位和搜索事件独立计数，最近 30 条供查原请求。无法解析或令 Token 合计超出浏览器安全整数范围的日志行计入跳过数。仪表盘刷新不写入评测库。
- [离线汇总](gemma_reports.py)只在工作区 `output/tests` 内识别 `retrieval-<32位小写十六进制>/report.json`、`search-delivery-<同格式>/metrics.json`、`evidence-<同格式>/report.json`、`assist-<同格式>/report.json` 和 `compare-<同格式>/report.json`。扫描上限 4096 项，按文件修改时间取最近 64 份候选，每个文件至多 1 MiB、1024 例。忽略纯静态轮次，超限、无法读取与单份异常分别标识。旧报告没有工作区状态时保留未知。
- `offline.compare` 按完成时间倒序提供[三路诊断卷](compare_report.py)。同目录只读取固定的 `static.jsonl`、`gemma.jsonl` 和 `codex.jsonl` 作为逐题依据。按编号、角色和目标数对齐三路，从 160 项中共同剔除任一路未确认的项，质量按剩余项计，调用、耗时与用量仍覆盖全部尝试，三角色共用的调用只算一次。旧单路契约无法描述这两个分母、静态保留原文或直连缺少初排，故复用其 Pydantic 指标和计数字段，单独核对三份逐题记录与汇总。仅返回受限标识、聚合指标、题号、角色与枚举结果，不返回原始行、备注或 HTML。复用快照和重复键校验，单轮损坏整轮跳过。该检查不能认证来源或还原模型选择，LangChain 的检索和调用回调也不能验证归档间的判分和计量。见[三路归档回归](../../../tests/test_gemma_compare.py)。
- `offline.assist` 按 UTC 记录时间倒序提供[辅助题库](../../evaluation/README.md#gemma-辅助题库)聚合报告。诊断卷按 A–F 共 160 项，留出卷按 B、D、E、F 共 20 项。各项指标在所属组内给出命中数和分母，零分母表示无样本。A、B、D、E 统计主定义排名及 MRR，D、E 的完全正确率按主定义判定，整题通过还需关联证据。F 的完全正确率按补选集合与空选合计，不推测候选名次。C 的缩减量以封装后字符计，E 的各角色分别评分，同题共享调用只计一次，原选材卷不再叠加。保留实际调用失败和用量缺报。复用目录边界、快照读取、重复键拒绝和 Pydantic [分卷契约](assist_report.py)，只读汇总文件，拒绝未知字段或计数不符的整轮。该校验不证明归档来源或逐题判分正确。LangChain 检索器和模型回调无法校验归档组别与样本分母。参见[接口回归](../../../tests/test_gemma_api.py)。
- `offline.evidence` 按报告内的 UTC 时间倒序返回[代码选材专项报告](../../evaluation/evidence_report.py)。独立列出诊断 40 题和盲测 20 题，保留版本、题库和快照摘要。逐题提供编号、角色、首个失分阶段或通过结果、调用次数、已知 Token、上报次数和耗时。新档的非交接题还提供 `ranking`，含候选数 `pool_size`、初排名次 `initial_rank`、选出数 `selected`、最终命中名次 `hit_rank`。名次从 1 起，0 表示未命中。旧档无此字段，不推算遗漏的名次。只接收全套非交接题都有名次或都无名次的报告。E 组只核对交接补选。无候选池与有池但未召回分列。未执行的后续阶段不计入分母。复用同一份 Pydantic 契约核对目录编号、题号顺序、阶段结果和计量，拒绝意外字段，失配整轮计入跳过。LangChain 模型回调不校验已存报告的题组边界和调用状态。
- 检索对照只比较同份报告里的静态、Gemma 辅助和可选的 Codex 直连组。逐组核对题号无重复、无缺失，每题必需位置数一致。旧报告返回 `codex: null`。直连组返回相同的得分字段，另附配置型号 `model` 和推理强度 `effort: "low"`。每题须记录一次成功调用，Token 缺报单独计入 `unknown_usage`。直连组存在但不完整或校验失败时整轮计入跳过，不读取临时目录中的进度文件。
- 仅 Gemma 组可在 `matches` 中附带 `alternative`。该题必须为 `ambiguous`，`missing` 包含 `unique_definition`，仅一次模型调用且无失败。一个主定义与一至两个备选的完整名称须互异，末级名称须相同。备选只保留歧义线索，选出数与命中上限仍只按主定义计算。静态或直连组夹带备选、备选与明细不符均跳过整轮。接口不返回候选名称和路径。
- 直连组复用 [snapshot_digest](../../evaluation/retrieval_eval.py) 核对题库和源码摘要清单的绑定。仅用 [is_public_source](../../tools/retrieval_scope.py) 在内存核对名称范围，不读取清单指向的文件，也不返回清单、题目或回答。摘要核对能发现报告内的错配，不能验证归档来源或重新确认历史会话。
- 精确率按命中数除以选出数，召回率按命中数除以必需数，F1 按两倍命中数除以两者之和。分母为零时返回空值。完全正确率以整题为单位。仅[直连组](../../evaluation/direct_retrieval.py)记录未知或重复主定义的数量 `invalid`，这些错选计入选出数，不能命中，整题不计完全正确。筛选实验只统计同组样例与强制重查估算，不能推断线上节省或补读概率。

复用 `read_snapshot`、`parse_unique_json`、型号白名单、Pydantic 和 [code_eval](../../evaluation/code_eval.py) 的统计公式，按逐题记录复核已存的汇总，不重新判题。LangChain 的文档加载、切分、检索和模型回调不提供文件身份、多组报告与 CLI 回执核验。见[接口回归](../../../tests/test_gemma_api.py)、[报告回归](../../../tests/test_gemma_reports.py)和[工具回显回归](../../../tests/test_swe_driver.py)。

## 模型设置

[设置接口](model_settings_api.py)沿用[监测入口](monitor_api.py)的同源校验、耗时和错误响应。GET 和 POST 都要求唯一的 `Sec-Fetch-Site: same-origin`，POST 还要求同源 `Origin` 和 JSON。禁止查询参数。

- 普通启用请求的 `runtime.skips` 和实际策略代码评测单题的 `gemma_assist.usage.skips` 复用[跳过原因白名单](../../logger/retrieval_metrics.py)。分别按请求归属累计点名定位、全库预检、搜索筛选的判断次数，不改变模型参与率或无效日志数 `skipped`。
- [长搜索筛选](../../tools/README.md#gemma-筛选长搜索结果)的 `retrieval.search_selected`、`search_kept`、`search_failed`、`search_unavailable` 事件沿用固定消息白名单。分别表示采用、保留原文、模型失败及清单不可用。
- `GET /api/model-settings` 返回 `{agent_provider, assistant_model, gemma_model, gemma_stages, retrieval_override, summary_override, models, ollama_available, revision}`。`agent_provider` 返回 `codex`，包含加载了旧 Gemma 主角色设置的场合。辅助默认型号和本机 Gemma 型号可为 `null`。「Gemma 辅助环节」使用 `gemma_stages` 对象，小写 `a` 至 `i` 对应[九项设置](../../../backend/config/README.md#开发专用-codex)。只读的 `retrieval_override` 对应 A–H，`summary_override` 对应 I，为 `null` 时各自使用辅助默认型号。清单仅含本机对话模型。清单不可用时返回空数组和 `ollama_available=false`，保留原配置。
- `POST /api/model-settings` 仅接收 `{agent_provider, assistant_model, gemma_stages, revision}`，`agent_provider` 仅接受 `codex`，九个布尔值均必填。缺项、多余项、旧版总开关或非布尔值均拒绝。复用 [read_json_body](json_body.py) 限制 4 KiB 并拒绝重复字段。保存前重新核实清单，新选辅助型号须在清单中。新增勾选或已勾选环节的有效型号变化时，逐项通过 `LlmSettings.require_gemma` 和本机清单核实，重复型号只检查一次。保留辅助型号时即使清单不可用也可减少勾选。成功返回同结构和保存后的版本。不会更改授权、启动角色或自动切换模型。
- 错误仅返回 `{detail}`。版本过期或写入冲突返回 409，输入或新选型号无效返回 422，无法读取配置、核实所需清单或保存时返回 503。

复用[配置版本校验与原子保存](../../../backend/config/model_preferences.py)、Pydantic 和 [list_chat_models](../../../backend/llm/ollama_client.py)。LangChain 的提示、文档处理、检索、聊天模型和回调接口不负责本机清单或配置事务，此处不发起推理。见[隔离接口测试](../../../tests/test_model_settings_api.py)。

## 本机辅助任务

[辅助接口](assist_api.py)只接收本机同源页面的请求。GET 和 POST 都需要唯一的 `Sec-Fetch-Site: same-origin`，不接受查询参数。POST 还需要同源 `Origin` 和 `Content-Type: application/json`。

- `GET /api/assist` 返回 `{models, agent_model?}`。`models` 按辅助任务列出配置，`agent_model` 单独读取工作台本机 Agent 的默认配置，仅返回符合日志白名单的 Gemma 型号。缺失时省略，当前配置不能证明历史调用或服务在线。读取配置不探测 Ollama，也不启动推理。
- `POST /api/assist` 仅接收 `{task, text}`。支持 `intent` 意图初筛、`requirements` 需求整理、`summary` 上下文摘要、`logs` 日志摘录、`retrieval` 检索词提取和 `examples` 评测数据草稿。每次只整理用户提交的原文，不读取路径、不联网检索、不写题库、不授予执行权限或分派开发。
- 正文限制为 1 至 4000 个 Unicode 字符，拒绝纯空白、空字符和无效编码。请求体上限为 64 KiB。成功返回 `{task, model, elapsed_ms, fields}`，其中 `fields` 是包含 `label` 与 `value` 的对象列表。结果仅供核对，接口不保存正文和结果，不自动重试。
- 错误仅返回固定的 `detail`。400 表示带查询参数，403 表示非同源，413 表示请求过大，415 表示非 JSON，422 表示请求无效，409 表示辅助任务忙碌，502 表示模型输出无效，503 表示配置或服务不可用。

[请求解析](json_body.py)复用题库的流式限长与重复字段检查。模型名由 [LocalModel](../../../backend/config/settings.py) 校验。推理复用[本机辅助服务](../assistance.py)与 [LangChain 结构化输出和链回调](../../../backend/llm/README.md#复用和边界)。LangChain 的文档加载、HTML 解析、转换、切分与检索接口不负责 HTTP 同源校验或请求限长。路由耗时沿用监测中间件。见[模拟接口测试](../../../tests/test_assist_api.py)。

## 中文开发评测

[题库接口](quiz_api.py)和[评测记录](../../evaluation/quiz_store.py)仅供本机同源页面使用。浏览和导入不会调用模型。所有路径均要求唯一的 `Sec-Fetch-Site: same-origin`，POST 还要求同源 `Origin` 和 `application/json`。流式读取时限制裁判请求体不超过 1 KiB，删除单个模型的本轮记录不超过 4 KiB，其他请求体不超过 8 MiB。不接受外部地址、文件路径、模型参数或工具命令。错误响应只返回固定的中文 `detail` 和必要的位置提示，不回显题目、答案或异常原文。

| 方法和路径 | 内容 |
| --- | --- |
| GET `/api/datasets` | 返回 `{revision, banks}`。首次创建时载入 [P0](../../evaluation/p0-questions.json)、[P1](../../evaluation/p1-questions.json) 和[中文开发复盘集](../../evaluation/development-questions.json)。后续读取不自动补题。 |
| POST `/api/datasets/preview` | 传入 `{format, text}`，返回 `{questions}`。只解析本次上传文本，逐题生成新编号，不写入题库。 |
| POST `/api/datasets` | 提交读取时的版本和修改后的全部题库。后端校验通过后原子保存并返回新版本。版本冲突或已有运行返回 409，需刷新核对。 |
| POST `/api/quiz-runs` | 传入 `{bank_id, revision}`，选择当前版本中的非空题库。202 返回启动状态，后台独立答题。 |
| POST `/api/quiz-comparisons/delete` | 提交 `{comparison_id, model, run_ids, judged_run_ids, confirm_delete: true}`，仅删除最新一轮对比中指定模型的 8 条记录。传入该模型全部记录编号，另列其中已评审的记录编号，可为空数组。成功返回 200 和 `{comparison_id, model, deleted: 8}`。缺少模型名的旧请求返回 422。 |
| POST `/api/quiz-judge` | 仅接受 `{run_id, confirm_external: true}`，用户逐次确认将所选记录的开放题材料发给 Codex。202 返回启动状态。记录不存在、无法唯一定位、已评分、没有开放题或评测忙时返回 409。 |
| GET `/api/quiz-runs` | 返回 `{active, error, runs}`。`active` 为 `{bank_id, done, total}` 或 `null`，裁判运行时另含 `judge_run_id`，进度按开放题计数。`error` 为最近一次故障说明或 `null`。普通评测保留最近 10 次及每个在用题库的最新一次，去重后最多 30 条。三模型对比独立保留最近 24 条。合计最多 54 条，按完成时间倒序。`prompt_version` 标识提示词版本，旧记录按 1 读取，任务格式指令使用版本 2。 |

[Codex 裁判](../../evaluation/judge_eval.py)从已完成的普通或三模型评测快照读取有评分要点的题目，分批向外部模型发送题面、标准答案、评分要点和实际回答。没有要点的题目只保留原规则分。确认前请核对材料，避免发送敏感信息。裁判复用 LangChain 调用和本地 LangSmith 实验核对，不上传到 LangSmith。模型调用期间，答题、裁判和题库修改互斥。

历史记录的 `judge` 为空表示尚无裁判报告。报告包含 `model`、`version`、UTC 开始时间 `started`、耗时 `elapsed_ms` 和逐题 `results`。每题保存原题号 `id`、分数 `score`（0、0.5 或 1）、中文理由 `reason` 和原文摘录 `evidence`。Pydantic 核验每道开放题恰有一条结果，且摘录逐字来自该题回答。模型接口不管理本机快照事务，后端复用评测的跨进程锁和 SQLite 事务，复核原记录未变后一次性附加报告，保留原有作答、规则分、顺序和留存期限。失败或中断不保存部分报告，不自动重发，须核实后再手动确认。见[裁判接口测试](../../../tests/test_judge_store.py)。

[三模型对比](../README.md#本机三模型对比)仅由本机程序通过 `start_run(directory, bank_id, revision, comparison=Comparison(id=group_id, model=tag))` 依次启动。每轮使用独立编号，预热后复用同一题库版本，逐组核对完成结果。网页启动答题时不能指定模型或对比编号。`comparison_id` 为空表示普通记录，已有记录无需迁移。复用 Pydantic 配置副本、`open_llm` 和 LangSmith 离线实验，仅替换本轮模型标识，不改全局模型、连接和推理设置。SQLite 版本校验、运行互斥和历史留存沿用本机题库逻辑。

删除单个模型的本轮记录复用同源校验、`read_json_body`、Pydantic 和现有 SQLite 事务。核对最新一轮完整性、模型、该模型的全部记录及附带的 Codex 评审。对比未完成、快照变化、重复提交或答题及评审进行中返回 409。删除成功后，该模型本轮作答、评分和评审无法在页面恢复，其他模型、轮次、普通评测和题库保持不变。只处理本机记录，LangChain 和 LangSmith 无法管理本机 SQLite 事务，不调用模型或云端删除接口，不卸载本机模型。见[接口测试](../../../tests/test_quiz_api.py)。

删除前须收齐同版三模型各八套题。删除后在 `comparison_remainder` 中单独保存本轮编号和剩余规模。历史响应增加 `comparison_size`（16 或 8），重启后仍可展示保留模型的成绩。删除最后一行或新一轮写入首条记录时清除标记。没有标记时省略该字段，仍按 24 组核对，避免把运行中途的 8 或 16 条记录误当作完整对比。

[补齐命令](../../evaluation/install_datasets.py)复用 `Library`、`read_library` 和 `save_library`，不直接改 SQLite。LangSmith 的托管数据集接口不负责本机版本竞争和重名保护，LangChain 的检索与提示词接口也不负责安装题库。

导入文本上限 5 MiB，支持 UTF-8 CSV、JSON 数组、含 `questions` 的 JSON 对象和每行一道题的 JSONL。使用 `question`、`answer`、`category`、`keywords`、`source` 或「题目、标准答案、分类、评分要点、来源」。也可导入 LangSmith 的 `inputs.question`、`outputs.answer` 和 `metadata` 中的分类、要点、来源。题目和标准答案均须包含中文，省略分类时为「自定义」。要点可用中英文分号或换行分隔。使用数组时每项只能有一组，不能包含分号或换行。组内用 `|` 表示可替代的写法。任一条不合规整批拒绝，JSON 数组按题序提示，CSV 和 JSONL 按行提示。

[后端契约](../../evaluation/quiz_models.py)限制最多 20 个题库、每库 200 题、合计 500 题。库名和库内题面分别核对重复，忽略全半角、大小写和空白差异。预检或保存格式无效返回 422，超过字节限制返回 413，数据库不可核实返回 503。

在开发日志目录独立维护 `quiz.sqlite3`。本机明文保存题库和已完成实验的题目、标准答案、模型回答、缺失要点、得分及耗时，编辑题库不会改写已有实验。请勿导入包含密钥、凭据或个人敏感信息的内容。沿用[评测库](../../evaluation/evaluation_store.py)的文件检查及进程锁，写入通过 SQLite `BEGIN IMMEDIATE` 串行核验版本。独立的 `quiz-worker.sqlite3` 仅用于进程间互斥，模型调用期间不占用数据事务。服务中断后释放锁，下次读取将未完成记录标为中断，不自动重跑。进度到达题目总数后还需核对全部得分，失败或中断不写入结果。

[本机答题器](../../evaluation/quiz_eval.py)使用 LangChain 的本机模型接口及 LangSmith 的 `Example`、`Client.evaluate`，只向本机模型提供题面。LangSmith 的 `upload_csv` 和 `create_examples` 要求服务端写入，LangChain 的 `BaseLoader`、`BaseDocumentTransformer`、`TextSplitter` 和 `BaseRetriever` 不负责样例与答案的一一对应和数据库版本事务。导入用标准库 `csv`、`json` 与 Pydantic 完成，接口耗时沿用监测中间件。见[离线接口测试](../../../tests/test_quiz_api.py)。

## 日常开发

主工作区只接受本机同源、无参数的 `GET /api/daily`。[日常开发接口](daily_api.py)从[只读任务快照](../../workflow/README.md#原任务恢复)按创建倒序读取工作台记录。复用 `match_roles` 与 `DEVELOPERS` 筛选已识别前后端开发目标的非评测任务，含需求文档阶段停止的任务。排除单独测试、未识别目标及独立评测。可选 `desktop` 下的 `tasks` 是[桌面开工记录](../../workflow/README.md#桌面任务统计)，含任务编号、脱敏摘要、状态、开始与可核对的结束和耗时。成功任务包含交付凭据。`items` 保留未绑定任务编号的旧交付，已绑定并核验的交付仅在原任务下显示。同一只读快照读取两类桌面记录，返回损坏数 `skipped` 和读取异常 `unavailable`。读取失败时保留工作台记录。接口不启动角色，不生成或改写 SWE 报告。

返回 `items`、无法校验的快照数 `skipped`（含无法判断来源的旧记录）和日志缺项提示 `log_incomplete`。每项仅提供编号、意图摘要前 240 字、状态、阶段、版本、返修轮数、交付证据、确认提交号及日志用量。无摘要返回 `null`，不回退到用户原话。`evidence` 复用 `delivery_gap` 指明首个证据缺口，证据齐全后，待入口确认显示 `pending`，已有有效确认显示 `confirmed`。任务库不可读或使用独立日志服务返回 503。

监测页面以 `Accept: application/vnd.jobpilot.daily+json` 请求同一路径。该响应将原来的任务、桌面开工记录和旧交付投影成按时间倒序排列的 `activity`。以 `source` 和记录编号区分来源，共享摘要、状态、起始时间、可核对耗时、提交号和用量。旧桌面交付按登记时间排序，开始时间未知。桌面模型用量一律为 `null`。每项保留原来源的详情记录供现有面板读取。旧客户端仍可使用原结构。这里复用只读查询、Pydantic 和同源路由分发，LangChain 的模型、检索和运行回调无法统一已经分别持久化的任务记录。

`legacy_missing_dispatch` 是 `skipped` 中已识别为缺少调用历史的无版本快照数，零条时省略。旧快照仍不能用于确认交付或恢复任务。缺少可靠的任务总数时，列表只报告各来源覆盖范围。

用量按请求编号复用 `iter_history` 的字段白名单和 `measure` 的开始时间、耗时及已记录工具失败次数。合计值不能还原输入、缓存和输出分项，因此在同一次扫描中核对调度、轮次和各字段。调度或轮次不符时 Token 未知，某一项缺报时该项未知，输入缺失或缓存超过输入时缓存未知。缓存包含在输入中。日志缺失、轮转中断、损坏或缺项会提示，缺少可靠开始事件的任务保留快照并返回 `usage: null`。这些观测值仅覆盖现存记录。LangChain 的运行回调无法补齐历史字段，此接口不触发模型或回调。[虚构数据验证](../../../tests/test_daily_api.py)。

工作台已确认取消且缺少完成耗时时，若原始开始、取消事件均可核对，则取两者之间的墙钟时间，包括等待。仅请求取消时不据此生成耗时。

主工作区的 `GET /api/daily/{request_id}` 按同一规则读取单条工作台任务。使用 [详情聚合](daily_detail.py) 复用 `read_task_snapshot`、`describe_daily_task` 和 `measure`。工具按现有计量的配对结果归入角色调用，只在日志明确上报或带相同事件编号的起止可配对时计时。未确认工具次数单列。根据当前调度记录校验日志中的角色和调用编号，快照与历史日志缺一时保留已核对字段。验收统计复用 `saved_reports`、`receipt_runs` 和 `DeliveryReceipt`，使用匹配的宿主凭据说明测试通过数和前端验证。改动文件数按各开发项最近一次开发或返修的凭据去重统计。规划阶段因回执无效停止时，`plan_issue` 取当前请求最近执行段最后一次项目经理规划失败事件的已校验日志标签。重新确认或恢复后清除上一段诊断，缺报不从旧失败补齐。完整需求、回执原文和决策令牌仍由原任务入口提供。

`acceptance.case_links` 复用已核验计划中的案例与子任务编号，关联开发、独测回执和任务提交。缺少结构化关联时省略。任务级测试回执只报告已签收的测试结果，单个案例的实际通过情况仍须查验。受阻、失败或待核实时，`current_task_id` 只指向快照中的当前子任务。返回的停止原因沿用 `stop_reason`。中断后仅日常详情可以读取与全部已保存回执逐项匹配的调用前缀，额外的未确认调用不提供验收证据。Pydantic 校验和任务库读取可核对这些已持久化记录，LangChain 生命周期回调无法替代回执或 Git 确认。

[辅助聚合](daily_assist.py)读取已核实的 Gemma 监测事件、采集决策以及角色对应的开发知识回执。模型运行和批次中的匹配证据分别计数。回执的角色执行结果、是否提供知识、命中条目标识与采纳状态分别展示，正文不进入聚合结果。采集过期、不可用或缺报时保留其他来源。

日常标准工具调用沿用 [TurnMeter](../../logger/swe_usage.py) 的可靠采样和 [CodexEvents](../../logger/codex_events.py) 的数字白名单，三项样本总和与轮次上报一致时才记录首响输入、首响缓存输入和响应数。旧记录与不满足核对条件的调用留空。LangChain 回调无 App Server 逐响应累计通知，也不核对任务及交付凭据。接口读取不调用模型或创建历史记录。

## 代码评测报告

JP 工作台结果中的可选 `rag_learning: true` 标识单列的学习实验。它随原报告保存，即使辅助归档缺失，页面仍隔离该轮次。直连和 GP 不接受此标记。辅助归档与标记不符时不补入，学习实验不匹配普通 Gemma 基线。知识库与试搜的 `origin` 另支持 `procedure`，只提供[通用方法及请求数](../../knowledge/README.md#从错误自动提炼)。

最新报告与历史接口仅在读取时由[宿主](swe_api.py)为匹配的 JP 工作台结果补入可选 `rag_assist`。原始报告不可自报该字段。缺失表示无可核对的归档，`off` 表示关闭，`unavailable` 表示记录无法核实，`recorded` 的 entries 按开发调用顺序列出至多 64 项，可为空。版本、条目编号、标题、角色、阶段、结果、检索毫秒、确认送达估算 Token 和采纳声明来自[冻结版本与计量](../../evaluation/README.md#jp-评测的-rag-辅助)，不返回提示、调用编号或模型回复。

### Gemma 独占定位的 Token 收益

历史接口在 [attach_assistance](swe_api.py) 的同一批已核验归档内，仅为 JP-001 的 `gemma_only` 工作台作答补充 `gemma_assist.comparison`。不修改原报告，不启动评测。复用 [TrialMetrics.load](../../evaluation/trial_metrics.py) 的身份核验、Pydantic 的工具与阶段对账和既有读取限额。LangChain 的模型回调只能计量单次调用，无法判断两份历史作答能否配对。这里直接使用归档的工具估值和整轮实测，不重新分词。

- 仅对已解决、确认 Gemma 选中代码且工具计数证明零搜索的独占组计算，否则返回 `incomplete`。从本次已加载历史中选择报告时间严格更早、最近通过的 `standard` 工作台作答，同时间按轮次编号降序。要求请求和轮次均不同，题目、需求、版本、验收基数、报告模型、非空宿主构建及除实验模式外的归档条件相同。无匹配时返回 `no_baseline`。单份快照接口不额外加载历史，无法独立配对。旧模式不附加该字段。
- 对照对象用 `baseline_id` 指明工作台基线。按实际角色、阶段、模型及推理档位的顺序标注 `role_match`，取值为 `same`、`different` 或记录不完整时的 `unknown`。单组观测不证明因果。
- `replaced_tokens` 为基线文件查找、目录及文本搜索的返回估值，搜索兼读取按整次调用归入搜索。两组单独的文件、源码、文档和配置读取分别计入 `baseline_read_tokens` 与 `current_read_tokens`，排除纯 Git 和路径检查。`net_tokens` 为替代量加基线读取再减独占读取。完整轨迹下无相关调用计零。缺轨迹、缺子类、混入无法拆分的类别、缺估值或整数溢出时仅受影响的指标为 `null`。
- `baseline_total` 与 `current_total` 为两轮 Codex 的输入（含缓存）加输出。`savings_rate` 为基线总量减独占总量后除以基线总量，负值表示多用。总量缺失或基线为零时收益率为 `null`。本机 Gemma 用量、工具精简节省量和搜读估值均独立展示，不能叠加抵扣。见[接口回归](../../../tests/test_swe_api.py)。

### 轮次与用量

GP 归档沿用 `/api/swe/history`。轮次号为 `swe-` 加原 `gp-001-*` 或 `gp-002-*` 目录名，
每轮只有同编号的一题，至少有一侧作答。`base` 是 40 位 Git 提交号，`reference` 是参考补丁的
64 位 SHA-256，`materials` 是冻结评测材料清单的 SHA-256。普通 SWE 报告沿用 40 位参考提交，
不附带 `materials` 或 `gp`，保留历史摘要。

GP 每个非空结果均含 `gp`。其中 `model` 表示该侧模型，`assisted` 标记 GP-002 工作台是否启用
空白断言辅助。即使修正条数为零，辅助轮次也单独展示。`phases` 按角色调用顺序记录最多 64 项，
缺测时可为空数组。每行包含角色 `role`、阶段 `phase`、响应数 `responses`、工具数 `tools`、
`elapsed_ms`、`input_tokens`、`output_tokens` 和 `cached_input_tokens`。角色以外的缺测字段为
`null`。直连至多一行，工作台按意图、需求、拆分、开发、返修、测试及审查核验角色。阶段耗时允许小数，
合计与整毫秒全程耗时核对时保留 1 毫秒舍入余量。阶段输入与输出分别核对整题值，缺项不补零。
若同时存在响应分类 `stages`，已知的响应、缓存和工具总数必须一致，两种明细不能相加。

工作台可附 `repair_rounds`、`actions` 和 GP-002 的 [diagnostics](../../evaluation/gp_diagnostics.py)。
工具操作按[白名单](../../evaluation/gp_actions.py)每种至多一行，只接收操作名 `name`、调用数 `calls`、
失败数 `failed` 和耗时 `elapsed_ms`。失败数不超过调用数，调用合计须等于阶段工具总数。
缺少完整记录时省略或传 `null`，空数组表示已确认没有调用。

JP 工作台结果可由服务补入 `gemma_assist`。在原报告和缓存基线核验后，从宿主指定的评测目录按轮次、题号、工作台侧和请求号核对 [TrialMetrics](../../evaluation/trial_metrics.py)。每次至多 128 份、每份 128 KiB。字段缺失表示未能绑定，`mode` 和 `policy` 表示当时配置，`usage: null` 表示没有完整计量。三阶段用量、选中和送达次数只属于该次工作台作答。工具精简净减少量扣除已送达的精简文本及匹配的补读文本，不计入 Codex 实测用量。原始 SWE 报告不得自行提供该字段。见[接口测试](../../../tests/test_swe_api.py)。

每组结果可选 `stages`。缺失或 null 表示没有完整计量。有值时必须是非空数组，按 [响应分类](../../evaluation/README.md#自建-swe-代码评测)每类至多一项。每行包含 `stage`、正整数 `responses`、非负整数 `elapsed_ms`、`input_tokens`、`cached_input_tokens` 和 `output_tokens`。缓存不得超过输入，阶段输入和输出分别与题目总量相等，累计耗时不超过题目耗时。

每侧可选 `tool_counts`。缺失或 `null` 表示工具计数未知，序列化时省略，保留旧报告摘要。提供计数时必须有完整 `stages`。复用 Pydantic 的严格记录和非负安全整数校验，六个字段均必填，不接受额外字段。`total` 是去重后的实际工具调用次数，`search`、`read`、`edit`、`verify`、`other` 分别统计涉及检索、阅读、修改、验证、其他操作的调用次数。同一次调用在每类最多计一次，可以同时计入多类，包括 `other`。任一分类计数不得超过总数，各类之和不得小于总数。全部为零代表已确认没有工具调用。LangChain 回调和模型响应次数不能推算 CLI 工具次数，两者没有固定大小关系。

直连和工作台采用相同的 `tool_trace` 结构。每题每侧可选，缺失或 `null` 表示没有完整明细，序列化时省略。提供明细时须有 `stages` 和 `tool_counts`。除注明可选的字段外，以下各层字段均必填，拒绝额外字段。次数、耗时、大小和用量均为非负安全整数，允许为空的字段用 `null` 表示未知。

- 每组明细按模型调用顺序包含 1 至 64 个 [ToolTurn](swe_api.py)。`role` 与缓存调用角色相同，直连仅允许 `direct`，工作台只允许开发角色、`intent`、`warmup` 或 `unknown`。`warmup` 仅标记公共父会话预热，用量计入全程，无开发角色权限。每次调用的 `responses` 按响应顺序包含 1 至 1024 项，每题每侧最多 2048 次响应和 2048 次工具调用。
- 每次响应记录 `stage`、`elapsed_ms`、`input_tokens`、`cached_input_tokens`、`output_tokens` 和 `tools`。缓存不得超过输入。各阶段的响应次数、耗时和三项 Token 分别与阶段汇总相符。有 `cache_calls` 时逐次核对角色、响应次数、输入与缓存合计，以及首次响应的耗时、输入和缓存。
- `tools` 每次响应含 0 至 256 项。`kind` 限 `commandExecution`、`fileChange`、`mcpToolCall`、`dynamicToolCall`、`webSearch`、`collabAgentToolCall`。`stages` 是上述五类工具中不重复的非空子集。复用[计量分类](../../logger/swe_tools.py)核对响应，空工具列表对应 `final`，涉及多类对应 `mixed`，单类对应本类。按每个工具计一次总数和一次所属各类，核对 `tool_counts`。
- 每个工具新增可选 `subtypes`。新采集时按[子类表](../../logger/swe_tools.py)记录检索、阅读、修改、验证及其他操作的子类。严格校验非空、无重复、仅含白名单值，映射得到的阶段集合必须等于 `stages`。十阶段对比复用完整的响应和工具序列。验证类中 `tests` 对应测试，`lint`、`typecheck`、`diff_check`、`build`、`verify_other` 对应检查。一次响应同时包含测试和检查时，原始阶段可能只有 `verify`，须以子类识别组合验证。不能累加各子类的耗时或返回量推算全程。旧记录缺省或为 `null` 时序列化省略，保留原有摘要。
- 仅命令的 `actions` 可包含最多三个互异的[固定操作标签](../../logger/command_labels.py)，其他工具必须传空数组。`status` 限 `completed`、`failed`、`declined`、`unknown`、`incomplete`。工具的 `elapsed_ms` 与 `timing` 一起提供或一起为空，`reported` 表示协议耗时，`observed` 表示观察到的起止间隔。工具耗时可能重叠，不能累加到响应耗时。
- `output_bytes`、`output_chars` 和 `estimated_tokens` 一起为空或一起提供。UTF-8 字节数为字符数的一至四倍，空文本三项为零，非空文本估算值为正。估算沿用采集端的 LangChain `count_tokens_approximately`，扣除空消息开销，只表示可见返回文本的估算量，不计入模型实际 Token。接口不接收命令原文、参数或工具返回正文。

同源 `GET /api/swe` 读取开发日志目录的 `swe-latest.json`，不接受查询参数或启动评测。未生成时返回 `{"report": null}`，成功时 `report` 为 [SweReport](swe_api.py)，损坏或不可访问时返回 503。报告含任务说明、Git 版本、验收及回归基数、双方状态、通过数、耗时、用量和简短理由。未执行的一侧为 `null`，用量缺失也为 `null`。只有两组测试全部通过才能报告已解决。仅写入可公开给本机页面的脱敏说明，不包含模型原文或测试日志。

每侧可选 `cache_calls` 按调用顺序包含 1 至 64 项 [CacheCall](swe_api.py)。复用 Pydantic 严格校验角色、首响、后续缓存与阶段合计。缺少写入量或字符计数用 `null`，不暴露正文。旧报告可附加同目录 `swe-cache-<摘要>.json`。摘要为原报告 `model_dump_json()` 的 UTF-8 SHA-256。仅在全部缺失时，按题目顺序、直连后工作台、跳过无阶段侧读取调用数组。离线补充须先对齐逐响应记录和各角色事件，禁止按顺序猜测角色。附件限 128 KiB，历史读取优先原报告并共用 16 MiB 上限。损坏附件只记录警告，原报告与成绩不变。

同源只读 `GET /api/swe/history` 返回 `{reports, skipped}`，仅枚举同一日志目录中的最新快照和[已归档](../../evaluation/README.md#自建-swe-代码评测)的 `swe-history-<轮次编号>.json`。按编号去重，同编号优先最新快照，最后按报告创建时间倒序显示。每次最多读取 16 MiB，先读最新快照，其余按归档文件修改时间从新到旧读取。文件损坏、编号不符、超限和不可读取时计入 `skipped`，不删除文件。无记录返回空数组，目录访问失败返回 503。

与公开题库共用[文件检查](../../tools/file_snapshot.py)，报告限 4 MiB。复用 [JSON 重复字段检查](json_body.py)、Pydantic 及接口计时。LangChain 的文档加载、HTML 转换、切分、检索、模型和回调接口及 LangSmith 实验不能验证本机文件身份和两组测试计数，页面读取不调用上述服务。见[接口测试](../../../tests/test_swe_api.py)。

## 公开题库

同源 `GET /api/question-bank` 要求唯一的 `Sec-Fetch-Site: same-origin`，不接受查询参数。它单独读取开发日志目录中的 `langchain-docs-qa.json`，不读评测数据库、不调用模型或外部服务。返回 `name`、`source_url`、UTC 导入时间 `imported_at` 和 `questions`。每题保留 `id`、题面 `question` 和参考答案 `answer`，缺少答案时为 `null`。相同题面按 UUID 区分。所有内容均按不可信文本处理。

[读取器](../../evaluation/question_bank.py)只读不超过 8 MiB 的普通单链接文件，校验文件身份、来源、时间、编号唯一性和字段类型。空列表返回 200，未导入返回 404，读失败或校验不通过返回 503。接口不返回原始错误、额外元数据或本机路径。

在仓库根目录运行 `uv run --locked python -m workbench.evaluation.import_questions` 可首次导入或更新 [LangChain Docs Q&A](https://smith.langchain.com/public/452ccafc-18e1-4314-885b-edd735f17b9d/d)。[导入命令](../../evaluation/import_questions.py)只向固定的 LangSmith 公开端点发起匿名读取，禁用追踪、重定向、环境认证及 Cookie，单次连接和读取超时分别为 5 秒和 15 秒。复用 LangSmith 0.16.12 的 `Client.read_shared_dataset` 和 `Client.list_shared_examples` 分页，核对数据集编号、名称、正数总量和每题归属，校验成功后同目录原子替换快照。失败保留旧版。

LangChain 的 `BaseLoader`、`BaseDocumentTransformer` 和文本切分器面向文档处理，不能保持公开样例与参考答案的身份约束。这里按原样保留题面，无需 HTML 解析、检索、提示词、模型或链回调。导入耗时用标准库 `perf_counter`，HTTP 日志沿用监测中间件。见[离线验证](../../../tests/test_question_bank.py)。

## 质量评测接口

同源 `GET /api/evaluation` 要求唯一的 `Sec-Fetch-Site: same-origin`，不接受参数。由 [evaluation_store.py](../../evaluation/evaluation_store.py) 串行汇总，使用短期 SQLite 连接，在开发日志目录维护 `evaluation.sqlite3`。只更新派生统计，日志、原任务和授权保持不变。日志或数据库不可安全读取时返回 503。浏览器不能指定文件、执行基准或调用模型。

- `requests` 是按请求编号去重的统计快照，包括开始时间、可选开发版本、意图、分派结果、开发首轮结果、退回、耗时、角色及工具计数。每次读取复用 [event_feed.py](event_feed.py) 的文件检查、单行上限和事件白名单，按归档先后读到当前文件的完整行。缺少唯一开始事件的请求不导入，较短片段不能覆盖较长快照。接口返回刷新时间 `refreshed`、跳过的事件数 `skipped`、不完整请求数 `fragments`、仅保留在库中的请求数 `retained`。
- [evaluation.py](../../evaluation/evaluation.py) 只累计链计时和轮次用量。恢复任务按首次开始到结束计时，包含等待。分派完成后，须依次有开发、测试、审查的启动和完成回执，才能记为 `verified`。开发、测试都启动且明确收到缺陷时首轮记为未通过。无法判断时 `first_pass` 为空。最终交付仍由入口核验。相邻同类工具失败只是排查线索。
- `benchmarks` 返回[离线命令](../../evaluation/benchmark.py)写入的最近 12 次运行，含套件、版本、开始时间、耗时和分组通过数。数据库独立于日志轮转，本地历史持续保留。库中不保存请求正文、事件明细、工具参数、测试输出或角色答复。
- `langsmith_runs` 从独立的同名表返回最近 12 次[本地实验](../README.md#langsmith-本地评测)。保留套件、开发版本、SDK 版本、开始时间、总耗时及各场景的分组、名称、预期和实际状态序列、断言和状态得分。只接受预设状态值，缺失的分支不能与预期相符。沿用原有基准表格式，旧服务仍可查询原数据。接口不运行 SDK，也不保存 SDK 原始调用记录。

复用 LangChain `Runnable.with_listeners` 和 `Run.latency` 已生成的事件。锁定版 LangSmith 的 `evaluate(upload_runs=False)` 可运行本地实验，不能直接从已有工作台日志还原退回、配对回执或提供同源统计接口。此处用标准库 SQLite、Pydantic 和现有 pytest 场景补齐这些能力，无需重新运行模型、加载文档或新增依赖。

默认监测服务读取 [原任务快照](../../workflow/task_store.py)，按编号为开发请求附加 `delivery`，仅含首个证据缺口或确认状态、任务版本和可选提交编号、确认时间。缺快照、损坏、记录不完整、待核验和已核验分开展示。自定义日志目录不自动关联本机任务。原任务详情仅增加可空 `delivery_commit`，没有交付写接口。任务库保留完整依据，统计库不复制任务内容。

<a id="原任务人工决策"></a>

## 原任务历史

[研发状态](pilot_status.py)复用[研发图的阶段读取](../../workflow/pilot_state.py)，在同一个只读事务中按任务编号核对阶段、恢复条件和实际接回记录。只输出固定说明和计数。无记录返回空列表，单条无法核实显示待核实。服务不可用返回 503。监测接口不读取图的恢复凭据，也不认领任务。

独测通过、尚未认领审查时，按[页面实测](../../workflow/README.md#验收目标和页面实测)核对当前候选。`recovery` 提示缺证的验收编号、原桌面宿主和补证动作。接口不展示页面读数、产物引用或执行者编号。只在发布后核实的事项不阻塞送审。

只读审查受阻时，沿用 `/api/pilot/status` 的 `recovery` 字段显示[安全说明](../../workflow/pilot_review_detail.py)、关联验收项、缺失证据、建议处理方和下一步。缺覆盖提示原宿主核对场景及重测。业务缺证提示确认退出和已完成验证的原件，须按[原工作流](../../workflow/README.md#按原因核对和补证)逐项核验，监测提示不授权续审，不展示原件引用。已中断的开发只显示同一次开发、独测和候选树匹配的受阻历史，保持中断状态。旧记录有技术码就按原码说明，无原因则显示「历史记录未保存原因，需人工核实」。不读取原始回执或推测原因。

同次审查同时出现失败与缺项或技术阻塞时，按验收编号展示固定分类并提示人工核对，不显示文件路径或审查原文。原宿主已接回补测的直连任务提示重新送验，补测次数不计入缺陷返修。

[契约生成](monitor_contracts.py)从 Pydantic 的校验或序列化 JSON Schema 导出角色设置与研发状态声明。项目锁定工具没有 TypeScript 契约生成器，LangChain 的结构化输出也不负责浏览器声明。仅转换这三份模型使用的类型，新增类型须核对后端和前端运行时校验。

监测页面以原任务状态、阶段和已完成项为准。返回的 `recent_call` 只在原任务仍等待回执、能从同一 [事件窗口](event_feed.py) 核对当前轮启动与角色且五分钟内有实际活动时提供调用编号。该编号仅定位近期调用，执行结果仍待核实。已有回执、停止、取消、缺少起点或日志损坏均清空近期调用线索。`execution_handoff` 按当前原任务记录显示接受、接手和占用退回。

历史列表发送 `Accept: application/vnd.jobpilot.task-history+json` 时，摘要接口在同一次只读快照扫描中附上最近 4000 个原任务的版本、状态和交付确认标记。有任务编号但无可核实快照时显示待核实。纯日志请求沿用事件状态。旧客户端收到原摘要字典。

[任务接口](task_api.py)与事件流同端口。所有请求须由本机页面同源发起，携带浏览器生成的 `Sec-Fetch-Site: same-origin`。接口不接受跨站请求或查询参数。服务仅供可信本机单用户使用，禁止共享端口。

| 路由 | 成功响应 |
| --- | --- |
| `GET /api/pilot/status` | 同源只读返回研发记录，不含令牌、用户正文或角色回执原文 |
| `GET /api/tasks` | 按创建顺序从新到旧返回完整编号的 JSON 数组。空库为 `[]`。按编号与日志历史合并，日志轮转不影响定位 |
| `GET /api/tasks/summaries` | 返回按请求编号索引的原摘要。各读取最近 4000 条请求摘要和任务快照，同编号优先任务摘要。个别损坏快照跳过并记录数量，存储不可用返回 503 |
| `GET /api/tasks/{request_id}` | 返回下表中的 `TaskView`。编号为 32 位小写十六进制字符串 |
| `POST /api/tasks/{request_id}/decisions` | 旧路径返回 410，只提示入口已退役。不会读取任务、变更快照或调度角色 |

| 详情字段 | 含义 |
| --- | --- |
| `request_id`、`revision`、`status`、`phase` | 原编号、整份快照的递增版本、[任务状态](../../workflow/README.md#原任务恢复)及阶段。阶段为 `intent`、`document`、`breakdown`、`task`、`review` 或 `delivery` |
| `question`、`pending_clarification` | 保存时的问题以纯文本显示。已停用补充，`pending_clarification` 固定为 `null` |
| `goal`、`scope`、`acceptance`、`tasks` | 用户核对的目标、范围、验收条件和原编号顺序的任务。每项含 `id`、`title`、`role`、`priority`、`dependsOn`、`acceptance`。未生成时前三项为 `null`、任务为空数组 |
| `summary` | 原意图摘要，缺失时返回 `null`。不以用户输入替代摘要 |
| `receipts` | 按调度顺序列出子任务编号 `task_id`、阶段 `kind`、轮次 `round` 和已保存的回执正文 `message`。首次开发、测试为第 0 轮，修复与重测为第 1 至 3 轮。阶段为 `development`、`test`、`repair` 或 `review`，总审查只关联明确指出缺陷的子任务。监测中断待核实的回执不作为已确认的进度 |
| `defect_batches` | 按退回顺序列出已归档的批次，无则 `[]`。每批仅含独立测试编号 `test_id`（审查为 `null`）、按修复顺序去重的开发项 `target_ids` 和仍待修复的 `pending_ids`。第 4 批仅供人工核对。退回说明沿用同轮对应的 `receipts.message`，不返回缺陷原文、证据或定位 |
| `dispatch` | 项目经理建议。含难度 `difficulty`、风险 `risk`、分工依据 `reason`、建议策略 `strategy` 和分配项 `assignments`。每项按 `task_id` 提供建议推理档位 `effort` 和上下文定位编号 `locations`，0 号任务指只读审查。仅未生成计划时为 `null`，纯测试计划同样须有建议 |
| `dispatch_runs` | 按保存顺序返回角色 `role`、阶段 `phase`、原编号 `task_id`、实际调用模型 `model`、档位 `effort`、修复时是否升级 `escalated`、输入上下文字符数 `context_chars`、完整命中数 `reused_reads` 和有效搜读数 `eligible_reads`。可选明细见下文。需求文档、拆分和审查的任务编号为 `null`。可空指标未知时为 `null`，没有记录时为 `[]` |
| `task_id`、`completed_ids`、`repair_rounds` | 下一项编号或 `null`、已完成编号和全任务修复计数。取消和人工确认不消耗修复次数 |
| `preflight_checks` | 按计划顺序列出需要开工核验的开发项，每项仅含 `task_id` 和 `verified`。仅有可核实的首次开发开工签收时为 `true`。后续调用中断或取消时，仅保留中断前已配对的回执证据。旧计划、未定稿及无核验要求时返回 `[]`。读取不授予执行权限 |
| `stop_reason` | 正常时为 `null`。运行异常或受阻为 `agent_error`，监测中断为 `monitor_interrupted`，无效回执为 `invalid_receipt`，未取得可核实结果（含调用中）为 `unknown_result`，用尽三轮仍有缺陷为 `repair_limit`。开发前已确定缺少开工签收能力为 `preflight_unsupported`，已经执行后仍无法核验开工时序为 `preflight_unverified` |
| `timeline` | 按提交顺序保存的人工操作，每项含 `action`、`expected_revision`、`timestamp` 和 `authorized`。操作记录不授予权限 |
| `actions`、`requires_execution_authorization`、`decision_token` | 兼容历史页面的固定值 `[]`、`false`、`null`。原任务只供核对 |

每条调用可附五组由宿主统计的非负整数，未记录时省略该组。历史任务无需迁移。只展示已保存的统计，不返回验证证据、文件名或工具参数。复用 [DispatchRun](../../workflow/intent/dispatch.py) 和 [工具计量](../../tools/tool_cache.py)，LangChain 回调与链耗时无法区分沙箱批次、缓存回放及验证子步骤。

- `read_stats` 的 `full/partial/cold/changed/uncovered/failed` 互斥，合计等于有效搜读数，完整命中等于 `reused_reads`。`file_reuses/section_reuses/search_reuses/ast_reuses` 可重叠，`manifest_changes` 单独统计。失效原因按[搜读规则](../../tools/README.md)归类。
- `read_quality` 与 `read_stats` 一同提供。`observed` 只计 `read_batch`、`inspect_code`、`search_code` 通过校验的成功返回，包含空结果和缓存回放。须大于零且不超过 `eligible_reads - read_stats.failed`。`truncated` 计截断，`complete` 计非空且未截断，二者合计不超过 `observed`。`repeated` 计同一工具会话内同一项目、工具及归一化查询自第二次成功起的调用数，含同批和跨角色，最多等于 `observed`。仅持久化这四个计数。
- `read_followup` 只在签发了续读编号且计量可用时出现。`confirmed` 为 CLI 原样确认的编号数，不超过 `read_recovery.opened`。`resumed/overlap/same_file/search/other/failed/no_read` 为[签发后首批搜读](../../tools/README.md#截断与续读)的互斥分类，总和等于签发数。同编号成功续读不超过成功续读请求数。旧记录缺测时不填零。只存计数，不写路径、选择器、编号或原文。
- `read_recovery` 是可选的续读统计，只有数字。不存储编号、原文、查询摘要或文件摘要。与 `read_stats` 一同提供。只有失败的续读时可以没有 `read_quality`。
  - `file/batch/search/line` 分别统计成功返回中明确标记为单段过长、批次预算不足、检索过长和单行过长的段数。一个请求可截断多段。`original_chars/returned_chars` 汇总这些段分配预算前与实际展示的字符数，不含分段和省略标签。
  - `body_chars` 汇总成功搜读的正文字符数，含标签，不含 JSON 封装和续读元数据。`repeated_chars` 仅计同一工具会话中归一化查询和正文摘要都相同的后续成功返回，不推断部分重叠。
  - `continuations/continued/retruncated` 分别计续读请求、成功回执、成功但仍截断的次数。失败续读并入 `read_stats.failed`。`continuation_chars` 只计成功续读的正文，`estimated_tokens` 沿用 LangChain `count_tokens_approximately` 逐次估算并扣除空消息开销，不计入实测用量。工具回调不能覆盖缓存重组，链级用量无法分离某一工具引起的推理开销。
  - `opened/closed` 统计角色内发放和成功消费的续读区间数。一次精准续读可把原区间拆为多个新缺口。同批共用编号只计一次。差值只反映未通过续读入口补齐的区间，不能判定证据缺失。见[计数、兼容和快照回归](../../../tests/test_dispatch_monitor.py)。
- `tool_timings` 的 `read_batches` 和 `read_ms` 按只读批次统计。`preflight/lint/typecheck/tests` 分别用 `_calls`、`_ms` 表示执行次数和累计等待毫秒数。未执行的步骤耗时为零。并发时不得以各步相加代替全程墙钟耗时。

任务详情只读取当前可核对的快照格式。快照缺少必需调度记录字段、计划缺少调度建议或回执不合规时返回 503，保留原数据，不转换格式、补写记录或重放角色。

仅详情 GET 对通过摘要和索引核对、缺少版本及 `state.dispatch_runs` 的快照，在 503 附 `X-JobPilot-Snapshot: missing-dispatch-history`。该标记只说明缺项，不能认定其他字段完整。读取失败仅写服务诊断，避免给原任务新增执行失败事件。

事件、`dispatch_runs` 和可核对的 `receipts` 可带同一 `agent_call_id`（32 位小写十六进制）。[任务接口](task_api.py) 复用 [TaskState](../../workflow/intent/task_state.py) 的回执顺序、角色、阶段与任务编号校验，排除规划调用后须完整对应。一次审查退回多项时共用调用编号。旧数据、调用与回执不齐时不强配。LangChain 的运行树不含宿主签收结果，调用编号不参与授权。

批次只取 `TaskState.batches`。独测编号按已通过的测试数在计划的 `test_ids` 中定位。复用 [repair_ids](../../workflow/intent/work_plan.py) 和 [pending_ids](../../workflow/intent/task_state.py) 核实目标及剩余项。LangChain 回调无法判定修复签收，页面无需根据日志或回执正文猜测进度。

调度详情直接复用任务快照中的 [DispatchPlan 和 DispatchRun](../../workflow/intent/dispatch.py)。LangChain 的 `BaseCallbackHandler` 只观察调用生命周期，无法还原已保存的角色分配与工具命中计数。接口仅读取，不额外调用模型、记录日志或增加授权字段。验证见[虚构快照测试](../../../tests/test_dispatch_monitor.py)。

状态码 400 表示带查询参数，403 表示同源核对失败，404 表示编号不存在或路径不合法，410 表示入口已退役，503 表示存储或快照无法核实。有效任务路由的错误使用 JSON 字段 `detail`。摘要与子任务回执仅供本机同源页面阅读，禁止写入浏览器持久存储、日志或导出。接口复用任务库摘要核对、Pydantic 快照和[调度回执顺序](../../workflow/intent/task_state.py)，按原编号和轮次显示。验证见[历史接口测试](../../../tests/test_task_decisions.py)和[关联修复回归](../../../tests/test_repair_monitor.py)。

## 事件接口

原生计量沿用[开发日志白名单](../../logger/README.md)。开发与独测通过 `native_round`、`native_revision` 区分返修和同轮补测。独测再由 `native_attempt` 区分初测与续测。旧记录不回填序号。新序号须符合角色、范围并成组提供。非法归属按现有契约判缺或跳过无效行，缺工具次数不补零。额外字段不透传。快照和增量复用同一个 `MonitorEvent` 校验，见[事件回归](../../../tests/test_monitor_meter.py)。

- `GET /api/events` 返回 JSON 快照。事件按日志写入顺序从旧到新排列。
- `GET /api/stream` 使用 [FastAPI 的 SSE 支持](https://fastapi.tiangolo.com/tutorial/server-sent-events/)发送事件、维持心跳并在断开时取消任务。每次连接和重连先发 `snapshot`，随后每秒检查增量。遇到 `snapshot` 替换整个窗口，遇到 `append` 追加并保留最近 4000 条。轮转、截断、归档变化、遗漏多个版本或需要校正丢弃行数时重新发送快照。

两种消息的数据结构一致。

| 字段 | 含义 |
| --- | --- |
| `events` | 通过校验的事件数组，缺失的可选字段不发送 |
| `workflows` | 可选。按完整请求编号返回本批最新的[开发流程](#开发流程)。没有进度事件时省略 |
| `skipped` | 快照中为窗口内丢弃的完整行数，增量中为本批丢弃行数 |
| `truncated` | 已达到行数或读取字节上限，可能缺少较早事件 |
| `source` | `ready` 有可用事件，`empty` 没有可用事件，`unavailable` 读取失败或遇到链接 |

快照和增量共用同一份可选字段契约。缺少摘要或工具名时不从文案推断。请求摘要复用日志写入端的[固定词表与句式](../../logger/event_labels.py)。仅含主题列表的摘要、自由文本、放错事件的标签或与类型不匹配的工具名均使整行计入 `skipped`。

| 事件 | 字段与含义 |
| --- | --- |
| `request.started` | `entry` 仅接受 `chat` 和 `manual`，与文件读取状态 `source` 分开。`request_summary` 是固定词表生成的脱敏摘要。原话、历史消息及分类模型的 `summary` 不进入接口 |
| `request.tracking.failed`、`request.failed` | 分别表示请求编号或日志核对失败、开发入口处理异常。只展示固定说明，日志文件不可写时需查看入口回执 |
| `request.paused`、`request.resumed` | 等待用户确认和继续执行，沿用原请求编号。只读事件接口不接收答复，也不返回[任务库](../../workflow/README.md#原任务恢复)中的问题、文档或回执正文 |
| `intent.matched` | `intent` 给出识别结果，每个 `role` 代表一个候选角色 |
| `agent.started` | `role` 代表实际开始处理的角色。仅出现创建或复用事件的角色不计入调用 |
| `request.workflow` | [自动开发流程](../../workflow/intent/README.md#自动开发流程)已有进度变化。统计字段仅用于生成独立的 `workflows`，不进入导出的事件 |
| `agent.plan.failed` | 需求文档或任务计划的校验失败。`message` 可附带首项校验阶段、字段位置（下标从 0 开始）和类别，API 不另发 `plan_issue` |
| `execution.invalid`、`agent.review.invalid` | 角色执行或只读审查的回执校验失败。可选日志字段 `receipt_issue` 按白名单验证后加入 `message`，API 无需新增独立字段。历史记录沿用通用提示。监测日志可展示该诊断，错误案例的采集归档沿用原字段 |
| `agent.review.manifest`、`agent.review.diff`、`agent.review.added`、`agent.review.stale`、`agent.review.unavailable` | 审查覆盖核对时依次表示清单不足、差异不足、缺少新增文件全文、版本变化、无法复核。仅显示固定原因，终态仍由工作流判定 |
| `agent.plan.blocked`、`agent.review.blocked`、`agent.review.failed` | 分别表示需求受阻、缺少审查条件或审查执行失败，按返回结果停止流程 |
| `agent.defects`、`agent.repair.limit` | 独立测试或审查明确报告代码缺陷、三轮修复用尽后暂停。均仅给出固定说明，缺陷内容保留在原任务库 |
| `agent.defects.repeated`、`agent.repair.completed` | 本批存在同一开发项的问题描述重复、本轮修复回执收齐。均只返回固定说明，不表示已经复测通过 |
| `execution.silent` | 授权执行仍在观察，`role` 标识角色，`elapsed_ms` 为本段静默时长。可在事件日志筛选 WARNING |
| `stream.failed` | 授权执行的输入或事件通道中断。与跳过单条坏事件的 `stream.warning` 分开显示 |
| `retrieval.code_selected`、`retrieval.code_empty`、`retrieval.code_failed` | 本机代码定位选中、空选或失败，保留耗时，不显示候选与任务正文 |
| `retrieval.no_match` | 工作台预检索未给出位置，提示角色补查，沿用固定文案和耗时 |
| `retrieval.batch`、`retrieval.reused` | 分别显示只读批次及复用命中的固定消息，不增加工具调用数 |
| `retrieval.planned` | 标记宿主为测试或审查执行了一次首批变动读取。该批已计入只读耗时，独立于模型发起的调用，不证明模型看过或确认过材料 |
| `tool.started`、`tool.completed`、`tool.failed`、`tool.unconfirmed` | `tool` 是工具类型，`tool_name` 是可核实的程序名或工具名，例如 `git`、`read_file`。按事件区分开始、完成、失败、结果未确认，保留可用的 `item_id`、`exit_code` 和 `file_count` |
| 上述四类工具事件中的 `command_execution` | 可选的 `tool_action` 按[操作词表](../../logger/command_labels.py)校验。接受 1 至 3 个不重复的标签，用「、」分隔。首个程序须与 `tool_name` 一致。例如 `git` 对应「git status、rg」 |
| `tool.failed` | `failure_reason` 只接受[预设原因](../../logger/event_labels.py)。没有足够证据时为「原因未识别」。旧记录可能缺失该字段，接口不会根据退出码推断。错误原因和操作标签含自由文本或归属错误时，整行计入 `skipped` |
| `material.read/diff/test/handoff` | 仅 `status=failed` 可携带[选材失败原因](../../logger/event_labels.py)。沿用 `failure_reason` 和原有消息展示，读写均按事件与状态校验。缺失时不推测原因 |

## 开发流程

[EventBatch](monitor_events.py) 对快照和增量使用同一契约。复用已有 `EventFeed`、FastAPI SSE 和请求编号，按日志顺序取每个请求的最后一份完整进度。每项包含 `request_id`、`stages`，以及可选的 `document`、`tasks`。每个阶段有 `stage`、`status` 和可选的固定说明 `summary`。任务按调度顺序排列，保留原 `id`、`dependsOn`、`role`、`priority`、`status` 和脱敏的 `title`、`acceptance`。具体字段见[前端契约](../frontend/src/README.md#流程数据契约)。

读取时复用[流程统计校验](../../logger/workflow_progress.py)，拒绝自由文本、额外字段、伪造编号、重复阶段和错误的依赖顺序。仅用外层事件的有效编号关联，坏行计入 `skipped`。文档和任务文本仅展示受限词表摘要，不能据此恢复原文或核验实际改动。没有可用进度时保留原事件接口。每项执行完成只表示已核对角色回执，交付须另由入口核验。

## 文件读取

`event_feed.py` 为所有连接共用一个带锁的事件窗口。只读普通单链接文件 `llm.jsonl` 及 `llm.jsonl.YYYY-MM-DD`。首次读取或重建窗口时最多从尾部读取 8 MiB、4000 个完整行。超过 64 KiB 的单行、格式损坏或未通过校验的完整行计入 `skipped`。末尾缺少换行符的记录待写完后再读取。

文件未变化时只检查元数据。追加时从上次完整行结束处继续读取，并核对前面最多 128 字节以识别常见的清空重写。该策略用于按行追加的日志，不保证发现保留文件元数据或保留相同末尾片段的任意原地改写。每轮读取后关闭文件，便于 Windows 下轮转。

[离线测试](../../../tests/test_monitor_api.py)使用临时日志和进程内 ASGI 客户端验证接口、增量、失效恢复与隔离规则。

开发回执的 trigger_kind 区分调用前检索和中途故障。遇错回执计入查询与关联数量，仅以同一角色调用前的唯一回执确定任务分组。保留旧回执的时间与来源缺失语义。
