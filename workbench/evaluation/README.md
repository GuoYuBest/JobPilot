# 评测系统

[read_issue_history](issue_store.py)只读返回逐条校验的复盘、筛选决定与跳过数量，供[错误案例库](../monitor/backend/case_history.py)与既有代码评测报告及日志合并。统计通用训练集来源时，已忽略的复盘连同同请求日志一并排除，筛选变化会使旧下载失效。无需重跑评测，题面、参考答案与复盘原文不进入案例或日常样本。

## 工作台评测回归

[SWE 判分](../../tests/test_swe_eval.py)、[只读接口](../../tests/test_swe_api.py)、[临时会话](../../tests/test_swe_driver.py)和[分阶段计量](../../tests/test_swe_usage.py)使用模拟数据。运行 `uv run --locked pytest tests -k swe`。

[精简保留率](../../tests/test_material_selection.py)、[工具签收](../../tests/test_capture_receipts.py)、[重读率与净量](../../tests/test_material_usage.py)和[只读归档](../../tests/test_swe_issues.py)用虚构材料、模拟模型和临时目录验证。运行 `uv run --locked pytest tests/test_material_selection.py tests/test_capture_receipts.py tests/test_material_usage.py tests/test_swe_issues.py`。

[JP 评测问题采集](../../tests/test_swe_issues.py)、[事件时间线](../../tests/test_issue_timeline.py)与[筛选及去重](../../tests/test_issue_store.py)仅使用模拟来源和独立临时库。运行 `uv run --locked pytest tests -k "swe_issues or issue_store or issue_timeline"`。

`JOBPILOT_CACHE_PROBE=1` 启用[CLI 回环](../../tests/test_swe_cache.py)。`-k matched_fork_warmup` 复用模拟端，同配置核对冷组中断提示与热组确认问答，不测真实收益。

[GP-002](#gp-002-工作台评测) 用 `uv run --locked pytest tests -k "test_gp_"` 离线验证[副本](../../tests/test_gp_workspace.py)、[边界](../../tests/test_gp_boundaries.py)、[独立测试与返修](../../tests/test_gp_agent.py)、[报告](../../tests/test_gp_report.py)、[开销](../../tests/test_gp_cost.py)、[工具](../../tests/test_gp_actions.py)和[归档](../../tests/test_gp_archive.py)。模拟回执不能证明模型通过。

JP 工作台评测在新回执写入和成绩发布后自动收集[复盘线索](#jp-评测问题样本库)。用临时库检查带失败、修复、缺陷和多次重读的作答。待判补丁不得计为失败，补判后中间失败仍在，重复补录不增加样本或重置人工标记。非评测或身份冲突拒绝，缺失证据可见，采集故障不改变原始成绩和异常。补录不调用模型、不执行测试、不写日常样本库或训练文件。

[精简计量](#精简后重读率与-token-净收益)用标注样例检查关键行遗漏、重复和保护场景。无可测事实时显示未知。模拟 CLI 签收后，同一份重读两次只计一份、扣两次完整开销。不同角色调用不能串联，内容变化不计重读。无签收或旧记录无关联时不报重读百分比，缺失证据不得伪造零开销。归档可独立读取，只读复盘不改原数据、不调用模型。

## JP 评测问题样本库

G/H 选材失败沿用监测事件的 `failure_reason` 写入时间线的 `reason`，与工具失败分开。没有细分证据的旧记录保留空值。此路径不读取日常样本库。

工作台 JP-001～005 默认启用独立复盘。[命令入口](swe_eval.py)在 `run --arm platform` 的新作答回执落盘后收集，异常退出时也检查本次已写出的回执。`grade` 成功发布后按原请求补齐成绩。不采集直连、GP 或日常任务。准备、查看历史和离线比较不写库。未取得可核实的评测请求时不会生成替代编号。采集失败在终端单独提示，不改变原作答和评分。

本机位置为 `~/.jobpilot/evaluation-issues/<工作区摘要>/issues.sqlite3`。按轮次、题号及请求去重，每个请求一条[时间线](issue_timeline.py)。完全正常且无复盘线索的请求不新建记录。保留工具失败、后续修改与验证、审查或测试缺陷、修复说明、回执异常，以及精简后同参数重读原文等事件。重读仅代表复盘线索，工具完成也不能替代最终验收。角色的缺陷、证据和失败说明按快照原文在本机明文保存，属于待核实资料。库中不复制完整提示词、工具参数或返回正文、补丁、隐藏测试和参考答案。与[日常采集](../capture/README.md)和训练目录隔离，筛选标记没有训练、导出或再次执行权限。

在项目根目录用以下命令操作。补录只读已有证据，替换示例中的轮次和请求编号。`list` 可加 `--case JP-002` 或 `--decision pending`。人工标记可选 `pending` 待看、`keep` 保留复盘或 `dismiss` 忽略。重复补录和补判保留标记。

```powershell
uv run --locked python -m workbench.evaluation.swe_issues list
uv run --locked python -m workbench.evaluation.swe_issues sync swe-demo --case JP-002
uv run --locked python -m workbench.evaluation.swe_issues show <请求编号>
uv run --locked python -m workbench.evaluation.swe_issues mark <请求编号> keep
```

[收集入口](swe_issues.py)复用 [SWE 归档校验](swe_archive.py)、[TrialMetrics.load](trial_metrics.py)、[read_task_snapshot](../workflow/task_store.py) 和 [iter_history](../monitor/backend/event_feed.py)。必须匹配冻结题面、评测标记、回执、版本和请求身份。未判补丁显示 `pending`，以已发布报告为准。来源冲突拒绝写入。日志缺失或损坏时标出缺口，补录命令返回非零，不能据此断定没有失败。待来源恢复后可重复补录，不会用残缺记录清空已有证据。

[复盘存储](issue_store.py)复用 [get_evaluation_path](evaluation_store.py)、SQLite 事务与 Pydantic 校验。LangChain 文档、切分、检索及模型回调接口不能核对跨角色的任务身份、补判和人工标记。离线回归见[入口](../../tests/test_swe_issues.py)、[事件](../../tests/test_issue_timeline.py)及[存储](../../tests/test_issue_store.py)。

## 精简后重读率与 Token 净收益

在项目根目录运行 `uv run --locked python -m workbench.evaluation.swe_issues metrics swe-demo`，可指定多个轮次或追加 `--case JP-001`。命令只读已核实的工作台作答，包含未进复盘库的正常作答。重复请求拒绝汇总，不回写历史文件、复盘库或训练集。

- [归档入口](swe_trial.py)在实际策略下为启用标准工具和 Gemma 代码辅助的普通或独占新作答写入 `metrics.json` 的 `material_usage`。只统计 G 的源码与 Git 差异。复用 [事件校验](trial_metrics.py) 和 [签收关联](../logger/README.md)。无归档计量时只读查询原日志。续答、缺失起止、版本不符、事件断裂或关联冲突时标为未知，列出计量覆盖数。旧日志只有在出现重读、具备完整签收编号，或版本已核实支持记录重读时才计量。已核实的旧构建为 `c496a19`（`36ddd80684d6d436`）和 `c825f17`（`6e31bf3352d1c4d0`），以 [development_build_id](../workflow/entry.py) 比对。
- [重读率](material_usage.py)为至少重读一次的精简签收份数除以全部精简签收份数。按同一请求内的角色调用编号和首次签收的工具序号去重。没有精简签收或旧日志缺少关联编号时不报百分比。相同 Token 数不能用来推断是同一份。
- Token 净收益等于首次原件估值减去精简版估值，再扣掉每次同参同文完整重读的估值。正数表示少发，负数表示多发。复用 LangChain 的近似计量，模型回调无法证实 CLI 签收。该值仅描述工具文本量，不代表整题用量、费用或关闭精简的效果。重读不能判定遗漏，JP 缺少独立标注时保留率未知。

## 材料压缩专项

[合成样本](material_eval.py)和[可信会话](history_eval.py)合计 9 项。运行 `uv run --locked python -m workbench.evaluation.material_eval --execute` 仅调用已配置的本机 Gemma，在 `output/tests/materials-*/README.md` 留存脱敏结果。没有执行真实工具、启动 Codex 或重跑 JP-001。

- `fact_retention` 单列源码 5 条、差异 7 条人工指定的关键行及合计。按实际取得缩短版的关键行总数加权，报告命中数、覆盖样例和覆盖行数。须恰有一次相应模型调用成功并得到可解析的缩短版。保护、调用失败、无法解码及未缩短的样例不参与分母，遗漏关键行的缩短版照常计分，无有效样例时保留率未知。文件头、区块头及截断标记另作格式检查。复用标准库 Counter 对比完整行和出现次数，文档切分、检索或相似度不能验证逐行保留。该指标只反映合成样例。
- 补读、Git 差异、测试目标和角色交接各一正一反。正例须实际调用一次、缩短且保留指定关键行、变动、可逆目标及约束。保护例须零调用、逐字不变。
- 历史题在独立进程和临时目录用虚构会话生成摘要，检查四个关键词、来源、当前任务和完整 XML 估算量。关键词命中无法排除语义反转。历史估算 Token 和其他题的字符数分开报告。
- 这是功能回归样本，未用于训练。另有 [P0 上下文压缩](p0-questions.json) 20 题考摘要内容，[P1 日志分析](p1-questions.json) 20 题考分类，均未验证真实角色交付。与下方 180 项独立计分。

## Gemma 辅助题库

[辅助题库入口](assist_bank.py)按 Codex 工作台的辅助环节编排 180 个评分项，包含 168 条不同题面。诊断卷 160 项，留出卷 20 项。只考检索、选材与证据交接，编程、测试执行、审查结论仍由工作台相应角色负责。

在仓库根目录运行 `uv run --locked python -m workbench.evaluation.assist_bank` 可离线核验全库。此命令不运行模型、不写报告。判分端用 `load_cases("diagnostic")` 或 `load_cases("holdout")` 读取单卷。字典键是新编号，值保留原生题号与标注。

[Gemma 评测](http://127.0.0.1:8765/#gemma)的「辅助测试集对比」按[只读归档契约](../monitor/backend/assist_report.py)展示已完成的单卷。选择轮次后，按组查看通用指标、专项指标和成本。下方独立的原选材卷与普通检索沿用各自编号，不能和六组累计相加。页面不启动评测，现有单套评测命令也不会自动生成合卷。

合卷时按题库与源码快照核对各项来源，复用同批原选材结果须用同一份文件指纹和各自的题库摘要分别核验快照，再按原题号映射。诊断卷的 6 组三角色任务共用 6 次定位流程，按 18 项评分，同次调用耗时和用量只计一次。主定义完全正确、关联入围、角色选中、关键行保留逐层统计。检索题需满足题面规定的歧义或直接关联要求，搜索精简题需精确选择并满足回执缩减条件。模型异常回退计入失败次数，不能归为主动空选。

| 组别 | 诊断 / 留出 | 新编号与题源 | 核对内容 |
| --- | --- | --- | --- |
| A 需求语义检索 | 30 / 0 | 01–07 为[原检索](retrieval-cases.json) B01–06、B08，08–26 为[语义题](assist-queries.json) T01–19，27–30 为原 N01–04 | 业务问法与中英混合检索看 Recall@5 和 MRR。末四题在工作台范围内应为空，单算正确拒选率 |
| B 代码精准定位 | 30 / 10 | 01–12 为原检索 P01、S01–05、H01–04、A01–02，13–40 为[原选材](evidence-cases.json) A、D、F 组 | 对主定义集合核算精确率、召回率、F1 和完全正确率。同名保留歧义，长定义关键行另判 |
| C 搜索结果精简 | 30 / 0 | [长搜索题](assist-search.json) 01–30，两种工具各 15 项 | 按必选文件集合与实际保留的命中行判定，核对省略坐标和独立点名段。文本缩短不等于实际 Token 收益 |
| D 关联代码选取 | 26 / 4 | 01–06 为检索 R 组（01、03 用合卷修订），07–18 为原选材 B 组，19–30 为[新增关联](assist-roles.json) B13–24 | 调用方与测试分别核对。选材题先查必要关联是否入围，再看角色命中与关键行 |
| E 多角色选材 | 26 / 4 | 01–12 为原选材 C 组，13–30 为[角色对照](assist-roles.json) C13–30 | 新增 6 个需求各给 3 个角色，同题共用候选，各角色有独立的关联目标与关键行。评测时同一需求可共享一次角色选择，调用量不按角色重复计 |
| F 交接补全 | 18 / 2 | 01–08 为原选材 E 组，09–20 为[新增交接](assist-handoff.json) | 固定候选中核对补选集合，覆盖单选、双选、已有证据足够和目标缺失。末四题应空选，模型异常不能计为正确空选 |

合卷沿用旧检索 29 道题面。D01、D03 在[合卷题源](assist-queries.json)中改标实际调用的内层路由，保持旧卷字节与排名回读不变。两份题源都由 [validate_cases](retrieval_eval.py) 核对符号和调用关系，复用同源接口的重复键检查，避免同名字段在验证前互相覆盖。D22 明确先定位函数再核实返回类型。D08 的配置按字段分行，完整的布尔声明可安全摘录，不用脱敏行或提示代替答案。E03、E04 仍以断言和版本条件的完整源码行为准。修订后须重建同卷同快照基线，不能直接用旧轮次的成绩衡量选择器收益。

P03 改写为去掉路径的 T01，P02、B07 与留出题命中相同符号，不纳入新卷。原选材 60 题按[固定分卷](evidence_report.py)全部复用，旧题与新增题之间也检查诊断和留出标注文件隔离。留出题只用于优化后复验，未覆盖 A、C，不能据此判断这两组的泛化效果。题库随代码可读，分卷不保证保密。

题号、评分理由、角色判据、关键行、已知位置与参考答案只供判分。检索使用原问题，选材和交接使用任务与宿主核准的候选卡，长搜索使用任务与 `selection(sources).cards`。原检索使用 [validate_cases](retrieval_eval.py)，原选材和新增关联复用 [EvidenceCase](evidence_eval.py)、[角色候选](../context/role_evidence.py)与[证据卡](../context/code_map.py)。F 组只检查给定候选中的选择，未覆盖动态授权。记录时分开统计静态跳过、模型失败、候选缺失、错选与宿主摘录缺行。

[长搜索构造](assist_search.py)复用[源码工具](../tools/source_tools.py)的字面搜索、邻行和分段格式，以及[筛选器](../tools/search_selection.py)的解析和呈现。复用 Pydantic 校验题型，按受信清单读取公开 Python 快照。LangChain 通用文档加载、切分和检索接口不提供项目的符号关系、授权清单、行号回执及分卷隔离。建题不涉及 HTML、模型提示、调用回调或计时。见[离线回归](../tests/test_assist_bank.py)。

## Gemma 选材专项

[60 道源码题](evidence-cases.json)覆盖主定义、关联代码、角色选材、长定义截取、交接补选和干扰排除。[固定编号](evidence_report.py)分为诊断 40 题和保留 20 题，主定义、关联与交接标注按文件隔离。保留题用于优化后复验，不用作调参样本。题库随仓库可读，只保证分卷留出，不保证对开发者保密。

在项目根目录执行 `uv run --locked python -m workbench.evaluation.evidence_eval` 仅校验全库及当前受信 Python 快照，默认选择诊断卷，`--holdout` 选择保留卷。仅获对应卷真实评测授权后加 `--execute`，使用本机 BGE 与配置的 Gemma，不启动 Codex。完整结果从临时目录一次发布到 `output/tests/evidence-<编号>/report.json`，中断只保留临时进度，不自动补跑。比较时核对卷别、题库与源码摘要、模型、提交及工作区状态。

[专项入口](evidence_eval.py)复用 JP-001 的文件内双路排序、主定义单选、按角色补选和实际摘录函数。模型只接收题面和候选卡。除 E 组外须精确选中主定义，B/C 还须选中指定关联，最终在指定角色的对应定义下保留完整带行号的关键行。摘要、静态提示、其他角色命中均不计。E 组单独在预设合法候选中调用交接补选，须恰选目标，不覆盖动态权限或后续执行。

新报告为每道非 E 题保存 `ranking`。候选数 `pool_size` 为空池 0 或 2 至 8，主定义选择数 `selected` 为 0 至 3。复用 [matching_ranks](retrieval_eval.py) 按首次排序和模型原始选择顺序分别记录唯一目标的 `initial_rank` 和 `hit_rank`，从 1 起算，0 表示该列表中未命中。目标未入池时不选，主定义调用失败时没有有效选择，均保留原失分原因。多选含目标记命中，精确选择仍判错。LangChain 检索与调用回调不掌握题目标注和判分阶段，名次在判分端计算，不追加查询或模型调用，不保存候选、答案和回复原文。复用 Pydantic 核对计数、名次与判分阶段，拒绝部分缺失、显式空值和 E 组名次。旧卷整卷缺少名次时原样读取，不补零。

[工作台报告](http://127.0.0.1:8765/#gemma)按首个失分步骤归类。整题通过率以全卷为分母，各环节仅统计到达该环节的题，空池单列，F 组干扰排除只看主定义选择。计量只累计实际回传的 Gemma 用量。与原有 32 道检索题分开，不能据此判断真实 Codex 最终输入、整题验收或节省的 Token。

## JP 评测的 RAG 辅助

需要观察错误再利用时，经授权的新 JP 工作台作答可同时指定 `--rag --rag-learning`。它单独冻结[已激活的通用方法](../knowledge/README.md#从错误自动提炼)，只对公开任务及工具适用的流程检索，不检索历史答案、题号、修复内容或任意复盘文本。来源不可核实、采集关闭或无可用经验时在创建作答目录前停止。学习轮次在原回执和发布结果中带 `rag_learning: true`，`conditions.rag_methods` 记录冻结编号，摘要覆盖方法、模板和排序版本。原有四条冻结经验不变。学习轮次不参与常规对比，计量缺失也保留实验标记。

前后对照使用同起点、同模型、同策略的独立新轮次，基线不传 RAG 开关。先核回执和补丁可信性再判分。比较同一角色的同类工具失败、送达、明确采纳及整题验收。缺失事件或中途停止不能算避免复发。一次对照不足以证明稳定收益。

新 JP 工作台作答可在已授权的 `run --arm platform --runtime-policy` 参数中显式加 `--rag`，兼容 `--gemma-only`。JP-001 沿用独占定位限制。默认关闭，不支持直连、分叉、续答、GP 或非 Codex 主模型。归档、验收和查看报告不触发检索。只检索[固定经验](../knowledge/README.md#代码评测隔离)，不接入日常知识库或提供代码定位。该开关本身不授予执行权限。

[单次作答](swe_trial.py)在获准的开发和返修调用中分别计量。沿用 [metrics.json](trial_metrics.py)，`conditions.rag` 为冻结版本摘要或 `off`，老记录缺省表示未知。比较基线须同条件。附加统计按摘要核对轮次、题号、组别、请求、构建、起点与参考版本、策略和记录，逐项核对角色调用编号、阶段和顺序。未确认的送达不计入估算，验收通过不证明经验有效。独立核验见[离线回归](../../tests/test_swe_rag.py)。

## JP-001 独占定位实验

JP-002～005 也支持同一独占入口。仅接收[冻结题面](swe_dataset.py)与对应起点。JP-002 新建文件时先核实目标尚不存在，在同包的 `quiz_api.py` 中定位已有逻辑，参考文件无修改权限。JP-003 按文件分别定位，JP-004 排除明确不修改的目标，JP-005 核对同文件多个点名定义。任一文件没有可用主证据时停止。逐题归档用量，仅 JP-001 返回历史对照。见[范围回归](../../tests/test_swe_targets.py)。

[Gemma 选择](../../tests/test_gemma_selection.py)、[角色输入](../../tests/test_role_evidence.py)和[工具权限](../../tests/test_evidence_gate.py)使用模拟模型验证，不启动真实 SWE 作答。

沿用请求监测和取消检查，在 BGE、各次 Gemma 调用之间及交付选择结果前核对。监测中断或取消立即停止。核验变更时 Git 超时、不可用及内部故障须中止当前批次，不能作为普通拒绝继续补读。

按[项目规则](../../AGENTS.md)，获准进行 JP-001 整题验证时，只跑 Gemma 独占组。除非用户明确要求其他组，否则不跑默认组或直连组。缺少同版默认组时也不补跑。优先比较历次独占组的隐藏验收通过率、Token 用量、耗时和补读次数。引用已有默认组时标明轮次、版本和条件差异，不将跨版本差额当作本次改动的收益。

每次使用新轮次，按下方[整题示例](#自建-swe-代码评测)显式传入 `--runtime-policy --gemma-only`。该执行约定不改变命令行默认值或日常配置。须使用 Codex、标准工具和 `gemma_code`，并勾选 B、D、E、F。缺失时在启动前拒绝，不会替用户打开选项。实际策略评测的配置摘要包含生效的九项选择。独占组不支持直连、分叉、预热或续答。失败停止，不自动重试或改由 Codex 搜索。

与普通实际策略的区别是，宿主用原题中已核准的需求段做两路召回，Gemma 先定位主定义。有额外候选时再按角色选择零至三个补充位置，主定义自动提供且不可重复选择。完整题面仍传给角色。规划、开发、测试、审查按角色收到当前代码，规划拆分不重复附送。Codex 仅能按[补读权限](../tools/README.md#独占定位的补读范围)核实缺口。测试验证、原生补丁、独立审查和隐藏验收要求保持不变。

在上述新作答的 `run` 命令追加 `--force-gemma` 须勾选 A–I 全部九项。宿主在 B 前强制执行一次 A，复用[代码检索词提取](../models/query_features.py)和既有计量，仅在核准的同文件候选中重排。空词保持顺序，调用失败停止。D/E 共用一次选材，F 需要待补交接，G/H 只处理可精简的真实材料。独占组禁止主动搜索，单轮新题没有可信历史，因此 C 和 I 没有输入。按实际事件计数。该开关仅在本次[请求作用域](../tools/evidence_scope.py)内有效，[运行条件](trial_metrics.py)另记 `force_gemma=true`，不与普通独占组混作同条件。

跨角色复用[已核实交接](../context/README.md)。首个合规缺口可再补选一次，最多八个符号卡，使用原需求、`select_candidates` 和现有 `locate` 计量。空数组不增加权限，不重试。快照变化、监测或模型异常停止，后续新缺口不自动再问。实际成本按最多两次初选和一次交接补选合计。

核对 `metrics.json` 的 `conditions.mode=gemma_only`、`gemma_usage`、按角色的 `evidence_denials` 和 `read_requests`。拒绝只计补读入口的首个校验原因，含宿主预读，不与模型工具失败相加。旧报告缺项不补零。离线对比保留同条件检查，不同模式分别汇总。实测需同时核对验收、零搜索、补读与续读、总调用、缓存与未缓存输入、输出、Gemma 用量及总耗时，保留失败成本。离线模拟无法证明节省。

## 按角色核对搜索与读取

[离线对比](swe_compare.py)在每组已判轮次下给出三种计数。用 `uv run --locked python -m workbench.evaluation.swe_compare --case JP-001 --group before swe-old --group after swe-new`，将示例轮次换成实际编号。

- `tool_trace` 按模型实际发起的工具事件计。读取含 Git。搜索和读取可以重叠，读取失败、协议拒绝和状态未知分列。一次响应可含多次工具调用。
- `runs[].read_recovery` 沿用宿主成功搜读和续读统计，含宿主预读。截断段数、未补齐区间数和工具调用次数不可相加。
- 新工作台评测的 [metrics.json](trial_metrics.py) 另存 [read_requests](../tools/README.md#swe-搜读统计)。按角色列出请求方式、资料类别、空结果、截断及首个错误码。整批失败只计一次，不能从 `invalid_arguments` 推断某种权限限制。未产生对应记录、续答、旧轮次和未开标准工具时缺省，不补零。历史报告仍可单独还原前两组数据。
- JP-001 实际策略的普通组及 JP-001～005 独占组使用标准工具时，`source_coverage` 按角色汇总。每次调用的首轮源码片段按定义计入 `initial`，其中 `full`、`partial`、`coordinate` 分别表示完整、部分、仅坐标。只计通过最终装配的源码材料，未单独统计变动预读。某角色没有可核对的首轮源码时省略该角色，有源码但未请求补读时 `requests` 为空表。
- `requests` 按同次调用中模型显式请求的读取项计。限定名精确命中，或行段只与一个定义相交且完全落在其内时，归到该定义的首轮展示状态。同文件整读、跨边界或多定义交叠记为 `overlap`，文件或行段不相交记为 `outside`。失败或空回执、续读编号和无法确定的选择器记为 `unknown`。截断仍按请求范围比对。补丁后也只对照初始坐标，计数不能证明版本一致、正文重复、缺口已补齐或模型确实读过。

复用原始角色轨迹和归档身份校验。LangChain 的用量回调无法从总 Token 还原按角色的批量请求。核验见[新旧归档对比](../../tests/test_swe_compare.py)及[真实入口模拟](../../tests/test_swe_eval.py)。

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

同名题沿用主定义集合计分。有[优先核实建议](../retrieval/README.md#同名定义的核实顺序)时只计入一个主定义，备选坐标仍在报告的 `matches` 中。主定义完全正确不代表歧义已消除或补查量减少。要求列出全部同名定义的 A 组仍须保留所有主定义。

2026-12-19 修订后仍为 32 题，预期主定义由 30 个增至 31 个。H03 明确考察文本检索的公开入口，区分符号分派和内部遍历。A01 更正两处入口的说明，A02 补入补读签收方法。判分前沿用索引的测试路径判定，检查 A 组标注覆盖所有同名生产定义。若新定义引起不一致，须先核对题库。旧轮成绩保留，不跨题库计算提升。见[标注回归](../tests/test_retrieval_eval.py)。

[运行脚本](retrieval_eval.py)复用现有代码评测的 [Search](code_cases.py)、[计分汇总](code_eval.py)、[文件快照](../tools/file_snapshot.py)和 [AST 符号解析](../retrieval/code_index.py)。旧题库预设有限候选，无法验证完整范围的候选召回。LangChain 的检索接口也不验证 Python 调用关系，因此在评分端额外校验主定义、调用表达式和测试引用。运行前发现符号或关系失效即停止。分组 N 的范围和题意随模块迁移人工复核。

### Codex 直连检索

仅在明确获准调用两个模型后，使用 `uv run --locked python -m workbench.evaluation.retrieval_eval --gemma --codex`。该命令按顺序完成静态检索、本机辅助与 [Codex 直连](direct_retrieval.py)。每轮只加载一次公开 Python 源码。所有组共用同一题库、源码、主定义上限和判分端。直连结果额外绑定题库和源码清单的联合摘要，禁止跨轮合并。进入[评测页面](../monitor/README.md)或刷新不会发起模型调用。

直连逐题复用 [SWE 评测副本](../models/codex_workspace.py)、原生只读工具、固定模型和 low 档。每题新建独立临时工作区，只复制允许文件，不复制 Git 历史、答案表、其他组输出或会话。仅传本题问题和输出规则，要求只检索副本、禁用网络及外部扩展。工作目录和只读权限经过握手核验，未证明系统级阻断副本外的所有读取。

复用 LangChain `PromptTemplate`、`RunnableLambda`、Pydantic [输出契约](../workflow/intent/output_schema.py)、[直连事件](swe_trial.py)和[用量计量](../models/swe_driver.py)。通用加载、转换、切分、检索和模型回调无法核对评测副本的文件范围、CLI 完成事件与原生工具边界。返回的限定名只用于查询内存索引，按同一索引取行号。未知或重复主定义只保留 `invalid` 数量，逐个计为错选。空数组且两项关联证据为空才算空选。无效回执、失联或单题超时停止，不重发，不给空题得分。中断时保留 `pending-retrieval-*` 中已完成组和逐题记录，全部完成才发布新轮。见[隔离与判分回归](../../tests/test_direct_retrieval_eval.py)。

### 报告解读

这是 Python 检索对照。运行脚本显式关闭前端快照，复用[同一索引](../retrieval/index.py)核对包含工厂内路由的 Python 坐标。此题库不衡量 TypeScript 和跨语言调用召回。工作台两组直接调用检索器，Codex 自行查找代码。额外按工作台[原话预检](../retrieval/query.py)分为 `eligible` 和 `bypassed`，仅表示题面能否触发无路径检索。生产入口还检查监测、标准工具、角色阶段和预算，点名文件时单独核对清单。

每次输出独立的 `output/tests/retrieval-<随机编号>/report.json`。用 `head` 核对运行时仓库基线，用题库与各文件 SHA-256 核对实际输入。未提交改动也可能进入工作副本快照。各组 `rows` 保留题号、结果状态、位置、缺口和计数，`summary` 按题型及全量汇总。

- 主定义按相对路径和限定名精确匹配。微平均召回率为命中数除以预期总数，精确率为命中数除以返回总数。分母为零时记为 `null`。主定义集合一致计入 `exact`，空题必须返回 `not_found` 且没有位置。
- R 组分别核对 `caller_hits` 和 `test_hits`，只计关系及位置都正确的指定证据。A 组的 `ambiguous` 计需补查的歧义状态。两类指标与主定义单独统计。
- `index_ms` 单列建索引耗时，`mean_ms` 为每题检索均值，包含实际发生的本机推理。`known_tokens` 仅累计已知用量，`unknown_usage` 非零时总用量不完整。
- 直连的 `model_calls` 计独立会话，耗时包含 CLI 启动与工具往返，不含准备副本。Token 为输入（包含缓存）加输出。原生搜索命令失败后仍取得有效答案的会话按答案计分。不同模型的 Token 计数不可直接折算成费用。
- `needs_codex` 和歧义标识只解释工作台策略。页面的完全正确率只评主定义和空题，调用方、测试证据另外核对。本评测无法推断实际开发任务的工具调用、Token 或耗时节省。题库用于当前项目回归，部分题型共享目标，不能代替独立项目验证。

### 排序指标

复用首次 [search](../retrieval/search.py) 的顺序，在评测端将前五项转为命中名次 `initial_ranks`，静态和辅助共用。每组只按最终主定义生成 `hit_ranks`，旁证不计，直连含无效项时不推断原顺序。名次从 1 起算，空数组表示未命中。旧轮次的补算条件见[监测端](../monitor/backend/README.md#gemma-评测)。

Recall@5 使用初排，Rerank Recall@5 使用 Gemma 流程最终结果（含保留和回退，最多三个主定义），分别取每题命中占应命中数的平均值。MRR 取每题首个命中名次的倒数均值，未命中为零。三项均排除无正确目标的题目。原召回率仍按所有目标合计，分母不同。见[边界测试](../tests/test_retrieval_eval.py)。

## SWE 响应计量

JP 工作台在作答配置为 `gemma_code` 的新请求内单独记录检索辅助。复用[模型调用计量](../logger/retrieval_metrics.py)、[请求事件配对](../monitor/backend/gemma_api.py)与 [TrialMetrics](trial_metrics.py)，核对请求首尾及各阶段次数，按题归档 `gemma_usage`。固定公开任务仍限制预检索和工具筛选。实际策略可按[普通工作台门槛](../tools/README.md#gemma-筛选长搜索结果)筛选长搜索结果。实际策略逐题归档可核对的跳过原因次数 `skips`，与调用尝试分别对账。旧记录和固定基准无此字段。新记录空表表示无跳过事件。续答或回执不完整时不补成零次。LangChain 回调能提供单次模型用量，无法证明 CLI 接收了精简结果或是否补读。此处不增加模型调用，不改变作答、授权、统计基线或判分。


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

默认按校准模型和固定 low 档作答。新工作台单次作答可选 `--runtime-policy`，沿用本机 Codex 选模策略，推理仍固定为 `low`，不注入题目专用选材，不与直连、分叉、代码梳理或续跑混用。仍在隔离副本运行，原执行授权和判分规则不变。[模板](swe_dataset.py)保留完整需求和生产改动范围，宿主仅在副本和原话匹配时用这一段检查读取限制。检索、排序和角色仍收到完整原题。实际策略可能跨模型，单一报价仅适合同价调用。

新工作台作答在题目目录保存 `metrics.json`，按轮次、题号、侧别和请求绑定，仅保存宿主版本、策略、分叉模式、工具、检索、相关配置摘要及各角色已记录的模型、档位和搜读计数。缺测保留未知。组内要求同版本，组间要求同运行条件。旧报告只能与旧报告比较，无法确认策略一致。归档供统计，不能用于恢复或放行任务。

[离线命令](swe_compare.py)只读 `output/tests/<轮次>/report.json`、同目录的 `calibration.json` 和[当轮统计归档](trial_metrics.py)，无成绩时仅从题集和终态失败回执核对消耗。它只向终端打印工作台侧汇总，不会启动评测、调用模型、重新判分或修改历史。将示例中的轮次换成已有编号，每个 `--group` 后跟一个版本标签和该版本的轮次。只传一组可查看组内波动。

```powershell
uv run --locked python -m workbench.evaluation.swe_compare --case JP-001 --group before swe-old-a swe-old-b --group after swe-new-a swe-new-b
```

- 已判分的解决和未解决样本计入均值。受阻和异常轮次单列已知消耗，未判分补丁不得计作失败。组内和跨组均禁止重复轮次或请求。核对题面、起点、参考提交、校准摘要、验收基线、模型和已记录的预热次数，条件不一致时停止。旧报告缺少工作台提交号及完整启动参数，标签由调用者提供，需另行确认组内版本相同、分叉模式和工具配置可比。
- 每版建议对照 2–3 个独立样本。按轮列修复、回归结果，按指标列有效轮数、均值和样本标准差。缺测不补零，单次无法判断稳定收益。总 Token 等于输入加输出，未缓存输入等于输入减缓存输入，作答耗时以秒计。
- 可加 `--weights 0.1 4` 查看折算输入 Token，示例公式为未缓存输入加 0.1 倍缓存输入和 4 倍输出。需要估算费用时另传 `--prices 输入单价 缓存单价 输出单价`，依次按每百万未缓存输入、缓存输入、输出计费，币种沿用传入单价。权重仅作演示，不内置报价，其他费用需另行核算。
- `read_quality` 按成功返回的搜读请求计截断、重复、非空完整率，重复可能与另两项重叠。`read_recovery` 的截断原因按段计，续读成功率按尝试计，未补齐按区间计。重复字符按引用压缩前同查询同正文计，不能折算为模型输入或节省量。分别报告有记录的轮数，仅合计有明细的角色。旧报告缺少统计归档时无法还原，损坏或与任务不符则停止。
- [签发后首批搜读](../monitor/frontend/README.md)将有 `read_followup` 记录的编号数与已知签发总数对照。复用统计归档校验和 `Counter`，只累加有记录的七类计数。另列 CLI 工具完成事件原样确认下发的编号数，重复确认只计一次，分母只含有记录的编号，无法判断模型是否阅读。旧任务缺测时不归入「无后续搜读」。编号可能在后续批次才被使用，首批统计不能代替续读成功率。

复用 `load_report`、`read_snapshot`、`parse_unique_json` 和 Pydantic 校验报告及校准，仅实际执行及恢复时校验当前任务和交付，离线比较不访问任务库。LangChain 的 `UsageMetadataCallbackHandler` 不能还原离线历史及工具搜读计数，因此用标准库 `statistics` 和 `decimal` 处理已记录的数字。见[离线测试](../../tests/test_swe_compare.py)。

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

JP-001～005 的作答路径均使用 [工作台源码范围](../config/source_paths.py)内的 `workbench/monitor/backend/`。仅在隔离副本调整包目录和 Python、Markdown 中的包引用，目标源码保持原始字节。两份项目文档从 `a9d34cc` 的 Git 归档读取，匹配起点 `AGENTS.md` 的行尾。遇到该文件混用行尾时停止准备。作答路径和文档版本计入校准摘要，须新建轮次。

提取前核对全部更改的路径。复用 Git `diff --relative` 和路径前缀生成指向原始 `core/monitor/backend/` 的生产补丁，判分仍在未改写的历史副本上运行。LangChain 的提示词和文档加载接口不管理 Git 归档、补丁及行尾，沿用 [Git 与标准库归档处理](swe_dataset.py)。涉及工作台路径的历史成绩仅供参考。

两侧共用[临时副本准备](swe_dataset.py)。副本首次暂存后用 Git 的 `ls-files --eol -z` 核实索引和工作区行尾。仅当有换行的文本全部为 CRLF 时，在副本本地沿用已有空白检查并追加 `cr-at-eol`，让 `git diff --check` 按原格式检查。纯 LF、混合或不确定的副本不调整。保留原文件、补丁字节和用户配置，实际行尾空格、制表符及末尾空行仍报错。LangChain 文档加载和切分无法设置临时 Git 的行尾判定。见[行尾回归测试](../../tests/test_swe_whitespace.py)。

[质量评测 → 代码评测](http://127.0.0.1:8765/#swe) 读取本机最新报告及历史轮次。采用 SWE-bench 的补丁测试思路，题目来自 JobPilot 历史提交，不能作为官方榜单成绩。没有 Docker、上传或提交钩子。每个提交不会自动变为题目。

[题目定义](swe_dataset.py)固定中文需求、参考提交、允许修改的文件和[隐藏测试](swe_checks.py.txt)。隐藏测试以文本模板存放，仅在隔离副本中按历史版本的包路径执行。历史提交的源码布局和判分依据保持不变。

在完整 Git 仓库、已同步的锁定环境和离线 uv 缓存下，用新的轮次编号操作。首条命令自动提取各提交的第一父版本，在旧版和参考版分别回放，生成题集及逐项基线。旧版必须有失败项和通过项，参考版必须全过。

```powershell
uv run --locked python -m workbench.evaluation.swe_eval prepare swe-demo
uv run --locked python -m workbench.evaluation.swe_eval run swe-demo --case JP-001 --arm platform --runtime-policy --gemma-only --execute
# 另获整题授权且 A–I 全开时，可指定其他题号并强制提取关键词
uv run --locked python -m workbench.evaluation.swe_eval run swe-demo --case JP-002 --arm platform --runtime-policy --gemma-only --force-gemma --execute
```

先核实本轮执行回执和候选补丁，确认补丁可信后再单独判分。

```powershell
uv run --locked python -m workbench.evaluation.swe_eval grade swe-demo --execute
```

### JP-001 原生多 Agent 直连

仅当用户明确要求原生多 Agent 直连时，使用单独的新轮次执行 `uv run --locked python -m workbench.evaluation.swe_eval run swe-native --case JP-001 --arm direct --native-agents --execute`。只修改分派指令，主线程实现并自检，要求两名子 Agent 先独立验证再只读审查。分工由提示词指定，三线程共享评测副本的沙箱权限。沿用原业务题面、生产文件限制、补丁检查及隐藏验收。默认直连、工作台和 GP 均不启用此模式。不支持与续跑、分叉或实际策略组合。

[直连入口](swe_trial.py)复用 LangChain PromptTemplate、RunnableLambda、每线程 TurnMeter 和原报告校验。专用临时进程只发一次根请求。按主线程、子线程启动次序保存三组 `direct`，分别记录阶段、工具、缓存和响应。工具编号只在同一线程内去重。子线程缺失、线程异常、轮次冲突或计量不完整时不发布完整成绩，不自动重试。提示词字符统计统一缺测，子线程的实际模型及推理档位不能从主线程推断。

同一进程按相邻有效用量更新的全局时间间隔计入本次响应，含等待，各阶段时间不会重叠。首段时间不代表该子线程的独立首响延迟。工具仍按独立调用计时，耗时可能重叠。历史汇总缺少明细时不回填。见[协议异常](../../tests/test_swe_driver.py)及[计量到判分回读](../../tests/test_swe_eval.py)。

### 工作台评测选项

试验跨角色缓存时，仅在新一轮 `run ... --arm platform --execute` 末尾选择一种[工作台分叉](#工作台分叉)模式。默认不分叉，直连或恢复均不支持这两个选项。

- `--fork` 只注入公共资料，不增加模型预热轮次。
- `--warm-fork` 在分叉前增加一次只读父会话推理。父子会话均关闭通用 shell，按原授权保留标准工具和原生补丁。需要额外脚本的任务可能受限。报告单列公共预热（`warmup`），其响应、耗时与用量计入全程。各角色沿用同一父轮的累计用量基线，分别核算增量。
- `--warm-fork --code-map` 在公共预热之外单独增加一次只读、禁用工具的 Codex 代码梳理。各角色按已核验的位置复用本轮缓存，源码不进入共享父历史。梳理耗时与用量也计入 `warmup`，比较总量时要计入两次调用。仅新建工作台作答可选，直连、冷分叉、恢复、准备、判分和归档均拒绝此开关。日常开发和未指定该开关的评测保持原行为。

复用 [argparse 入口](swe_eval.py)与[单次作答](swe_trial.py)校验选项，沿用 [fork_session](../models/swe_driver.py) 限定本轮范围。LangChain 的 `RunnableConfig` 无法校验本机评测命令、分叉模式与恢复状态的组合。见[离线入口与计量回归](../../tests/test_swe_eval.py)。

比较时单列各角色首次响应的缓存输入，项目经理后续拆解不算首次。核对全程未缓存输入时应包含父轮成本。

每条 `run` 命令发起一次真实 Codex 作答，工作台内部按角色调用多次。仅在明确授权后执行，每轮每个获准的题号和组别只运行一次。直连复用 LangChain PromptTemplate 和 RunnableLambda，工作台复用手动分派、独立测试、审查及交付证据检查。两种入口都通过本机 CLI 的 [App Server 临时会话](#swe-响应计量)作答，使用低推理强度。实际策略按本机配置和调度计划选择模型。作答目录只含起点快照和本地依赖。宿主按目录隔离，无法提供虚拟机级隔离。

每题目录的 `usage.json` 按调用顺序分组，每次调用只保存各次响应的分类、耗时及用量数字。计量完整且与直连回执或工作台全请求事件对齐时才生成。按两次有效累计用量更新之间的活动将响应归入检索、阅读、修改、验证、混合、其他或无工具。间隔包括推理、工具执行和进程开销，首次从启动调用前计时，末次用量后的收尾和调用之间的时间只计入题目总耗时。工具分类依据可识别的动作，无法区分任意脚本的内部操作。多类活动同一响应归入混合。Token 属于整次响应，包含此前上下文，不能据此推算某条命令的独立费用。缓存输入是输入的子集。

直连与工作台共用 [TurnMeter](../logger/swe_usage.py)。`tool_counts` 记录发起的工具调用，含失败尝试。一次复合命令是一次调用，检索、阅读、修改、验证、其他分别按涉及该类别的调用计数，同一类别在一次调用内只计一次。各类别可重叠，总数按工具编号在各次模型调用内去重。即使整次响应归入混合，也能单独看到所用工具的分类计数。只保存固定分类和数字，不提供命令参数或推测脚本内部行为。历史记录没有工具明细时不回填。

本地可选的 `activity.json` 与 `usage.json` 按调用和响应下标对应。用于核对长命令跨越响应边界的情况，原工具仍只归首次出现的响应。每段只保存非负整数。旧记录缺少新增字段时按缺测处理。

- `pending_dynamic` 是此刻待完成的动态工具数，`completed_dynamic` 是本段首次收到完成通知的数量。`queued_replies` 是宿主已排队返回的工具结果数，不等于模型已消费。
- `unaccompanied_usage` 标记没有新工具、待完成或已完成工具、排队回执、助手消息和终端交互的用量段。仅供定位，不能据此扣减 Token 或断定发生重试。

- `pending_commands` 是本次用量更新时已启动、尚未收到完成通知的命令数，不能跨段相加。`completed_commands` 为本段首次收到完成通知的命令数，包含失败的命令。
- `commentary`、`final_answer`、`other_messages` 按本段首次完成的助手消息及其阶段统计，未标注的归入其他。`terminal_interactions` 只统计终端交互通知，无法区分轮询和键入，也不代表所有等待。

[计量器](../logger/swe_usage.py)复用同一调用内的事件去重及用量边界。LangChain 的 `UsageMetadataCallbackHandler` 与 `with_listeners` 看不到 CLI 内部的命令完成和消息阶段。末次有效用量更新后的活动不回填。无新工具的响应可能仍在等待，不能直接视为可删除的响应。没有可靠工具明细、消息完成编号缺失或冲突时不发布活动数据，不影响原有判分和回执。无正文、命令或标识写入此文件。见[计量测试](../../tests/test_swe_usage.py)和[协议测试](../../tests/test_swe_driver.py)。

[代码评测页面](../monitor/frontend/README.md#代码评测)的评测总览、阶段对比、工具对比、角色对比、逐题验收共用一组轮次选择。左侧固定 Codex 直连，右侧固定工作台。模型计量在应用补丁和外部判分之前结束。

「阶段对比」按各侧已判且有阶段记录的题独立求均值。「工具对比」按各侧有工具明细的已判题统计。只有对应指标覆盖同一组同版题目且口径相同才计算差异。页面用 [tool_trace](../monitor/backend/README.md#代码评测报告) 把原始记录细分为十个平铺阶段。仅涉及检索和阅读两类的响应归「检索与阅读」，多类中含测试或检查的归「组合验证」，其余多类归「其他组合」。每次响应的耗时和 Token 只归一行，单项工具次数仍包含组合中的调用。全程用原始记录核对，旧报告无法细分的验证和混合用量仍计入全程。缺失或不一致的明细不补算，原始回执保留。

「工具对比」默认按八类工具归组，也可切换至原始阶段、工具类型或操作，展开查看逐题明细。两侧沿用同一套操作子类。旧记录仅用已保存的类型、阶段和动作标签。工具耗时优先取协议值，其次取开始到完成通知的观测间隔，并行区间可能重叠。返回量按可见文本的字符数和 UTF-8 字节数计算，空字符串计零，未提供文本时缺测。[返回 Token 估算](../logger/swe_tools.py)复用 LangChain 的 `count_tokens_approximately`，仅供排查上下文来源，不计入模型实测用量。

每题目录可选的 `context.json` 只供离线分析每次调用的初始输入。数组下标与 `usage.json` 外层和回执 `cache_calls` 对应。每项仅保存七个字符计数，不写入提示词、路径、命令或角色名。根规则 `root_chars`、参考资料 `reference_chars`、角色提示 `role_chars`、通用与阶段指令 `instructions_chars`、任务内容 `task_chars`、消息包装与转义 `envelope_chars` 之和须等于该次 `prompt_chars`。输出契约 `schema_chars` 单独计数。仅当整题用量核对通过、每次首响可靠且所有调用都有完整分段时生成。缺测时不补零，不影响原有用量和成绩。该文件不进入报告或历史接口。

LangChain 消息和回调不提供 CLI 实际首响的分段 Token。可对照同下标 `cache_calls` 的 `first_input_tokens` 和 `first_cached_input_tokens`。字符数不包含 CLI 隐式指令、工具定义、线程继承内容或后续工具返回，不能据此换算各段 Token、缓存命中或费用。

工作台将根规则独立作为用户级消息注入。[项目经理的两次只读调用](#swe-响应计量)满足条件时使用同一临时线程，仍分别统计首次响应和本轮增量。其他角色不继承此线程。复测时应区分同角色续接与跨角色首响，前缀长度按逻辑输入统计。

「角色对比」按与阶段表相同的题集累计。普通直连仅显示合计，原生多 Agent 按主线程和两个子线程拆分，工作台按记录的实际角色汇总。除原生多 Agent 外，首次响应从每次调用开始计至首个有效用量更新，含进程启动。首响未缓存输入按调用累加，命中率为缓存输入除以输入总量，无输入时不显示百分比，写入不另加。公共前缀和重复行按每次调用平均字符数展示，首次调用两者均为零。两者可能重叠，只反映宿主可见文本，不含 CLI 隐式指令及独立输出契约，不能推算实际命中或费用。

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

求职业务拆出后，业务后端题库固定使用本仓提交 `5c461c7a2f3ec4bc795d7a5297549d14d0bdfd8f` 的 12 份源码，包括共享的嵌入模块。工作台和开发流程两套题库仍读取当前工作区。[加载器](code_cases.py)复用仓库边界检查和 AST 解析。工作区文件快照无法读取已移除的源码，因此仅对固定路径使用本机 Git 的 `cat-file blob`，禁用延迟下载和对象替换。需要本地保留该提交和对应对象。历史缺失或读取失败时停止，不切换到其他目录或版本，也不发布本次成绩。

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

新平台独立作答的统计归档另记显式行区间的总行数、与此前同版本相交的行数及其中的跨角色行数。按返回次数计，含宿主变动预读，不保留路径或正文。续跑缺少前次完整区间，保留未知。复核相同行可能是独立验收的必要工作，不能换算为模型节省量。
