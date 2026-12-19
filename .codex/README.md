# Codex 开发计划检查

仅服务于本机 `D:\JobPilot` 的直接开发。按[需求规则](../.agents/rules/03-requirements.md)检查新增或调整的计划。普通问答不要求调查项目。工作台子进程和其他目录在解析输入前退出。系统托管的命令在所有项目都会启动，其他项目只有进程开销。

## 触发和验证

[事件配置](managed-hooks.json)使用 [Codex 命令 Hooks](https://developers.openai.com/codex/hooks/)。[检查脚本](plan_guard.py)仅用隔离 Python 标准库。LangChain Core 1.9.5 的 BaseCallbackHandler.on_tool_end 收不到直接 Codex 的宿主事件。托管脚本不能导入用户可写仓库的快照工具，因此独立检查文件边界、大小、文件身份和内容。

- UserPromptSubmit 每轮提醒先查现状。识别开发计划及调整请求，回答出现阶段结构也检查，兼顾承接追问。
- PostToolUse 核对 Bash 的单条 Get-Content、cat、rg 或 Select-String。明确传入路径，例如 `Get-Content -Encoding utf8 backend/config/settings.py`。只认与项目文件行匹配的返回。显式失败、空结果、组合命令、重定向、链接、隐藏目录、超过 2 MB 的文件及单独引用 AGENTS.md 不作为依据。纯文本事件不一定带退出码，行匹配不能证明整条命令成功。查阅测试不等于执行测试。
- Stop 对规划回答检查现状、缺口、文件依据及验证节点。建议每阶段一行，以“阶段1、阶段2”等编号，写明已有什么、具体缺口、要改什么和收益，引用查过的已有文件相对路径。每个“验证节点”注明第几阶段完成后、覆盖成果、测试或评测入口和通过标准。允许多个阶段合并验证。证据不足可说明未知、影响及最小验证办法，暂不列计划。
- 缺项时要求在原授权内只读补查。宿主标记已续答后仍不合格则告警，不循环追问。不能撤回已显示的回答。规则匹配可能误判，无法保证语义、相关性或完整性，不能替代独立测试和只读审查。

SQLite 临时状态位于 `%TEMP%\JobPilot\plan-guard.sqlite3`，仅保存会话、轮次、路径和文件内容的摘要、类别、时间及状态标志。新请求清理超过 24 小时的记录。只有明确写出“复用上轮依据”等说明，才接受同会话已结束轮次且内容仍匹配的证据。需求和生效配置是否变化仍需自行核实。

## 本机托管

本机策略 allow_managed_hooks_only 为 true，项目级配置会被跳过。仓库的 managed-hooks.json 是安装源，避免与系统副本重复加载。管理员核验两个文件后，将脚本复制为 `C:\ProgramData\OpenAI\Codex\jobpilot_plan_guard.py`，再将事件配置复制为同目录的 `hooks.json`。使用受保护的 C:\Python314\python.exe 和绝对路径。拒绝覆盖既有系统文件，不修改 requirements.toml 或个人信任设置。仓库更新不会自动改变系统副本。

安装后在新会话核对 hooks/list 的三个系统来源事件。用模拟任务检查缺证据会要求补查，有效计划能正常停止。其他仓库不能写入状态。卸载前逐一比对系统与仓库副本的 SHA-256，确认无他人改动且配置仅含本功能，再由管理员先移除配置后移除脚本。若已合并其他配置，只移除本功能条目。

[离线回归](../tests/test_plan_hooks.py)用虚构文件和事件运行 `uv run --locked pytest tests/test_plan_hooks.py`，不需要管理员权限。格式、静态和类型检查须显式包含 .codex/plan_guard.py。测试不写系统配置，不能证明当前桌面会话已加载。
