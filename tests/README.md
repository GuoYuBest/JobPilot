# 测试与验收

本目录存放自动化测试和业务验收场景。[数据库测试](test_qdrant_store.py)使用 Qdrant 内存集合和临时磁盘目录，LangChain 测试使用确定性的模拟嵌入。无需启动服务或配置模型密钥。

[配置读取测试](test_settings.py)验证空值、带 BOM 的 UTF-8 配置、相对路径、网址和数值约束。[连接测试](test_qdrant_connection.py)验证本地持久化、召回数量、单例复用、冲突隔离和异常恢复。服务端连接和版本信息使用模拟数据，数据库测试覆盖条件写入的最低版本及写入、删除未获确认的情况。

[日志测试](test_logger.py)验证五种等级、请求隔离、配置单例、跨天轮转、过期清理和故障降级。用仅提供 `latency` 作为耗时来源的运行记录检查毫秒换算，并验证控制台和文件均不会输出测试中的独立令牌、联系方式、验证码或检索正文。

[角色测试](test_role_agents.py)用 LangChain 模拟聊天模型检查五个 Agent 的系统消息、规则即时更新、并发项目隔离、单例复用和日志脱敏。另用只提供项目名称的临时仓库验证[共享规则](../core/roles/prompts/README.md)可以跨项目复用，且每个角色只收到对应的指令。[项目资料测试](test_project_context.py)覆盖默认文档选择、路径校验、缺失文件和大小限制。实际模型的回答质量需要单独评估。

[意图路由测试](test_intent_router.py)使用模拟的结构化输出和 JSON 文本，验证五个角色的实际调用、历史消息和项目资料隔离、多角色去重、未知角色及错误能力拦截、澄清、执行限制、模型异常与日志脱敏。模拟结果不能衡量真实模型的意图识别准确率。

[开发入口测试](test_development.py)通过实际 LangChain 路由和 Agent，模拟 Codex CLI 子进程，验证 UTF-8 输入、模型选择、角色授权、沙箱参数、回执校验、缓存隔离、递归保护、超时和日志脱敏。单元测试不使用真实登录，也不证明当前机器允许写入工作区。

[开发日志测试](test_llm_logger.py)检查业务日志隔离、并发、等级、降级和轮转。[事件流测试](test_event_stream.py)以本地 Python 子进程验证实时读取和超时。[Codex 事件测试](test_codex_events.py)覆盖工具结果、用量统计、错误行与敏感内容过滤。开发入口测试还会逐条核对同一请求下的角色创建、复用、工具事件及最终状态。

在项目根目录运行 `uv sync --locked` 和 `uv run pytest`。代码检查使用 `uv run ruff format --check backend core tests`、`uv run ruff check backend core tests` 和 `uv run mypy`。

[监测接口测试](test_monitor_api.py)验证开发日志读取、字段过滤、本机同源约束、归档轮转、增量推送、重连、断开及服务退出。[监测前端](../core/monitor/frontend/README.md)使用 Node.js 24。在根目录运行 `npm --prefix core/monitor/frontend ci`、`npm --prefix core/monitor/frontend test` 和 `npm --prefix core/monitor/frontend run build`，验证事件归组、跨角色工具配对、结果状态、用量和严格类型。浏览器检查可使用临时日志目录模拟追加，在暂停接收期间写入结束记录，恢复时应补齐事件且无重复。

[业务验收清单](acceptance.md)记录下列待实现的产品行为，数据库测试通过不代表这些场景已验收。

| 场景 | 验证重点 |
| --- | --- |
| J01–J05 岗位收集 | 检索、去重、冲突与来源异常 |
| G01–G04 问候词生成 | 事实依据、草稿隔离、版本变化与模型故障 |
| A01–A09 一键投递 | 清单确认、并发防重、回执核对与中断恢复 |

测试使用虚构岗位、测试简历、可控的模型响应和模拟渠道。验证投递流程时检查模拟渠道实际收到的请求及次数，禁止联系真实招聘方。测试结果须区分已通过、失败与未执行。
