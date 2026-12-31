# 工作台角色提示词

- [总控提示词](pilot.md)用于只读流程判断和规划复核。[Python 加载入口](pilot.py)读取正文，角色装配再拼接[公共规则](shared_rules.py)。
- [项目经理提示词](pilot-manager.md)定义意图理解、需求说明、任务拆分和提交前自检。[同步命令](sync_pilot_manager.py)将正文写入 [Codex 原生角色配置](../pilot-manager.toml)的 `developer_instructions`。

## 独立技术试点

默认仍用[五字段规划回执](../pilot_manager.py)。只有宿主明确指定技术试点的步骤和契约，才按[技术消息与回执](../technical_review.py)回复。工具保持关闭。消息构造函数不启动角色，不变更任务或授予权限。

1. 宿主应先确认评审者没参与起草、没看过提案。向 `first_message` 提供原目标、原验收项和核准的 JSON 资料。每个 K 编号对应一条必查路径及其来源，A 编号按原验收项顺序排列。宿主检查资料中没有待审答案。用 `parse_checklist` 核对独立清单，保留原件。若有 `gap`，先补证。
2. 宿主确认清单完整后，向 `second_message` 提供该清单、从 1 开始的版本号、本版 JSON 提案及资料。用 `parse_comparison` 核对逐项和 `global` 意见。宿主仍须另核身份、同号同版、逐项覆盖、依据、实际差异和权限。任何关键缺口都不能按通过处理。

复用 LangChain `PromptTemplate.format` 与现有 `render_role_schema`，把指令和 JSON 资料分开。LangChain 通用 JSON 解析器可补全截断内容，不能用于签收。沿用独立设计的 `parse_unique_json` 重名检查和 `parse_role_output` 严格校验，另查必查编号唯一性、缺口及全局意见。消息和回执分别限 32,768 和 16,384 字符，超限拒绝，不裁剪。[隔离测试](../../../tests/test_technical_review.py)核对输入边界和回执结构，不证明真实经理的判断质量。

## 维护方式

维护时编辑对应的 Markdown。更新项目经理正文后，在项目根目录执行同步，再用只读模式检查生成结果。

```powershell
uv run --locked python -m workbench.agents.prompts.sync_pilot_manager
uv run --locked python -m workbench.agents.prompts.sync_pilot_manager --check
```

原生项目经理及 Pilot 的交接流程见[角色说明](../README.md)。
