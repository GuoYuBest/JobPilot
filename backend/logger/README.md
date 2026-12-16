# 后端日志

[日志管理模块](log_manager.py)使用 Python `logging` 管理进程内唯一的 `jobpilot` 日志通道。控制台和文件使用同一套脱敏格式。按模块调用 `get_logger` 取得子日志器，同名调用复用同一个实例，不改动根日志器。

## 启动和调用

后端启动时调用一次 `get_settings()`。配置加载完成后会启用控制台和文件输出。请求或任务入口建立 `request_context()`，嵌套调用和异步任务会沿用当前标识。退出作用域时自动恢复外层标识。

```python
from backend.config import get_settings
from backend.logger import get_logger, log_operation, request_context

settings = get_settings()
logger = get_logger("jobs")
with request_context():
    with log_operation(logger, "演示岗位统计") as stats:
        stats["记录数"] = 0
```

示例日志如下。

```text
2026-12-16 08:00:00 | INFO | jobs | request_id=demo | 演示岗位统计完成 | 记录数=0 | 耗时 0.12 ms
```

| 等级 | 使用场景 |
| --- | --- |
| DEBUG | 按 ID 查询、分页、连接复用和释放等调试细节 |
| INFO | 配置加载、连接检查、集合初始化、增删改、检索结果与耗时 |
| WARNING | 已知参数错误、重复新增、连接配置冲突和文件日志降级 |
| ERROR | 数据库故障、写入核对失败、检索异常 |
| CRITICAL | 启动时配置无法读取或校验失败，后端无法启动 |

`log_operation` 使用 `time.perf_counter()` 统计配置加载、数据库读写等没有 LangChain 运行记录的操作。通过 `expected` 声明预期异常，其余异常默认记录为 ERROR 并保留脱敏调用栈。两类异常都会原样抛出。事件名和统计字段名用固定文本，统计值限整数及布尔值。

## 输出与保留

在 [settings.json](../config/settings.json) 中修改 `logging`。开发环境默认 DEBUG，生产环境默认 INFO，显式指定的等级优先。默认文件为 `~/.jobpilot/logs/jobpilot.log`。按本机自然日轮转，午夜后第一条日志触发归档，名称为 `jobpilot.log.YYYY-MM-DD`。初始化和轮转时清理过期归档，默认保留含当天在内的 30 天。

文件轮转使用标准库 `TimedRotatingFileHandler`。它按备份数量清理，项目按归档日期清理，停机或无日志的日期也计入保留期。请求标识使用 `ContextVar`，以便同一次 Web 请求内的配置、数据库和 LangChain 操作共用标识。

日志目录不可写时保留控制台输出。进程结束可调用 `shutdown_logging()` 释放文件。当前按单进程写文件设计，多进程部署应使用独立日志目录或集中采集，避免多个进程同时轮转同一文件。

## LangChain 与隐私

[LangChain 运行监听器](langchain_listener.py)通过 [Runnable.with_listeners](https://reference.langchain.com/python/langchain-core/runnables/base/Runnable/with_listeners) 接收运行记录，直接将 `run.latency` 从秒换算为毫秒。将 `on_end`、`on_error` 绑定到 `log_run` 即可。数据库的 `store.as_retriever(embeddings)` 已绑定回调，同一次检索禁止再套用 `log_operation` 计时。

[岗位检索](../retrieval/README.md)仅在已绑定该回调的同步 `invoke` 内使用 `use_error_listener()`。这段调用内嵌入成功仍记录推理耗时，异常交由检索监听器统一记录，避免输出两份调用栈。作用域通过 `ContextVar` 隔离。直接调用[本机嵌入](../embedding/README.md)仍由 `log_operation` 记录加载、推理及异常。

只记录操作类型、结果、计数与耗时。异常栈保留文件名、行号、函数名和异常类型，省略异常原文、源码与局部变量。禁止传入用户正文、模型输入输出、原始请求、凭据和数据库载荷。

控制台和文件先遮盖完整网址、手机号、邮箱、验证码、Cookie 及含短凭据的字段，再用 LangSmith 的 `create_secret_anonymizer()` 识别独立出现的密钥和令牌。先处理完整字段可以避免仅遮盖其中的密钥而留下查询参数。脱敏器在进程内创建一次，本地处理，不会启用远程追踪。脱敏无法识别任意业务正文，调用方仍须限制传入内容。
