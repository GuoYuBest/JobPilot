"""工作台本机 Gemma 客户端与独立角色的单次调用。"""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from threading import Lock
from typing import Any

from langchain_core.globals import get_debug, get_verbose
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langsmith import tracing_context

from backend.config.settings import LlmSettings
from workbench.capture import decisions


@dataclass
class _Client:
    model: BaseChatModel
    resources: ExitStack
    users: int = 0


_lock = Lock()
_clients: dict[LlmSettings, _Client] = {}


def _require_gemma(settings: LlmSettings) -> str:
    name = settings.require_gemma()
    if get_debug() or get_verbose():
        raise ValueError("仅允许关闭调试的本机 Gemma")
    return name


def _acquire_client(settings: LlmSettings) -> _Client:
    from backend.llm.ollama_client import create_ollama

    _require_gemma(settings)
    with _lock:
        active = _clients.get(settings)
        if active is None:
            with ExitStack() as resources:
                client = create_ollama(settings, resources)
                active = _Client(client, resources.pop_all())
                _clients[settings] = active
        active.users += 1
        return active


@contextmanager
def open_gemma_client(settings: LlmSettings) -> Iterator[BaseChatModel]:
    """同一配置只共享存活的客户端。调用方异常原样传出，初始化或关闭错误不含原文。"""
    try:
        active = _acquire_client(settings)
    except Exception:
        active = None
    if active is None:
        raise RuntimeError("本机 Gemma 客户端初始化失败")
    try:
        yield active.model
    finally:
        with _lock:
            active.users -= 1
            if not active.users:
                del _clients[settings]
                try:
                    active.resources.close()
                except Exception:
                    raise RuntimeError("本机 Gemma 客户端关闭失败") from None


def _request_gemma(
    client: BaseChatModel,
    messages: list[BaseMessage],
    num_ctx: int,
    schema: dict[str, Any] | None,
    output_limit: int,
) -> AIMessage:
    with tracing_context(enabled=False):
        if (
            (prefix := decisions.pending_reference())
            and len(messages) == 2
            and isinstance(messages[0], SystemMessage)
            and isinstance(messages[1], HumanMessage)
            and isinstance(messages[0].content, str)
            and isinstance(messages[1].content, str)
        ):
            # 历史消息已转成 XML，按最终发送字节判断。不得为参考挤掉正文或输出预算。
            system = prefix + messages[0].content
            size = len(system.encode()) + len(messages[1].content.encode())
            if size + 256 + output_limit <= num_ctx:
                messages = [messages[0].model_copy(update={"content": system}), messages[1]]
        decisions.invoking(messages, schema)
        result = client.invoke(
            messages,
            config={"callbacks": []},
            stream=False,
            reasoning=False,
            format=schema,
            options={"num_ctx": num_ctx, "num_predict": output_limit, "temperature": 0},
        )
        decisions.received(result)
        return result


def _read_gemma_text(result: AIMessage, name: str) -> str:
    meta = result.response_metadata
    # 先核实来源，即使答复还存在截断等问题，也不能归入配置模型的纠正样本。
    if meta.get("model") != name or meta.get("model_name", name) != name:
        decisions.check("model")
        raise ValueError
    if meta.get("done_reason") == "length":
        decisions.check("truncated")
        raise ValueError
    if (
        type(result) is not AIMessage
        or meta.get("done") is not True
        or meta.get("done_reason") != "stop"
    ):
        raise ValueError
    if (
        result.tool_calls
        or result.invalid_tool_calls
        or result.additional_kwargs.get("tool_calls")
        or result.additional_kwargs.get("reasoning_content")
    ):
        decisions.check("unexpected")
        raise ValueError
    if not isinstance(result.content, str):
        raise ValueError
    if not result.content.strip():
        decisions.check("empty")
        raise ValueError
    return result.content


def _check_usage(result: AIMessage, num_ctx: int, output_limit: int) -> None:
    meta = result.response_metadata
    usage = result.usage_metadata
    if not usage:
        raise ValueError
    inputs, outputs, total = usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]
    if (
        any(type(value) is not int or value <= 0 for value in (inputs, outputs, total))
        or total != inputs + outputs
        or outputs > output_limit
        or total > num_ctx
    ):
        raise ValueError
    for key, count in (("prompt_eval_count", inputs), ("eval_count", outputs)):
        if key in meta and (type(meta[key]) is not int or meta[key] != count):
            raise ValueError


def invoke_gemma(
    client: BaseChatModel,
    settings: LlmSettings,
    messages: list[BaseMessage],
    *,
    schema: dict[str, Any] | None,
    output_limit: int,
) -> AIMessage:
    """仅使用当前配置打开的客户端推理一次。角色层核实输入预算及返回结构。"""

    try:
        name = _require_gemma(settings)
        with _lock:
            if _clients[settings].model is not client:
                raise ValueError
        # config.callbacks 不会覆盖实例上的回调。
        if client.callbacks or client.verbose:
            raise ValueError
        if type(output_limit) is not int or not 0 < output_limit < settings.num_ctx:
            raise ValueError

        def request_checked() -> AIMessage:
            # 校验与计量也必须在本次请求的隔离上下文内，避免改写外层失败类别。
            result = _request_gemma(client, messages, settings.num_ctx, schema, output_limit)
            _read_gemma_text(result, name)
            _check_usage(result, settings.num_ctx, output_limit)
            if result.usage_metadata:
                decisions.check("response", tokens=result.usage_metadata["total_tokens"])
            return result

        return decisions.isolated(request_checked)
    except Exception:
        pass
    raise RuntimeError("本机 Gemma 调用失败或响应不完整")
