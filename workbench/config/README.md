# 工作台配置

[工作台目录](../README.md) · [开发配置](../../backend/config/README.md#开发专用-codex)

工作台模型、检索、工具、监测及日志的参数由[统一配置模块](../../backend/config/README.md)加载与校验。开发入口通过 `get_development_settings()` 读取开发配置。

[源码路径](source_paths.py)统一声明工具和点名检索使用的模块范围、评测目录中允许读取的五个业务文件及历史快照的目录识别规则。宿主仍须核对 Git 清单、权限及文件身份。这里不复制配置或存放凭据。配置不能替代单次任务授权。
