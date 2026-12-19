"""工作台共用一个 LangChain 入口，运行后端仅由本次宿主请求选择。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property
from typing import Any, override

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatResult
from langchain_core.runnables import ensure_config

from backend.config import AgentProvider as AgentProvider
from backend.config import DevelopmentSettings
from workbench.agents import Role
from workbench.logger import is_current_request

from .codex_model import CodexChatModel
from .codex_workspace import in_evaluation
from .gemma_agent import run_gemma

_active: ContextVar[tuple[AgentProvider, str, tuple[str, ...]]] = ContextVar("jobpilot_agent")


@contextmanager
def agent_session(
    provider: AgentProvider, request_id: str, test_targets: tuple[str, ...]
) -> Iterator[None]:
    """跨分类和角色绑定同一后端。丢失上下文时禁止回落到默认模型。"""
    if provider not in ("codex", "gemma") or not is_current_request(request_id):
        raise ValueError("Agent 请求无效")
    token = _active.set((provider, request_id, test_targets))
    try:
        yield
    finally:
        _active.reset(token)


class AgentModel(BaseChatModel):
    """分类器和每个角色各绑定一个实例。只在外层生成 LangChain 调用事件。"""

    settings: DevelopmentSettings
    role: Role | None = None

    @cached_property
    def codex(self) -> CodexChatModel:
        return CodexChatModel(settings=self.settings, role=self.role, cache=False)

    @property
    @override
    def _llm_type(self) -> str:
        return "jobpilot-agent"

    @override
    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        provider, request_id, test_targets = _active.get()
        config = ensure_config().get("configurable", {})
        if request_id != config.get("jobpilot_request_id") or not is_current_request(request_id):
            raise RuntimeError("Agent 请求编号不一致")
        if provider == "codex":
            return self.codex._generate(messages, stop, run_manager, **kwargs)
        if stop or kwargs or self.cache is not False:
            raise ValueError("不支持的本机 Agent 参数")
        if in_evaluation():
            from workbench.evaluation.gp_agent import run_gp_role

            return run_gp_role(self.settings, self.role, request_id, messages)
        return run_gemma(self.settings, self.role, request_id, messages, test_targets)
