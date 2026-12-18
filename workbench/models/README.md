# 模型接入

[工作台目录](../README.md) · [本机辅助模型调用](../../core/roles/query_features.py)和 [Codex 适配器](../../core/development/codex_model.py)

集中管理工作台的模型客户端、调用和结构化输出，区分模型不可用、响应无效和有效空结果。

调用方核实输出与任务的关联。模型不能决定权限、启动工具或修改任务状态。
