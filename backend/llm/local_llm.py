"""本机聊天模型的同步调用、输出校验与进程内共享。"""

import json
import logging
from collections.abc import Generator, Iterator
from contextlib import ExitStack, contextmanager
from threading import Lock
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.prompt_values import PromptValue
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import Runnable, RunnableGenerator
from langchain_core.tracers.schemas import Run
from langsmith import tracing_context
from pydantic import BaseModel, ValidationError

from backend.config import Settings
from backend.config.settings import LlmSettings
from backend.logger import get_logger, log_operation, log_run

from .ollama_client import LlmUnavailableError, create_ollama

_logger = get_logger("llm")
_PROMPT = ChatPromptTemplate.from_messages([("human", "{prompt}")])
_SYSTEM_PROMPT = ChatPromptTemplate.from_messages([("system", "{system}"), ("human", "{prompt}")])


class LlmOutputError(RuntimeError):
    """服务已返回内容，但输出为空、截断或不符合指定的结构。"""


def _prepare_prompt(prompt: str, system: str | None) -> tuple[ChatPromptTemplate, dict[str, str]]:
    if not isinstance(prompt, str) or not prompt.strip():
        _logger.warning("模型输入为空或类型错误")
        raise ValueError("prompt 必须是非空文本")
    if system is None:
        return _PROMPT, {"prompt": prompt}
    if not isinstance(system, str) or not system.strip():
        _logger.warning("模型系统指令为空或类型错误")
        raise ValueError("system 必须是非空文本或 None")
    return _SYSTEM_PROMPT, {"prompt": prompt, "system": system}


def _check_completion(message: AIMessage) -> bool:
    metadata = message.response_metadata
    reason = metadata.get("done_reason") or metadata.get("finish_reason")
    if reason and reason != "stop":
        raise LlmOutputError("模型输出被截断或异常终止")
    if metadata.get("done", reason == "stop") is not True:
        return False
    # 只读 LangChain 标准用量和 Ollama 提供的纳秒统计，缺失时不推算。
    stats = []
    usage = message.usage_metadata
    if usage is not None:
        inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
        if type(inputs) is int and type(outputs) is int and min(inputs, outputs) >= 0:
            stats.append(f"输入词元={inputs} | 输出词元={outputs}")
    for key, label in (
        ("load_duration", "加载"),
        ("prompt_eval_duration", "输入处理"),
        ("eval_duration", "生成"),
    ):
        duration_ns = metadata.get(key)
        if type(duration_ns) is int and 0 <= duration_ns < 2**63:
            stats.append(f"{label}耗时 {duration_ns / 1_000_000:.2f} ms")
    if stats:
        _logger.info("Ollama 模型推理统计 | %s", " | ".join(stats))
    return True


def _read_text(messages: Iterator[AIMessage]) -> Iterator[str]:
    has_text = False
    is_finished = False
    for message in messages:
        if is_finished and message.text:
            raise LlmOutputError("模型在结束标记后仍返回内容")
        is_finished = is_finished or _check_completion(message)
        text = message.text
        if text:
            has_text = has_text or bool(text.strip())
            yield text
    if not is_finished:
        raise LlmUnavailableError("未收到 Ollama 结束标记，结果不完整")
    if not has_text:
        raise LlmOutputError("模型未返回有效文本")


def _structured_chain[T: BaseModel](
    model: BaseChatModel, template: ChatPromptTemplate, schema: type[T], expected_model: str | None
) -> Runnable[dict[str, str], T]:
    def validate_response(response: dict[str, Any] | BaseModel) -> T:
        if not isinstance(response, dict) or not isinstance(raw := response.get("raw"), AIMessage):
            raise LlmOutputError("缺少结构化输出的原始响应")
        if not _check_completion(raw):
            raise LlmUnavailableError("未收到 Ollama 结束标记，结果不完整")
        if expected_model is not None and raw.response_metadata.get("model") != expected_model:
            raise LlmOutputError("无法核实本机模型标识")
        parsed = response.get("parsed")
        if response.get("parsing_error") is not None or not isinstance(parsed, schema):
            raise LlmOutputError("模型输出不符合指定的结构")
        # LangChain 解析器可自动补齐部分 JSON，完整响应不能依赖这种修复。
        try:
            json.loads(raw.text)
        except ValueError:
            raise LlmOutputError("模型未返回完整 JSON") from None
        return parsed

    output = model.with_structured_output(schema, method="json_schema", include_raw=True)
    return (template | output | validate_response).with_listeners(on_end=log_run, on_error=log_run)


@contextmanager
def _inference() -> Iterator[None]:
    with tracing_context(enabled=False):
        try:
            yield
        except (LlmOutputError, LlmUnavailableError):
            raise
        except (OutputParserException, ValidationError):
            raise LlmOutputError("模型响应格式无效") from None
        except Exception:
            raise LlmUnavailableError("本机模型调用失败，请检查 Ollama 服务、模型和超时") from None


class LocalLlm:
    """由 open_llm 管理。不保存调用方的提示词、响应、结构类型或请求上下文。"""

    def __init__(self, settings: LlmSettings) -> None:
        self._settings = settings
        self._lock = Lock()
        with ExitStack() as resources:
            self._model: BaseChatModel | None = create_ollama(settings, resources)
            self._resources = resources.pop_all()

    def _release(self) -> None:
        with self._lock:
            self._model = None
            self._resources.close()

    def _require_model(self) -> BaseChatModel:
        if self._model is None:
            raise LlmUnavailableError("本机模型客户端已释放，请重新打开")
        return self._model

    def invoke(self, prompt: str, *, system: str | None = None) -> str:
        """返回完整文本。输入只作为模板变量传递。"""
        template, values = _prepare_prompt(prompt, system)
        with self._lock, _inference():
            chain = template | self._require_model() | RunnableGenerator(_read_text)
            return chain.with_listeners(on_end=log_run, on_error=log_run).invoke(values)

    def stream(self, prompt: str, *, system: str | None = None) -> Generator[str]:
        """逐块返回文本。仅正常迭代结束表示结果完整，提前停止时调用 close()。"""
        template, values = _prepare_prompt(prompt, system)
        is_complete = False

        def stream_text(prompts: Iterator[PromptValue]) -> Iterator[str]:
            nonlocal is_complete
            # LangChain 在取消时会继续消费当前步骤的输入以完成追踪。
            # 让该步骤只接收一个模板结果，避免继续读取已取消的服务响应。
            yield from _read_text(self._require_model().stream(next(prompts)))
            is_complete = True

        def log_end(run: Run) -> None:
            if is_complete:
                log_run(run)
            else:
                _logger.debug("本机模型流已取消")

        with self._lock, _inference():
            chain = template | RunnableGenerator(stream_text)
            chunks = chain.with_listeners(on_end=log_end, on_error=log_run).stream(values)
        # 不跨 yield 持有推理锁或改变调用方的追踪上下文。
        try:
            while True:
                with self._lock, _inference():
                    self._require_model()
                    chunk = next(chunks, None)
                if chunk is None:
                    return
                yield chunk
        finally:
            if isinstance(chunks, Generator):
                with self._lock, _inference():
                    chunks.close()

    def invoke_structured[T: BaseModel](
        self,
        prompt: str,
        schema: type[T],
        *,
        system: str | None = None,
        verify_model: bool = False,
    ) -> T:
        """按后端给定的 Pydantic 模型校验，失败时不重试、不返回原文。"""
        template, values = _prepare_prompt(prompt, system)
        if not isinstance(schema, type) or not issubclass(schema, BaseModel) or schema is BaseModel:
            _logger.warning("结构化输出类型无效")
            raise ValueError("schema 必须是 Pydantic 模型类")
        with self._lock, _inference():
            expected = self._settings.require_ollama() if verify_model else None
            chain = _structured_chain(self._require_model(), template, schema, expected)
            return chain.invoke(values)


_lock = Lock()
_active: LocalLlm | None = None
_users = 0


@contextmanager
def open_llm(settings: Settings) -> Iterator[LocalLlm]:
    """相同配置复用一个客户端，最后一个使用者退出时关闭连接。"""
    global _active, _users
    with _lock:
        if _active is None:
            with log_operation(_logger, "本机模型客户端初始化", expected=(ValueError,)):
                _active = LocalLlm(settings.llm)
        elif _active._settings != settings.llm:
            _logger.warning("本机模型配置冲突，拒绝复用")
            raise RuntimeError("活动模型配置不同，请在所有使用者退出后切换")
        else:
            _logger.debug("复用本机模型客户端")
        shared = _active
        _users += 1
    try:
        yield shared
    finally:
        with _lock:
            _users -= 1
            if _users == 0:
                _active = None
                with log_operation(_logger, "释放本机模型客户端", level=logging.DEBUG):
                    shared._release()
