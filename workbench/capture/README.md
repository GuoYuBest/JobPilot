# Gemma 开发样本采集

只收集本机工作台开发的待核验线索。默认关闭，独立于推理开关，不触发推理、不重试原任务、不训练或导出。桌面 Codex 直接开发没有此调用链。配置与监测台的 A–I 推理勾选相互独立。

## 入口和范围

[配置](../../backend/config/README.md)的 `development.capture` 可省略。下列为默认值。要观察某个环节，须同时打开采集总开关和该采集项，原推理策略与授权仍须允许该操作。显式配置 stages 时九项都要填写。工作台后端加载配置后生效。

```json
{
  "enabled": false,
  "stages": {
    "a": false, "b": false, "c": false, "d": false, "e": false,
    "f": false, "g": false, "h": false, "i": false
  },
  "retention_days": 30
}
```

[本机 CLI](../workflow/__main__.py)绑定来源。[开发入口](../workflow/entry.py)通过请求、权限、监测和历史加载检查后才开批。普通 Python 调用、未知入口、评测（含 JP-001、GP）、本机主角色均排除。来源只证明入口，无法判断人在真实 CLI 中手输的内容是否虚构。历史任务不回填。恢复、取消和确认交付只允许关联仍在库中的原请求。保持 `auto_route=false` 时对话自动分派关闭，手动命令不会自动获得完整计划、独立测试和审查。

## 在何时采集

| 时点 | 记录 | 证据边界 |
| --- | --- | --- |
| 入口建立批次 | 来源、采集范围、宿主构建标识、可读的 Git HEAD | HEAD 不覆盖未提交改动。各决策另记本机模型配置名，无法识别同名权重替换 |
| [A–F 检索与选材](../retrieval/README.md) | A 扩词、B 主定义、C 长搜索、D 关联、E 分角色、F 交接补选。调用前保存有序候选指纹、长度和已提供编号，返回后保存编号、分组或输出指纹 | D/E 联合调用须两项均同意才记一次。单独记录跳过、调用、失败、空选、宿主采用或放弃。未到达的分支没有事件 |
| [G 工具、H 交接](../models/material_selection.py) | 按实际预览编号记录选择，区分预检、服务、响应、JSON、重复、越界和结构错误 | H 只说明交接副本是否缩短。C/G 由 [CLI 签收](../models/swe_driver.py)核对送达，完整同参重查另记。未收到回显不推断送达 |
| [I 可信历史](../context/README.md) | 分段生成、复用、准备和已确认使用 | 复用不算新推理。父版本和角色使用以既有使用记录为准 |
| [角色结束](reads.py) | 调用、子任务、轮次，按角色统计搜读和首包内外覆盖 | A–G 采集时使用现有标准工具计数。请求坐标不证明读到全文，补读不等于选错 |
| [任务返回](feedback.py) | 入口和任务状态、停止原因、可配对的开发、测试、审查、缺陷、返修及工具证据。恢复只追加本段回执 | 按任务编号连接原开发、前一版、发现缺陷和修复调用。缺少证据保留空值，回执匹配不等于测试通过 |
| [人工取消](../workflow/task_decisions.py)和[交付确认](../workflow/confirm_delivery.py) | 原操作成功持久化后再关联取消状态或确认的版本、提交、验收编号 | `routed` 不证明交付。即使入口确认交付，全部候选仍为 `unverified` |

## 存储与删除

[独立样本库](sample_store.py)位于 `~/.jobpilot/capture/<工作区路径摘要>.sqlite3`。沿用本机用户目录权限，不联网，不写入开发日志或任务库。文件并未加密。请求和角色调用使用 [alias](session.py) 生成关联标识。每段运行一个随机 run，按 records.id 排序，用 decision 关联候选、结果和采用情况，用 call 关联角色和回执。runs.outcome 为空、中断、采集失败或结果未确认时禁止当作成功。故障停止该批采集，在请求收尾尝试写一次固定告警。

[决策](decisions.py)中使用本批 run 作 BLAKE2b 的键生成 16 字节指纹。只用于核对另行获准的原件。短文本仍可能被猜中，须保护整个库。禁止保存原始请求、源码、个人资料、凭据、提示词、模型答复、工具参数、日志、异常原文。当前库无法单独还原微调输入和目标，未经复核不得用于训练。

按请求最近活动时间保留 1 至 365 天，每次开批清理到期请求，跳过本进程活动批次。跨进程按最后写入时间判断。关闭后没有定时清理。受信本机维护时，在无活动任务时使用 `with open_samples() as store`，按需调用 `store.prune(retention_days)` 或 `store.delete(alias(request_id))`。两者均返回删除的请求数。后者级联清除该请求全部批次和记录，活动写入无法恢复已删除批次。不会删除原任务、历史或开发日志。

## 复用与验证

沿用 Pydantic 配置、开发日志的请求与调用上下文、LangChain 消息与用量、既有模型客户端和应用侧回执检查。LangChain 回调无法核验宿主采纳、CLI 签收及跨轮返工。隔离上下文只传递内存进度，禁止记录回调正文。复用 [搜读计量](../tools/read_metrics.py)、[回执配对](../workflow/intent/task_state.py) 和 [交付缺口](../workflow/delivery.py)。LangChain BaseStore 的批量键值操作缺少本处所需的条件追加、外键级联和按请求保留事务，使用标准库 sqlite3，进程内共享连接，最后一个使用者退出时关闭。

离线验证入口见 [存储](../../tests/test_sample_store.py)、[来源与故障](../../tests/test_capture_session.py)、[A–F](../../tests/test_capture_retrieval.py)、[G/H](../../tests/test_capture_material.py)、[签收](../../tests/test_capture_receipts.py)、[I](../../tests/test_capture_history.py)、[回执](../../tests/test_capture_feedback.py) 和 [工作流](../../tests/test_capture_workflow.py)。只用虚构内容和临时库，不能证明真实分布或训练收益。
