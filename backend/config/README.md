# 后端配置

[工作台本机 Agent](../../workbench/workflow/README.md#本机-gemma) 通过 `get_local_llm()` 复用进程里的模型配置快照，直接读取 `llm.model`、`llm.base_url` 和 `llm.timeout_seconds`，不读取辅助任务覆盖值，也不初始化业务日志。角色和分类的窗口由 `development.gemma_num_ctx` 指定，默认 32768，允许 4096 至 131072 的整数。它只覆盖本次 Agent 调用，不更改检索或业务的 `llm.num_ctx`。

在 [settings.json](settings.json) 中填写配置。暂未确定的单值用 `null`，网站列表用 `[]`。可逐项填写，无需先选定所有模型和网站。

| 字段 | 含义 | 填写规则 |
| --- | --- | --- |
| `logging.environment` | 日志环境 | `development` 默认 DEBUG，`production` 默认 INFO |
| `logging.level` | 最低日志等级 | 留空跟随环境，也可填 DEBUG、INFO、WARNING、ERROR 或 CRITICAL |
| `logging.directory` | 日志目录 | 留空使用 `~/.jobpilot/logs` |
| `logging.retention_days` | 日志保留天数 | 正整数，默认 30，含当天 |
| `jobs.path` | [岗位管理](../jobs/README.md)的本地 SQLite 文件路径 | 旧配置缺省或留空时使用 `~/.jobpilot/jobs.sqlite3`。打开岗位库时才创建文件，与向量库分开 |
| `qdrant.path` | 本地 Qdrant 数据目录 | 与 `qdrant.url` 二选一，建议放在源码目录外 |
| `qdrant.url` | 独立 Qdrant 服务地址 | HTTP 或 HTTPS 地址，包含实际端口 |
| `qdrant.collection` | 向量集合名称 | 英文字母、数字、下划线或连字符 |
| `qdrant.is_multivector` | 每个点是否保存多个向量 | 可选布尔值，默认 `false`。使用[解析岗位分段入库](../retrieval/README.md#解析岗位分段入库)时设为 `true` 并选择专用新集合。已有集合不能直接切换模式 |
| `crawler.sites` | 计划采集的招聘网站 | HTTP 或 HTTPS 网址组成的数组 |
| `retrieval.top_k` | 未指定 `limit` 时的召回数量 | 仓库配置为 10。正整数，留空时需在检索时传入 `limit` |
| `embedding.model` | 文本向量模型名称 | 本机模块使用 `BAAI/bge-small-zh-v1.5` |
| `embedding.device` | 岗位与查询的向量推理设备 | 默认 `"cuda"`，需要可用的 NVIDIA 显卡和 CUDA 版 PyTorch。仅在明确设置 `"cpu"` 时使用 CPU |
| `embedding.path` | Hugging Face Hub 缓存根目录 | 留空使用本机默认缓存，详见[离线准备](../embedding/README.md) |
| `embedding.base_url` | 预留推理服务地址 | 本机嵌入要求留空，填写后拒绝加载 |
| `embedding.dimension` | 向量维度 | 本机模型为 512。Qdrant 使用同一值，单独使用数据库时可填其他正整数 |
| `embedding.chunk_size` | [解析岗位分段入库](../retrieval/README.md#解析岗位分段入库)的单段正文上限 | BGE token 数，严格正整数，默认 384。标题、章节名和特殊标记另计，整段最多 512 个 token |
| `embedding.chunk_overlap` | 同一章节相邻片段的目标重叠量 | BGE token 数，默认 48。须为整数且满足 `0 ≤ chunk_overlap < chunk_size`，设为 0 关闭重叠 |
| `llm.model` | Ollama 模型标识 | 保留原版 `gemma4:12b` 供答题评测和可选的本机主 Agent 使用。开发默认由 Codex 负责，详见[项目规则](../../AGENTS.md#开发-agent-入口) |
| `llm.path` | 预留本地路径 | Ollama 要求为 `null` |
| `llm.base_url` | 本机服务根地址 | 仓库配置为 `http://127.0.0.1:11434`。只接受 HTTP 回环地址 `127.0.0.1`、`localhost`、`[::1]`，不附带路径、查询参数或片段 |
| `llm.temperature` | 采样温度 | 0 至 2 的有限数值，默认 0.2 |
| `llm.num_ctx` | Ollama 上下文长度 | 正整数，默认 8192 个 token，实际可用长度取决于模型和服务 |
| `llm.timeout_seconds` | 本机 HTTP 超时 | 1 至 86400 的整数秒，默认 120。按连接、读写等操作分别计时，流式响应可持续更久 |

旧配置缺少切分参数时分别使用默认值。若将 `chunk_size` 调至 48 或以下，须同时调小 `chunk_overlap`。两项均拒绝布尔值、小数、字符串和 `null`。读取时复用 Pydantic 严格整数约束和 `model_validator` 校验两项的大小关系。标题占用空间和整词边界可能缩小实际窗口，详见[文档切分](../embedding/README.md#文档切分)。

旧配置可继续读取已有的模型名、路径及地址，缺少大语言模型的三个数值字段时使用默认值。缺少模型名、服务地址或部署方式不兼容时，[open_llm](../llm/README.md) 在创建客户端前拒绝调用。客户端不使用环境中的代理或默认服务地址。

Windows 路径建议用正斜杠。相对路径以所读取的 JSON 文件所在目录为基准。账号、密钥和会话凭据不得写入配置文件或网址。

[SourceUrl](settings.py) 供 [HTML 解析](../parser/README.md)和[岗位快照](../retrieval/README.md)共用，在 `WebUrl` 基础上拒绝查询参数和片段。此约束仅用于公开来源，现有服务配置保持原校验规则。

## 本地辅助任务

[系统设置](http://127.0.0.1:8765/#settings)可以选择主 Agent 和默认辅助模型。辅助任务优先使用各自的覆盖值，另依次取 `assistance.default_model` 和 `llm.model`。例如设置 `assistance.summary` 只覆盖摘要。主 Agent 的本机 Gemma 和答题评测仍读取 `llm.model`，不受辅助模型选择影响。

仓库将 `assistance.default_model` 设为本机微调版 `gemma4:12b-qlora-v3`。六类 Web 辅助任务和已勾选的 A–I 环节默认使用此模型。要切回原版，在系统设置的「辅助模型」中选择 `gemma4:12b` 并保存。新请求随即生效，单独指定的型号不变。

页面可修改 [settings.json](settings.json) 中的 `development.agent_provider`、`assistance.default_model` 和「Gemma 辅助环节」。仓库默认全选 A–I。各项可单独勾选，取消后该环节走原有默认流程。选择有变动时，保存任一勾选使用 `gemma_code`，全部取消使用 `static`。只改模型时保留原检索策略。A–H 的型号优先取 `assistance.retrieval`，I 优先取 `assistance.summary`，未指定时沿用辅助默认模型或 `llm.model`。环节选择不调整执行授权、推理强度和主角色。

[配置写入](model_preferences.py)复用 Pydantic 校验、进程锁及同目录原子替换，按文件版本拒绝过期保存，保留其他字段和相对路径。保存后监测进程更新只读快照，新工作台进程读取新值，在途调用保留原快照。其他已启动进程及手动编辑文件仍需重启加载。LangChain 的模型选择不负责本地配置持久化或并发校验。

| 配置项 | 用途 |
| --- | --- |
| `intent` | 用户意图初筛，结果不参与授权或角色分派 |
| `requirements` | 提取目标、范围、限制及待确认项 |
| `summary` | 网页会话摘要及启用本机压缩时的历史摘要 |
| `logs` | 摘录已脱敏的日志事实 |
| `retrieval` | 整理检索词及范围，不连接知识库 |
| `examples` | 整理题面、参考答案和评分要点草稿 |

[get_assist_llm](./__init__.py) 按进程复用已加载的设置，独立使用时只校验本地模型配置，不启动业务日志。Pydantic 校验任务名、模型和回环地址。复用原有 LangChain Ollama 客户端配置，不新增供应商或回退模型。六项均不能改变 Codex 的开发角色或执行权限。

## 开发专用 Codex

`development` 只供[开发入口](../../workbench/workflow/README.md)使用，复用本机 Codex 登录状态，独立于求职业务的 `llm` 和 `embedding`。读取配置不会启动 Codex。

| 字段 | 仓库配置 | 含义 |
| --- | --- | --- |
| `development.enabled` | `true` | 允许调用本机 Codex |
| `development.agent_provider` | `"codex"` | 新请求默认用 Codex CLI，可选 `"gemma"` 用于本机只读和受控测试。单次显式选择优先，不改变授权或专用评测 |
| `development.auto_route` | `false` | 工作台建设期间由 Codex 直接开发。关闭对话自动分派及依赖此开关的任务恢复，保留纯文本入口的独立校验 |
| `development.standard_tools` | 仓库为 `true`，缺省为 `false` | 为已监测的工作台角色开启[标准工具](../../workbench/workflow/README.md#标准工具)。按角色注册 5 至 10 项，Python 验证仅对获执行权限的后端开发和测试开放。分类、摘要和直连不注册 |
| `development.project_retrieval` | 仓库用 `gemma_code`，旧配置缺省为 `rules` | 控制[开发角色的资料排序](../../workbench/agents/README.md#工作台本地排序)。`rules` 用标题规则，`static` 用原文 BM25 和限定范围的静态定位，不调用模型。`gemma_code` 在多个候选需要筛选时使用本机 Gemma，初步定位每次调度至多一轮，可包含提词和坐标推荐。精确命中跳过初步推理。受监测的标准工具请求还默认启用[关联选材与交接补选](../../workbench/retrieval/README.md#工作台接入)、长搜索筛选及[强制精简与可信历史摘要](../../workbench/models/README.md#强制选材)。可选的 `gemma` 加本机提词及 BM25，`hybrid` 再加 BGE，`rerank` 再加交叉编码器。四种模型模式沿用 `assistance.retrieval` 的本机模型映射，仅接受 Gemma |
| `development.codex_executable` | `"codex"` | PATH 中的可执行文件名或绝对路径，如 `C:/Program Files/Codex/codex.exe`。Windows 使用原生程序，禁止命令脚本、额外引号或参数 |
| `development.gemma_stages` | `gemma_code` 下缺省全选 | [九项开关](settings.py)使用小写 `a` 至 `i`。显式配置必须提供九个布尔值。依次控制扩词、定位、搜索筛选、关联选取、角色选材、交接补选、工具精简、交接压缩、可信历史摘要。其他检索策略保留原行为，设置页显示全关。见[配置回归](../../tests/test_settings.py) |
| `development.capture.enabled` | 仓库和缺省均为 `true` | [本机开发样本采集](../../workbench/capture/README.md)总开关。省略 `capture` 或填 `{}` 也会开启采集。新样本在本机未加密数据库明文保存。设为 `false` 或关闭全部采集环节时不打开样本库，不影响角色或模型调用 |
| `development.capture.stages` | 仓库和缺省均全选 | 复用 `GemmaStages`，显式配置须提供小写 `a` 到 `i` 的九个布尔值，独立于 `gemma_stages` 和模型设置页 |
| `development.capture.retention_days` | 缺省为 `30` | 按请求的最近活动时间保留 1 至 365 天。复用严格正整数 `Count` 并限制上界。开始采集时清理到期请求，关闭采集不会自动删除历史数据。见[存储回归](../../tests/test_sample_store.py) |
| `development.intent_model` | `null` | Codex 的最终意图分类模型，留空采用 CLI 默认值。仅在 `summary_provider` 为 `codex` 时也用于[历史摘要](../../workbench/workflow/README.md#最终输入与摘要使用记录) |
| `development.role_model` | `null` | 角色调用模型，留空跟随 Codex 默认模型 |
| `development.reasoning.planning` | `"medium"` | 项目经理分析需求、拆分任务时用于选模的建议档位。设为 `null` 时沿用角色模型 |
| `development.reasoning.maximum` | `"high"` | 规划和分派选模时的建议档位上限。工作台发出的 Codex 请求固定使用 `low`，含高风险任务与返修 |
| `development.reasoning.low`、`medium`、`high`、`xhigh` | 均为 `null` | 由本机指定各档模型标识，未指定的档位回退到 `role_model`。所选模型须支持 `low`。角色只能建议档位，不能指定模型或改变权限 |
| `development.judge_model` | `null` | [开放题裁判](../../workbench/monitor/README.md#codex-评审)独立选择 Codex 模型。留空时读取 CLI 当前配置组或顶层的 `model`，无法核实时停止。不会改变本机答题模型 |
| `development.timeout_seconds` | `300` | 单次分类或只读角色调用的总时限，取 1 至 86400 的整数秒 |
| `development.execution_silence_warning_seconds` | `300` | 已授权执行连续多久未收到有效 CLI 事件时发出一次告警，取 1 至 86400 的整数秒。恢复活动后重新计时，静默不会中止执行 |
| `development.allow_writes` | `true` | 允许授权角色写入，仍需本次显式授权、执行意图和角色权限同时满足 |
| `development.logging.directory` | `null` | 开发日志目录，留空时写入 `~/.jobpilot/development/llm.jsonl` |
| `development.logging.level` | `"INFO"` | 开发日志最低等级，可选 DEBUG、INFO、WARNING、ERROR 或 CRITICAL |
| `development.logging.backup_count` | `14` | 每日轮转，最多保留的归档文件份数，须为正整数 |

已授权执行没有总时限，只按 `execution_silence_warning_seconds` 监测静默。开发入口与应用配置共用 Pydantic 的 `extra="forbid"` 校验。配置中如有 `development.execution_timeout_seconds`，须删除后才能加载。

开发开关默认关闭。开关使用 Pydantic 的 `StrictBool`，只接受 JSON 布尔值。模型标识需以英文字母或数字开头，不能夹带命令行参数。可执行文件通过标准库 `pathlib` 和格式校验区分单个路径与命令字符串，加载时不检查程序是否已安装。

### 开发上下文预算

| 字段 | 仓库配置 | 含义 |
| --- | --- | --- |
| `development.context.enabled` | `true` | 启用自动摘要。设为 `false` 或省略时不触发压缩。此项不授予模型调用或写入权限 |
| `development.context.summary_provider` | `"codex"` | 普通策略由 Codex CLI 生成摘要，设为 `"local"` 时用 `assistance.summary`。I 勾选且上下文压缩开启时，[强制摘要](../../workbench/models/README.md#强制选材)覆盖此项，要求本机摘要模型为 Gemma。已保存的合格摘要仍可复用，失败不会换模型重试 |
| `development.context.budget_tokens` | `100000` | 每次意图识别或角色调用前的完整输入预算。普通策略严格超预算才压缩，强制选材在有可信历史时也压缩预算内输入 |
| `development.context.target_tokens` | `20000` | 压缩后完整输入的目标上限，包含保留的原文和摘要 |
| `development.context.summary_max_tokens` | `3000` | 单份摘要正文的估算 Token 上限 |

完整输入按本次模型将收到的系统指令、项目资料、历史消息、已有摘要和当前需求等合计估算，实际用量以模型计数为准。调用方将估算值传给 [`DevelopmentContextSettings.should_summarize`](settings.py) 判断是否触发。配置模块本身不计数、不调用模型、不保存会话。

仓库显式设置的预算为 `100000`。省略 `budget_tokens` 时使用默认上限 `32000`，`target_tokens` 和 `summary_max_tokens` 缺省时分别使用 `20000` 和 `3000`。开发配置按进程复用，修改文件后需重启开发进程才能加载新值。

即使关闭压缩，配置仍复用 `Count` 校验严格正整数，并通过 Pydantic 的 `model_validator` 要求 `summary_max_tokens < target_tokens < budget_tokens`。LangChain 的 `SummarizationMiddleware` 在估算值等于阈值时也可触发，且 `keep` 控制保留的历史量，无法校验这三个配置值的关系，因此在配置中单独校验并提供严格超预算判断。

## 读取方式

```python
from backend.config import get_settings

settings = get_settings()
print(settings.retrieval.top_k)
print(settings.crawler.sites)
```

业务代码统一调用 [get_settings()](__init__.py)。首次调用读取完整配置并初始化[业务日志](../logger/README.md)，后续调用共享同一个只读实例。修改文件后重启进程生效。初始化失败后可修正文件再试。

开发工具调用 [get_development_settings()](__init__.py) 获取进程内共享的开发配置。首次调用时如已有完整配置，直接复用其中的 `development`。单独启动时通过 Pydantic 只校验 `development` 节，忽略其他顶层模块，仍严格拒绝开发配置中的未知字段。读取开发配置不会导入或初始化业务日志，也不会创建文件。[开发 LLM 日志](../../workbench/logger/README.md)使用独立的 `development.logging`，不继承顶层 `logging` 的等级、目录或保留策略。

需要单独校验文件时使用 [load_settings(path)](settings.py)，它每次读取新的配置快照，默认不创建日志文件，也不会替换进程正在使用的配置。字段拼写错误、数值无效或本地与远程数据库地址冲突时会报错。

配置通过 Pydantic 的 `model_validate_json`、`HttpUrl` 和严格正整数约束校验，拒绝用布尔值或小数充当召回数量。读取时使用 `utf-8-sig` 兼容 Windows 写入的 BOM，并传入配置文件所在目录解析相对路径。首次加载由进程内的锁保护，避免并发请求重复初始化日志。

读取配置不会连接数据库、创建数据目录、发起采集或加载模型。[数据库模块](../database/README.md)在调用 `open_store` 时检查所需配置。[本机嵌入](../embedding/README.md)在调用 `open_embeddings` 时检查所选模型、设备、维度与缓存。旧配置缺少 `embedding.device` 时使用 `"cuda"`，显式填写 `null` 或 `"auto"` 会在读取配置时被拒绝。
