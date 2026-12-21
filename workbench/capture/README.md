# Gemma 开发样本采集

**默认开启 A–I 采集。新样本在本机以明文保存，不做脱敏。** 只收集本机工作台开发的待核验线索。采集不触发推理、不重试原任务、不训练或导出。桌面 Codex 直接开发没有此调用链。配置与监测台的 A–I 推理勾选相互独立。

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

[候选入口](candidates.py)只在本机按需读取日常采集库，不需要同步、扫描评测报告或运行模型。正常启用采集时，真实 CLI 日常任务完成收尾后，其中实际调用 Gemma 且保留输入的每次决策自动可查。仅跳过、缓存复用和预检未调用不生成候选。桌面 Codex 直接处理的开发不会进入这里。评测题、答案与按题改写的变体只用于诊断，核验人须排除它们。采集器不会自动判断手动粘贴内容的来源。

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

- [配对依据](candidate_sources.py)是同一请求的有效 v2 批次、决策编号及角色调用。原始输入、输出在 `source.result.messages`，其中最后的 assistant 保留原答复，包括错误 JSON 和空白。超时没有答复时可以查看或拒绝，不能补造原答或通过。候选原文与预览见 `source.candidate`，选材使用情况见 `source.uses`。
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
- 仅单条已通过的 `show --messages` 返回一行 JSON，保留原 system 和 user，把 assistant 换成核验过的纠正答案。审核不写训练目录、不外发、不启动训练。训练侧仍须审核来源、分组隔离、去重及样本质量。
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
