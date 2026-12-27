# 工作台角色提示词

- [总控提示词](pilot.md)用于只读流程判断和规划复核。[Python 加载入口](pilot.py)读取正文，角色装配再拼接[公共规则](shared_rules.py)。
- [项目经理提示词](pilot-manager.md)定义意图理解、需求说明、任务拆分和提交前自检。[同步命令](sync_pilot_manager.py)将正文写入 [Codex 原生角色配置](../pilot-manager.toml)的 `developer_instructions`。

## 维护方式

维护时编辑对应的 Markdown。更新项目经理正文后，在项目根目录执行同步，再用只读模式检查生成结果。

```powershell
uv run --locked python -m workbench.agents.prompts.sync_pilot_manager
uv run --locked python -m workbench.agents.prompts.sync_pilot_manager --check
```

原生项目经理及 Pilot 的交接流程见[角色说明](../README.md)。
