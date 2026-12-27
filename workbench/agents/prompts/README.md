# 工作台角色提示词

[Pilot](pilot.py) 负责只读流程决策及规划复核。角色装配复用[公共规则](shared_rules.py)。原生项目经理的提示词位于上一级的 [pilot-manager.toml](../pilot-manager.toml)，由项目 Codex 配置按名加载。

## 维护方式

旧角色的身份和回执约束保留供工作台历史解析。原生项目经理及 Pilot 的当前交接流程见[角色说明](../README.md)。
