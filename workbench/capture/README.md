# Gemma 开发样本采集

日常 [A–I 决策](decisions.py)在现有 result 记录中附加 `lookup`，只保存跳过 skipped、异常 error、未命中 miss、命中未注入 matched 或实际输入带提示 provided。复用 LangChain 的消息转换与现有预算检查，按送模前实际系统消息确认前缀。模型回调无法区分预算不足和未命中，程序另记检索结果。历史记录保持原样，未留存真实输入的调用不推测。查看 [Gemma 日常统计](../monitor/backend/README.md#日常观察)时复用活动连接或 SQLite 只读连接，不建库、迁移或清理。旧批次和审核版本算法不变。

**候选在本机明文保存，默认保留 30 天。** 工作台 A–I 采集仅旁观已有调用，采集开关与推理开关独立。桌面 Codex 直接开发另有[旁路入口](#桌面旁路采集)，为定位任务单独调用一次本机 Gemma。均不重试原任务、不自动核验、训练或导出。

## 桌面旁路采集

[辅助决策](decisions.py)仅在本次调用内传递主定义模板标记，未新增样本字段。历史输入按原始系统消息核对。跨文件经验仍须[独立核验和版本匹配](../knowledge/README.md#gemma-按需引用)。

日常工作台及桌面 B 定位可在原有调用内按需引用[经核实的开发经验](../knowledge/README.md#gemma-按需引用)。宿主仅在已有有效采集上下文中尝试检索。隔离调用只继承本次进度中的固定核对提示，实际消息仍按原两条输入和可选原答留存，调用未获确认时不得将提示标为已采纳。历史摘要纠正兼容原模板，带提示时逐字核对准入版本、摘要用途、原模板与预算。保留旧版核对方法以支持历史审核。

已核验的日常纠正可在后续相似任务中激活固定提示。为避免每次辅助调用都读取全部候选，[样本库](sample_store.py)在 `review_sources(reviewed_only=True)` 下仅按审核历史表定位请求，再读取完整请求快照、检查保留期并由审核模块重放有效动作。存在历史不代表通过核验。撤销后不再触发该条提示。

按[项目规则](../../AGENTS.md#开发-agent-入口)由桌面主 Codex 调用[本地命令](desktop.py)。依赖主 Codex 执行规则，不安装全局钩子，不监听终端或读取聊天历史。工作台分派仍关闭。只在授权的真实工作台代码开发中使用。首次修改前若没有可靠的任务说明或可用生产源码，直接跳过。禁止为积累样本重跑任务、照录用户对话或使用评测及其衍生内容。

1. 主 Codex 核实任务后、任何执行者改动前把**去除敏感信息的原始目标**和已获准查阅的文件列表交给 `start`。不要加入后来发现的答案。最多 8 个 Git 已跟踪、工具允许的工作台 Python 或监测台 TypeScript 生产文件，排除测试、题库和评测。任务和证据均为单行 1–500 字符，输入 JSON 最多 16 KiB。来源声明与文本筛查无法识别所有改写或敏感内容，存疑时不采集。
2. [受控读取](../tools/tool_scope.py)与 [SourceIndex](../retrieval/index.py) 取当时快照，记录 HEAD 及规范化文本摘要。复用 [rank_symbols 与 build_candidate_cards](../retrieval/code_search.py) 给出最多 8 张主定义卡。收到标准错误流的 `desktop.snapshot_ready` 表明卡已固定，可继续开发。只用 [select_candidates](../models/query_features.py) 的 B 定位提示送任务和卡，不送源码全文或后续证据。配置要求开发和采集均启用、Codex 直接开发、`auto_route=false`、`project_retrieval=gemma_code`、推理与采集的 B 均开启。使用当前本机检索模型，不切换默认模型。
3. 保留 `pending_evidence` 回执的 `run`、`request_id` 和编号对应的静态定义名。回执不返回 Gemma 选择。相同桌面线程、HEAD 与任务说明在保留期内只开一次批次，线程来自本机环境，仅作关联，不认证身份。同一次任务禁止换描述重跑。没有快照、服务或写入异常不阻断开发。无确认回执时核查本机状态，禁止自动再发。未补证、采集中断或没有实际调用的批次不可审核。
4. 独测和只读复核后，同一主 Codex 在原线程执行一次 `finish`。按实际使用填写 `used`（从 1 开始的卡号，未使用为 `[]`），`outside` 表示使用了候选之外的材料，此时在 `development` 写明相关相对路径或符号和用途。三项说明分别记录开发结果、独立测试和审查的可核查依据。未执行或无法确认就如实说明，不粘贴日志、凭据、原始命令或完整个人信息。仅 `pending_review` 表示已进入待审。补录不延长保留期。

以下是主 Codex 调用形式。变量由本次真实任务提供，不发送示例或模拟数据。

```powershell
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$receipt = @{task=$goal; files=@($files); real_task=$true} | ConvertTo-Json -Compress |
  uv run --locked python -X utf8 -m workbench.capture.desktop start | ConvertFrom-Json
# 核对成功回执后保存编号。独测与审查后在同一线程使用原编号。
@{run=$receipt.run; request_id=$receipt.request_id; evidence=@{
    used=@($used); outside=$outside; development=$development; testing=$testing; review=$review
}} | ConvertTo-Json -Depth 4 -Compress | uv run --locked python -X utf8 -m workbench.capture.desktop finish
```

v3 来源 `desktop` 独立于工作台 v2，禁止恢复或混合批次。实际使用记录由主 Codex 填写，仅为旁证。即使所有检查通过也不能推断选材正确。成功答复可保留原答或纠正，两种均需提案理由和另一人独立核验。超时无答和模型身份不明仅能查看或拒绝。通过后 `show --messages` 额外携带 `origin`、`request_id` 和 `id`，训练侧仍须按原任务和场景族隔离。

[旁路联测](../../tests/test_capture_desktop.py)覆盖临时 Git 源码、模拟本机模型、跨连接补证、审核接口与失效。沿用 LangChain Core 1.9.5 的提示及消息转换、Ollama 1.2.0 集成和既有决策计量。通用文档加载、HTML 处理、切分、模型回调无法核验 Git 候选范围或跨进程补录。仅补充 [Pydantic 来源约束](desktop_source.py)和已有 [SQLite 快照事务](sample_store.py)的单次收尾。

## 错误案例

主 Codex 在日常 `finish` 或 `report` 的每条错误中，若有明确工具证据，自动附上可选 `category`。Python 检查或测试未通过用 `python_check`，批量读取参数无效用 `batch_read`。其他情况省略，不根据报错猜测。仅用于[触发已核验的通用排查方法](../knowledge/README.md#从错误自动提炼)，不把错误原文作为知识，不改变训练与评测隔离。

- 本项目的 Codex 和工作台实际错误均自动记入错误案例库，包含中途修复的失败，无需用户提醒或处理。工作台日志、代码评测以及桌面采集命令已自动记录的错误不重复报。其余错误由桌面主 Codex 负责，包括工具、独立测试、审查及子 Agent 返回的失败。合规日常开发用同一次 `finish` 的 `errors` 附带脱敏现象，未开旁路且符合条件用 `report` 一次。
- 没有可靠收尾渠道时（含未改代码或旁路失败），主 Codex 发现错误就按类别执行一次 `uv run --locked python -X utf8 -m workbench.capture.desktop incident --kind <tool|test|review|execution|timeout|delivery|capture>`。只记已发生的错误，不记预期拒绝或模拟故障，不抄原文、不推断根因。遵守本机开关和评测隔离，子 Agent 不自行上报。失败或结果不明时核对并说明缺口，不重报、不重启采集。

[错误案例库](http://127.0.0.1:8765/#cases)统一展示日常记录、开发监测日志和代码评测中的错误。[只读汇总](../monitor/backend/case_history.py)不要求先有样本或最终任务失败。监测及评测记录依原来源保留，来源过期后可能缺失，不据此创建训练批次。

日常采集的[事件提取](case_events.py)按请求合并异常、角色失败、返修线索和 Gemma 失败或答复纠正。新工作台请求收尾存白名单摘要。旧版 v2 查看时在内存回查同一已采集请求、构建与入口的首段日志，标注可能缺失。通过当前版本校验的显式复盘操作将该摘要与审核同时写入。列表、详情及关联任务预览走[只读样本快照](sample_store.py)，旧库缺归档表时沿用日志回查。样本库读取沿用 SQLite 只读连接和事务，LangChain 回调无法提供请求版本及归档写入控制。不从独立评测、历史对话或普通日志创建日常请求。评测标记或敏感文本筛查命中的任务不进入日常采集列表。

桌面主 Codex 对没有可靠收尾渠道的真实错误立即执行一次 `uv run --locked python -X utf8 -m workbench.capture.desktop incident --kind tool`。按实际情况将类别替换为 test、review、execution、timeout、delivery 或 capture。沿用 report 的项目、线程、采集开关和评测隔离，仅写固定事件，不接收任务正文，不调用 Gemma。收到 recorded 表示日志处理器已成功写入。start、finish、report 通过输入及环境检查后执行失败会自行记录 capture，失败回执不变。一个错误只用一个渠道。日志不可写、宿主中断或未执行项目规则时可能缺失。

桌面没有终端监听。由主 Codex 在本次真实工作台开发的 `finish` 输入顶层添加可选的 `errors` 数组。仅在未启动定位旁路且采集启用、项目和来源可信时，使用相同的标准输入方式执行一次 `uv run --locked python -X utf8 -m workbench.capture.desktop report`，提交 `task`、`real_task=true` 和 `errors`。每条有 `stage`（development、test、review、delivery 之一）和单行脱敏现象 `message`，上限 500 字、16 条、总输入 16 KiB。只报有证据的失败，包括中途已修复的错误，超限时归并同类并注明遗漏。禁止提交命令、异常原文、个人资料或评测。v4 报告只创建案例，不调用模型，不产生训练样本。失败或回执不明先核查，禁止重报。

点开日常错误案例时，[案例详情接口](../monitor/backend/README.md#错误案例)基于原编号下的已存证据生成一份只读待核验草稿。草稿用案例详情里的事件标签、阶段、时间和角色定位主要现象。已记录的任务受阻、失败或结果待核实可作为影响线索，具体影响缺失时显示待核实。根因、修正和复验须按原审核规则核实。工具失败、角色回执或测试通过均无法单独证明根因或修复。只采用白名单与固定标签，桌面报告原文仅留在原事件记录。旧版可核实的归档证据标注缺口，只有旧版无可信来源、日志、评测或未经核实的纠正提议时不生成草稿。

草稿随同一案例确定性读取，无额外批次、模型调用或人工审核记录。案例详情只读，页面继续沿用现有审核边界。草稿不会被用于训练或检索，原审核动作、已核验的工程方法及[训练样本页](http://127.0.0.1:8765/#datasets)继续沿用各自入口。

任务受阻或失败时，草稿优先引用本轮明确的宿主停止事件或失败回执。缺少具体停止依据时，仅显示已记录的请求终态。此前的工具异常继续在事件列表中可查。

保留的[后端复盘能力](cases.py)可只观察或忽略。确认日常来源、现象、原因、解决方法、证据和适用范围后，可选 RAG、同请求已审核且实际纠正的 Gemma 答复，或同时选择。无答复、模型身份不明、保留原答不可转换为错答样本。另一人须核对关联性和证据，姓名不同只是一项声明，无法认证身份。取用时按当前版本生成一份经验文本或单条训练 JSON，后者含原始模型输入，复制前务必检查隐私、许可证及任务族隔离。不会写入向量库、训练目录或自动训练。

案例在同库 `case_files` 保存最新复盘，按首批次外键级联删除，保留期跟随请求。改存或撤回使原转换失效，恢复请求、样本审核变化后须重新分析。已复制的外部副本不会自动撤回。复用现有审核、SQLite 快照事务、Pydantic、日志白名单和 LangChain 已采集的模型消息。文本由已核验字段确定性排版，LangChain 的文档加载、切分、检索与模型回调不能替代来源核验或版本事务，本次无需新增推理或索引依赖。见[临时库联测](../../tests/test_error_cases.py)。

## 入口和范围

[配置](../../backend/config/README.md)的 `development.capture` 省略时采用下列默认值。停用时显式设置 `enabled=false`，或关闭全部九项。原推理策略与授权仍须允许该操作。显式配置 stages 时九项都要填写。工作台后端加载配置后生效。

```json
{
  "enabled": true,
  "stages": {
    "a": true, "b": true, "c": true, "d": true, "e": true,
    "f": true, "g": true, "h": true, "i": true
  },
  "retention_days": 30
}
```

[本机 CLI](../workflow/__main__.py)绑定来源。[开发入口](../workflow/entry.py)通过请求、权限、监测和历史加载检查后才开批。普通 Python 调用、未知入口、评测（含 JP-001、GP）、本机主角色均排除。来源只证明入口，无法判断人在真实 CLI 中手输的内容是否虚构。历史任务不回填。恢复、取消和确认交付只允许关联仍在库中的原请求。保持 `auto_route=false` 时对话自动分派关闭，手动命令不会自动获得完整计划、独立测试和审查。

## 在何时采集

| 时点 | 记录 | 证据边界 |
| --- | --- | --- |
| 入口建立批次 | 请求编号、本次任务文本、来源、采集范围、宿主构建标识、可读的 Git HEAD | HEAD 不覆盖未提交改动。各决策另记本机模型配置名，无法识别同名权重替换 |
| [A–F 检索与选材](../retrieval/README.md) | A 扩词、B 主定义、C 长搜索、D 关联、E 分角色、F 交接补选。调用前保存任务、候选原文、长度和已提供编号，返回后保存编号、分组或输出原文 | D/E 联合调用须两项均同意才记一次。单独记录跳过、调用、失败、空选、宿主采用或放弃。未到达的分支没有事件 |
| [G 工具、H 交接](../models/material_selection.py) | 保存进入选材的完整片段及送模预览，按实际预览编号记录选择，区分预检、服务、响应、JSON、重复、越界和结构错误 | H 只说明交接副本是否缩短。C/G 由 [CLI 签收](../models/swe_driver.py)核对送达，完整同参重查另记。未收到回显不推断送达 |
| [I 可信历史](../context/README.md) | 分段原文、生成结果、复用、准备和已确认使用 | 复用不算新推理。父版本和角色使用以既有使用记录为准 |
| [角色结束](reads.py) | 调用、子任务、轮次，按角色统计搜读和首包内外覆盖 | A–G 采集时使用现有标准工具计数。请求坐标不证明读到全文，补读不等于选错 |
| [任务返回](feedback.py) | 入口和任务状态、停止原因、已配对的开发、测试、审查回执，缺陷问题、证据、修复交接和已确认的路径原文。恢复只追加本段回执 | 按任务编号连接原开发、前一版、发现缺陷和修复调用。缺少证据保留空值，回执匹配不等于测试通过 |
| [人工取消](../workflow/task_decisions.py)和[交付确认](../workflow/confirm_delivery.py) | 原操作成功持久化后再关联取消状态或确认的版本、提交、验收编号 | `routed` 不证明交付。即使入口确认交付，全部候选仍为 `unverified` |

## 训练候选审核

[候选入口](candidates.py)只在本机按需读取日常采集库，无需同步、扫描评测报告或运行模型。工作台日常任务收尾或桌面旁路补证后，实际调用 Gemma 且保留输入的决策可查。跳过、缓存复用和预检未调用不生成候选。评测题、答案与按题改写的变体只用于诊断，核验人须排除它们。

在工作台打开[知识与训练 → 训练样本](http://127.0.0.1:8765/#datasets)，按状态、环节或复盘线索筛选。点选单条后查看原文、纠正和核验。与下方 CLI 共用候选、版本和审核记录。审核人身份与真实来源由核验人负责确认，姓名字段不提供身份认证。页面不导出训练对话。

### 查看和纠正

选材出错时，先在[开发日志](../logger/README.md)按请求核对 G/H 的固定失败类别。评测和关闭采集的请求只保留这类诊断与原有运行指标，不转换或保存样本消息。失败类别沿用宿主已有校验，LangChain 的模型回调无法判断答复编号是否属于本轮候选。中断、未确认或采集不完整的请求继续排除在审核之外。

日常 A–I 的 `source.result.reason` 将模型身份无法核实（`model`）、明确达到长度上限（`truncated`）、空白答复（`empty`）、夹带工具调用或推理内容（`unexpected`）分开。只保留本来可采集的文本，不写工具参数或推理元数据。身份核对优先，无法核实的答复即使有原文也仅可查看或拒绝。实际返回的空白文本可纠正。旧 `response` 缺少细分证据，不能据此断定具体原因。

在项目根目录运行。用返回的 `id` 替换示例编号。列表只给摘要，支持按阶段或状态筛选，D/E 联合调用记为 `de`。有失败、重读或返修线索的排在前面。列表的 `invalid_requests` 单列解析失败或关联冲突的请求数，未结束和正常排除的请求不计入。

```powershell
$env:PYTHONUTF8 = "1"
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
uv run --locked python -m workbench.capture.candidates list --state pending
uv run --locked python -m workbench.capture.candidates list --stage h
$id = '批次编号.决策编号'
uv run --locked python -m workbench.capture.candidates show $id
```

`show` 输出本机明文。请在可信终端查看，不要把原文贴到开发日志或提交到 Git。

- [配对依据](candidate_sources.py)为工作台同一请求的 v2 批次、决策编号及角色调用，或桌面 v3 单批决策与同线程补证。原始输入、输出在 `source.result.messages`，其中最后的 assistant 保留原答复，包括错误 JSON 和空白。超时没有答复时可以查看或拒绝，不能补造原答或通过。候选原文与预览见 `source.candidate`，工作台选材使用情况见 `source.uses`，桌面自报证据见 `source.feedback.desktop`。
- 复盘时核对 `source.result.reason`、`source.feedback.receipts` 与 `corrections`。按任务和角色调用检查原开发、上一版、缺陷发现和返修。缺少相应调用时不附会原因。工具重读、角色返修和任务通过都不能自动决定 Gemma 的正确答案。
- [审核记录](candidate_review.py)保留在 `history`。CLI 每次写入都从标准输入接收一个 UTF-8 JSON 对象。每次使用最新返回的 `version`，旧版本会被拒绝。核验人需重新打开明细核对实际提案，不能仅凭通知或摘要确认。

以下为虚构 G 阶段示例，实际使用时替换全部示例字段。提案人说明具体错误，并提供**原模型应输出的文本**。数组或分角色对象仍用 JSON 字符串填写。I 阶段直接写摘要正文。

```powershell
@{version='当前版本';author='提案人';reason='遗漏必要的异常分支';answer='[1,3]'} |
  ConvertTo-Json -Compress | uv run --locked python -m workbench.capture.candidates propose $id
```

独立核验人对照同次输入与候选编号，复核纠正后的结果是否解决问题，并记录方法和可回查的证据位置。不能把验证原任务的测试通过当作纠正答案已验证。核实来自真实日常任务且不含评测题、派生内容或参考答案后才可确认 `real_task`。核验者与提案人必须不同。姓名、独立性、证据与来源由本机人员如实声明，程序校验字段和状态，不鉴定人员身份或自动执行证据中的命令。

```powershell
@{version='提案后的版本';reviewer='核验人';method='按原编号还原并逐行核对';evidence='本机复核单 T-01 第 2 项，异常分支保留';result='passed';independent=$true;real_task=$true} |
  ConvertTo-Json -Compress | uv run --locked python -m workbench.capture.candidates verify $id
uv run --locked python -m workbench.capture.candidates show $id --messages
```

- `passed` 须两项声明均为真，进入 `approved`。`failed` 进入 `rejected`，`unknown` 仍为 `pending`。三种结果均需说明方法和证据。待审或拒绝的候选可以重提，已通过的须先撤销。写入结果不明时先查明细，不重复提交。
- 仅单条已通过的 `show --messages` 返回一行 JSON，保留原 system 和 user，assistant 使用已核验答案。审核不写训练目录、不外发、不启动训练。训练侧仍须审核来源、分组隔离、去重及样本质量。
- 拒绝或撤销使用下列命令。原记录与理由仍可在保留期内回查。

```powershell
@{version='当前版本';reviewer='审核人';reason='独立证据不足'} |
  ConvertTo-Json -Compress | uv run --locked python -m workbench.capture.candidates reject $id
```

### 本机证据与保留期

原请求恢复、取消、返修或来源改变后，旧审核不再授予取用权限。活动、取消、中断、来源不明、过期和不完整请求不用于审核。新的有效快照中旧审核标为 `current_source=false`。审核不延长原请求保留期。首次写入才创建同库的 `reviews` 表，删除或清理原请求时一并清除。终端自行另存的副本不在库的清理范围内。

## 存储与删除

[独立样本库](sample_store.py)位于 `~/.jobpilot/capture/<工作区路径摘要>.sqlite3`。沿用本机用户目录权限，不联网，不写入开发日志或任务库。文件并未加密。请求和角色调用使用 [alias](session.py) 生成关联标识。每段运行一个随机 run，按 records.id 排序，用 decision 关联候选、结果和采用情况，用 call 关联角色和回执。runs.outcome 为空、中断、采集失败或结果未确认时禁止当作成功。故障停止该批采集，在请求收尾尝试写一次固定告警。

按 runs.metadata.version 区分批次。v1 指纹不能还原。v2 沿用关联键，另存原始 request_id 和 agent_call_id。任务文本来自本次入口，即使没有实际模型调用也可能留存。不会扫描其他文件或回填历史。跨版本恢复时沿用原调用关联键。

[决策](decisions.py)的 candidate 保存 subject 和有序 candidates。G/H 另存与预览同序的 originals，仅限获准进入选材的片段。既有工具权限、受保护内容跳过和送模前的预览处理不变。I 的 subject 为摘要编号。result 的 messages 按顺序保留模型实际输入的角色与正文，schema 保存输出约束。收到字符串答复时追加原始 assistant 消息，保留空白和无效 JSON。outputs 为宿主接受的处理结果。超时没有虚构答复，预检未调用和缓存复用不生成 messages。完整消息仍须结合状态、使用情况和独立证据核对后才能作为训练候选。

库中可能包含任务涉及的源码、会话原文和个人信息。自由文本没有额外过滤，请限制本机访问。采集器不读取认证配置，不转存客户端元数据或传输异常正文。仅[专用审核接口](../monitor/backend/README.md#训练样本)按需返回单条明文。日志、事件流与评测报告不接收这些样本文本。

按请求最近活动时间保留 1 至 365 天，每次开批清理到期请求，跳过本进程活动批次。跨进程按最后写入时间判断。关闭后没有定时清理。受信本机维护时，在无活动任务时使用 `with open_samples() as store`，按需调用 `store.prune(retention_days)` 或 `store.delete(alias(request_id))`。两者均返回删除的请求数。后者级联清除该请求全部批次和记录，活动写入无法恢复已删除批次。不会删除原任务、历史或开发日志。

## 复用与验证

[选材失败](../../tests/test_material_selection.py)在评测排除、关闭采集时仍可按类别复盘，不保存样本消息。[事件](../../tests/test_llm_logger.py)只允许固定类别与匹配的失败事件，[时间线](../../tests/test_issue_timeline.py)不推测旧记录的原因。嵌套调用不得把未授权的输入和答复追加到外层决策。

[纠正答复校验](candidate_answers.py)复用 [检索输出约束](../models/query_features.py)、[材料编号](../models/material_selection.py)、[重复键检测](../monitor/backend/json_body.py)和[历史模板及 XML 预算](../context/context_compression.py)。LangChain 消息已在采集时转换，审核直接保留原有角色及文本。通用 JSON 解析器可能补齐截断内容，不能替代实际阶段的严格校验。文档加载、HTML 转换、切分、检索、模型调用与回调都不能证明来源、人工验证或事务版本。复用 SampleStore 的 SQLite 连接与事务，写入前重新核对同一请求的原记录和审核历史，防止并发改判。

[来源配对](../../tests/test_candidate_sources.py)、[纠正约束](../../tests/test_candidate_answers.py)、[临时库 CLI 联测](../../tests/test_candidate_review.py)及既有采集回归可运行 `uv run --locked pytest tests -k "candidate or capture or sample_store"`。

沿用 Pydantic 配置、开发日志的请求与调用上下文、LangChain 消息与用量、既有模型客户端和应用侧回执检查。LangChain 回调无法核验宿主采纳、CLI 签收及跨轮返工。隔离上下文通过本次决策的内存对象暂存消息，返回宿主后写库。复用 LangChain Core 1.9.5 的 convert_to_openai_messages 生成标准角色与文本字段，避免转存整条消息元数据。复用 [搜读计量](../tools/read_metrics.py)、[回执配对](../workflow/intent/task_state.py) 和 [交付缺口](../workflow/delivery.py)。LangChain BaseStore 的批量键值操作缺少本处所需的条件追加、外键级联和按请求保留事务，使用标准库 sqlite3，进程内共享连接，最后一个使用者退出时关闭。

离线验证入口见 [存储](../../tests/test_sample_store.py)、[来源与故障](../../tests/test_capture_session.py)、[A–F](../../tests/test_capture_retrieval.py)、[G/H](../../tests/test_capture_material.py)、[签收](../../tests/test_capture_receipts.py)、[I](../../tests/test_capture_history.py)、[回执](../../tests/test_capture_feedback.py) 和 [工作流](../../tests/test_capture_workflow.py)。只用虚构内容和临时库，不能证明真实分布或训练收益。
