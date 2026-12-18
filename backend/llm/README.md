# 本机大语言模型

[open_llm](local_llm.py) 为后端提供同步文本、流式文本和 Pydantic 结构化输出。服务只调用已部署的本机 Ollama，不下载模型、不读取简历、不执行工具或联系招聘方。模型输出仅供建议或草稿使用，调用方负责检查业务事实和证据。

## 本机准备

使用项目的锁定环境和[后端配置](../config/README.md)。在启动 Ollama 服务前设置 `OLLAMA_NO_CLOUD=1`，确认服务端已关闭云功能，并用 `ollama list` 核对本机已有 `gemma4:12b`。本模块限制 HTTP 目标和常见云模型标识，无法从名称证明本机服务自定义别名的实际去向。请只连接受信任的本机服务。

Gemma 4 12B 用于[辅助任务](../../workbench/monitor/README.md#辅助任务)和[答题评测](../../workbench/monitor/README.md#本机三模型对比)。各类辅助任务可以[单独指定模型](../config/README.md#本地辅助任务)。网页使用 `open_llm` 的结构化调用。超预算历史摘要复用 `create_ollama` 与原有开发日志、摘要版本和分段机制。配置预览和客户端共用 `LlmSettings.require_ollama` 校验。代码编写、修改、测试和审查由 Codex 完成，模型建议不构成执行授权。

[系统设置](../../workbench/monitor/README.md#系统设置)通过 `list_chat_models()` 读取本机 Ollama 的 `/api/tags` 和 `/api/show`，仅展示支持 `completion` 的本地模型。LangChain 的聊天接口不提供本机清单，锁定的 Ollama SDK 清单类型未保留远端来源字段，因此沿用项目的 HTTPX 客户端方案，关闭环境代理和重定向，核对来源及能力。空清单和服务故障分别返回空列表和 `LlmUnavailableError`。这个操作不发起推理。

配置读取和客户端创建均不探测模型。首次调用才向 Ollama 请求推理，服务可能在此时加载权重。网页辅助使用 `invoke_structured(..., verify_model=True)` 核对 Ollama 回执中的模型名，缺失或不一致时丢弃结果。这只能核实名称，无法验证权重内容。应用可保持外层上下文，重叠使用相同 `settings.llm` 时共享客户端。不同配置同时使用会抛出 `RuntimeError`。最后一个使用者退出时等待当前推理或流读取结束，关闭连接池并使旧句柄失效。权重在显存中保留多久由 Ollama 服务管理。

## 调用示例

以下示例会请求本机服务，仅使用虚构输入。系统指令与结构类型由后端提供，用户文本通过模板变量传入。

```python
from contextlib import closing

from pydantic import BaseModel, ConfigDict

from backend.config import get_settings
from backend.llm import open_llm
from backend.logger import request_context


class Answer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    answer: int


with request_context(), open_llm(get_settings()) as llm:
    text = llm.invoke("一加一等于几？", system="仅回答数字。")
    with closing(llm.stream("请列出三个偶数。")) as chunks:
        streamed = "".join(chunks)
    result = llm.invoke_structured("计算一加一，将整数结果填入 answer。", Answer)
    assert text.strip() and streamed.strip() and result.answer == 2
```

| 情况 | 接口行为 |
| --- | --- |
| 空白输入、无效的系统指令、非 Pydantic 类型、本机配置不完整 | 抛出 `ValueError`，不请求推理 |
| 服务或模型不可用、超时、未收到结束标记、使用已释放的句柄 | 抛出 `LlmUnavailableError`，不重试或切换模型 |
| 仅返回空白、达到生成长度上限、JSON 残缺或结构校验失败 | 抛出 `LlmOutputError`，不返回原文作为替代 |
| 提前停止流或中途异常 | 已收到的片段只供预览。完整消费至正常结束后才可使用最终结果，提前停止用 `closing` 关闭 |

## 复用和边界

- [客户端](ollama_client.py)通过 LangChain 的 `init_chat_model(model_provider="ollama")` 加载官方 `langchain-ollama` 的 `ChatOllama`。禁用模型缓存、初始化探测、环境代理和重定向。集成未提供统一的同步资源释放接口，通过 `_client._client` 和 `_async_client._client` 管理 HTTPX 连接池。升级时须重新验证这些接口。
- [调用链](local_llm.py)复用 `ChatPromptTemplate`、LCEL、`AIMessage.text` 和 `with_structured_output(method="json_schema", include_raw=True)`。官方解析器可补齐残缺 JSON，因此另外检查原始 JSON 是否完整、是否收到正常结束标记和返回类型是否匹配。字段约束由调用方的 Pydantic 模型定义。
- 通过 `RunnableGenerator` 流式处理模型响应。`langchain-core` 1.9.5 的转换步骤在关闭时会读完该步骤的输入以完成追踪，因此让流式步骤只接收一个渲染后的提示，取消时不再继续消费模型响应。调用线程在等待下一块时才持锁，不在用户处理片段期间持锁。
- 使用 `tracing_context(enabled=False)` 关闭远程追踪。`with_listeners` 复用[统一日志](../logger/README.md)的 `log_run` 记录整条链的耗时和异常。按服务实际返回的 `usage_metadata` 和纳秒统计记录输入、输出词元数及加载、输入处理和生成时间，缺失字段不补零。日志不输出提示词、生成内容或服务错误原文。

## 验证

[离线测试](../../tests/test_local_llm.py)使用模拟聊天模型。安装官方集成后，另用模拟 HTTP 响应验证实际序列化和解析。运行方法见[测试目录](../../tests/README.md)。

GPU 由本机 Ollama 调度，客户端初始化成功不能证明 GPU 推理。真机验收时在[本机 BGE](../embedding/README.md) 的 `open_embeddings(settings)` 上下文内完成一次查询嵌入，保持该上下文并执行以上三种调用，再检查一次嵌入向量维度为 512。记录 BGE 的 CUDA 检查结果和 `ollama ps` 中目标模型的 `PROCESSOR`。仅目标模型显示 `100% GPU` 时可确认全部驻留 GPU，混合卸载、CPU 或未观察到的状态分别记录。
