"""仅用于开发历史压缩的本机聊天模型。不接收开发角色、工具或写入授权。"""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from functools import cached_property
from threading import Lock
from typing import Any, override

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    get_buffer_string,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import ensure_config
from langsmith import tracing_context
from pydantic import Field, PrivateAttr

from backend.config import get_assist_llm
from backend.config.settings import LlmSettings
from workbench.logger import is_request_tracked
from workbench.workflow.intent.task_state import MonitoringInterruptedError, UnconfirmedResultError

from .gemma_client import invoke_gemma, open_gemma_client

_lock = Lock()
_users = 0


class LocalSummaryModel(BaseChatModel):
    """与开发调用共享日志生命周期，仅保留本机客户端和不可变连接配置。"""

    check_cancellation: Callable[[str], None] = Field(exclude=True)
    is_gemma: bool = False
    _resources: ExitStack = PrivateAttr(default_factory=ExitStack)
    _client: BaseChatModel | None = PrivateAttr(default=None)

    @property
    @override
    def _llm_type(self) -> str:
        return "local-history-summary"

    @cached_property
    def settings(self) -> LlmSettings:
        return get_assist_llm("summary")

    @property
    def output_limit(self) -> int:
        # 还需留出下批父摘要（每字符最多 4 字节）、新原文和模板的空间。
        return self.settings.num_ctx // 6

    @property
    def input_bytes(self) -> int:
        # 按 UTF-8 字节保守计量本机输入，预留生成空间和 Ollama 聊天模板开销。
        return self.settings.num_ctx - self.output_limit - 256

    def _get_client(self) -> BaseChatModel:
        from backend.llm.ollama_client import create_ollama

        with _lock:
            if self._client is None:
                if self.is_gemma:
                    self._client = self._resources.enter_context(open_gemma_client(self.settings))
                    return self._client
                with ExitStack() as resources:
                    self._client = create_ollama(self.settings, resources)
                    self._resources.enter_context(resources.pop_all())
            return self._client

    @override
    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        config = ensure_config().get("configurable", {})
        request_id = config.get("jobpilot_request_id")
        if (
            not isinstance(request_id, str)
            or config.get("jobpilot_phase") != "summary"
            or config.get("jobpilot_execution_role") is not None
            or self.cache is not False
            or stop
            or len(messages) < 2
            or not isinstance(messages[0], SystemMessage)
            or len(get_buffer_string(messages, format="xml").encode()) > self.input_bytes
        ):
            raise ValueError("无法核实本机只读摘要输入")
        self.check_cancellation(request_id)
        if not is_request_tracked(request_id):
            raise MonitoringInterruptedError("无法核对本次开发流程记录")
        # 历史中所有角色均作为待处理文本，避免末条助手答复变成续写前缀。
        source = HumanMessage(get_buffer_string(messages[1:], format="xml"))
        settings = self.settings
        options = {
            "num_ctx": settings.num_ctx,
            "num_predict": self.output_limit,
            "temperature": settings.temperature,
        }
        client = self._get_client()
        try:
            if self.is_gemma:
                result = invoke_gemma(
                    client,
                    settings,
                    [messages[0], source],
                    schema=None,
                    output_limit=self.output_limit,
                )
            else:
                result = client.invoke(
                    [messages[0], source], config={"callbacks": []}, options=options
                )
        except Exception:
            raise UnconfirmedResultError("本机摘要未取得确认结果，已停止，勿重试。") from None
        info = result.response_metadata
        if (
            not isinstance(result, AIMessage)
            or info.get("done") is not True
            or info.get("done_reason") != "stop"
            or info.get("model", info.get("model_name")) != settings.model
        ):
            raise UnconfirmedResultError("本机摘要模型或结束状态无法核实，已停止。")
        return ChatResult(generations=[ChatGeneration(message=result)])


_active: LocalSummaryModel | None = None


@contextmanager
def open_local_summary(
    check_cancellation: Callable[[str], None], *, is_gemma: bool = False
) -> Iterator[LocalSummaryModel]:
    """按进程共享开发摘要客户端，首次实际推理才创建，最后一位调用者退出时释放。"""
    global _active, _users
    if is_gemma:
        # 同次压缩锁定摘要映射。连接由 Gemma 的进程级连接池按配置共享。
        model = LocalSummaryModel(check_cancellation=check_cancellation, cache=False, is_gemma=True)
        with model._resources, tracing_context(enabled=False):
            yield model
        return
    with _lock:
        if _active is None:
            _active = LocalSummaryModel(check_cancellation=check_cancellation, cache=False)
        shared = _active
        _users += 1
    try:
        with tracing_context(enabled=False):
            yield shared
    finally:
        with _lock:
            _users -= 1
            if _users == 0:
                _active = None
                shared._resources.close()
