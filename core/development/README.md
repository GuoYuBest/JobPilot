# 开发专用 Codex CLI

本目录把本机已登录的 Codex CLI 接入 [LangChain 意图路由](../intent/README.md)和[开发角色](../roles/README.md)。仅供可信开发者在本地仓库使用，不向 Web 用户、招聘平台或业务模型开放。

## 在 Codex 中使用

按[项目规则](../../AGENTS.md)，入口 Codex 识别以下请求前缀。普通对话不触发额外调用。

| 输入示例 | 行为 |
| --- | --- |
| JobPilot 讨论 后端接口如何实现游标分页？ | 只读分析 |
| JobPilot 讨论 给我前端分页组件的代码草稿 | 只读生成草稿 |
| JobPilot 执行 给后端配置模块补充空值校验测试 | 明确请求执行，需通过意图和角色校验 |

每次传递一条独立的需求，不读取桌面聊天历史。找不到对应能力时返回“暂时找不到能处理这项需求的 Agent。”入口只按用户原意分派，不执行模型答复中的命令。涉及修改时由入口核对工作区和测试结果，按项目规则统一交付。

## 直接调用

在项目根目录运行 `uv sync --locked`，使用 `codex login status` 确认本机已登录。[开发配置](../../backend/config/README.md#开发专用-codex)中的两个模型均为 `null` 时，不向 CLI 传入 `--model`。无需在仓库填写 API Key。使用本机登录仍会消耗相应账号的模型额度。

PowerShell 示例使用 UTF-8 管道。标准输出是一份 JSON，[开发 LLM 日志](../logger/README.md)实时写入标准错误和独立的 `~/.jobpilot/development/llm.jsonl`，按 `request_id` 可查看角色创建和工具调用。

```powershell
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
'只讨论后端分页设计，不改文件' | uv run --locked python -m core.development
```

若本次明确要求实际操作，在上述命令末尾加 `--execute` 并传入具体任务。宿主应通过标准输入提供原文，禁止将用户文本拼接成 shell 命令。Python 调用使用同一入口。

```python
from core.development import run_development

result = run_development("请分析后端分页接口的设计")
print(result.status, result.roles, result.message)
```

- [入口](__init__.py)按进程复用识别模型和各角色模型，匹配成功才创建对应 Agent。每次先调用一次只读分类，再按注册表逐个独立调用必要角色。多角色请求先统一校验，不把前一个角色的输出当成后一个角色的指令。
- [命令行](__main__.py)只接受完整的 `--execute` 开关。Python 宿主对应 `execute=True`，不得从模型输出推断授权。还须满足 `development.enabled`、`allow_writes`、`execution` 意图，以及所有目标均为可执行角色。项目经理和审查员始终只读。
- [调用适配](codex_model.py)复用 LangChain 的 `BaseChatModel`、`get_buffer_string` 和请求级配置。锁定依赖中的通用聊天接口不能直接使用本机 Codex 登录和 CLI 沙箱，因此只用标准库 `subprocess.run` 衔接 [codex exec](https://learn.chatgpt.com/docs/non-interactive-mode)。不额外实现 Agent 循环或工作流。
- 本次角色标识只随 LangChain 调用传递。CLI 子进程同时指定沙箱模式和匹配的权限配置。分类、讨论和草案使用 `read-only` 和 `:read-only`，已授权的执行请求使用 `workspace-write` 和 `:workspace`。启用[受管权限配置](https://learn.chatgpt.com/docs/permissions)时，单独传入 `--sandbox` 可能仍沿用本机默认权限。程序不会修改系统策略或切换到完全访问模式。
- 工作区沙箱不能替代外部工具自身的权限控制，只在可信的本机 Codex 配置下使用。子进程设置递归标记，关闭应用连接和多 Agent 功能，无权自行扩大授权。
- 请求经标准输入传递，使用 `--ephemeral` 和临时结果文件。`--json` 事件流只提取状态和统计值。入口关闭 LangSmith 外发追踪及模型缓存，不记录原文、CLI 原始输出或凭据。模型仍会接收必要的角色指令和项目资料，禁止传入密钥或真实简历。

## 如何判断结果

[路由状态](../intent/README.md#结果与边界)中 `routed` 说明角色已答复，执行请求还要求所有角色报告完成。CLI 退出码为零不足以证明改动已落盘。执行时通过 `--output-schema` 约束回执，权限不足时应说明具体原因和建议，返回 `unavailable`。执行失败、超时或回执不完整返回 `error`，可能已产生部分改动，先核查工作区，禁止自动重试。以上两种异常状态的项目命令退出码为 1。

Windows 下验证写入时，使用继承项目目录访问权限的独立测试仓库，检查目标文件内容和其他文件是否变化。Python 的 `TemporaryDirectory` 可能创建仅所有者可访问的目录，即使启用了 `:workspace`，沙箱仍会收到拒绝访问的错误。
