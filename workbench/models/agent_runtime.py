"""工作台共用一个 LangChain 入口，运行后端仅由本次宿主请求选择。"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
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
from workbench.workflow.agent_settings import RoleEffort

from .codex_model import CodexChatModel
from .codex_workspace import evaluation_root, in_evaluation
from .gemma_agent import run_gemma


@dataclass(frozen=True, slots=True)
class EvaluationPolicy:
    """由隔离评测入口提供的角色范围及调用约束。"""

    root: Path
    roles: frozenset[Role]
    bind: Callable[[object, str, AgentProvider, bool], bool]
    run_local: Callable[[DevelopmentSettings, Role | None, str, list[BaseMessage]], ChatResult]


_evaluation_policy: ContextVar[EvaluationPolicy | None] = ContextVar(
    "evaluation_execution_policy", default=None
)


@contextmanager
def evaluation_policy(policy: EvaluationPolicy) -> Iterator[None]:
    if _evaluation_policy.get() is not None:
        raise ValueError("同一评测上下文只能绑定一种执行策略")
    token = _evaluation_policy.set(policy)
    try:
        yield
    finally:
        _evaluation_policy.reset(token)


def bind_evaluation_request(
    text: object, request_id: str, provider: AgentProvider, execute: bool
) -> EvaluationPolicy | None:
    policy = _evaluation_policy.get()
    if policy is not None and (
        policy.root != evaluation_root()
        or not is_current_request(request_id)
        or not policy.bind(text, request_id, provider, execute)
    ):
        raise ValueError("无法核对本次评测执行策略")
    return policy


@dataclass(frozen=True, slots=True)
class PilotConfiguration:
    """本轮可信宿主提供的任务配置，不含提示词正文。"""

    revision: int
    effort: RoleEffort | None
    model: str | None


@dataclass(frozen=True, slots=True)
class _AgentRequest:
    provider: AgentProvider
    request_id: str
    test_targets: tuple[str, ...]
    settings: DevelopmentSettings
    trial: EvaluationPolicy | None
    pilot_configuration: PilotConfiguration | None


_active: ContextVar[_AgentRequest] = ContextVar("jobpilot_agent")


@contextmanager
def agent_session(
    provider: AgentProvider,
    request_id: str,
    test_targets: tuple[str, ...],
    settings: DevelopmentSettings,
    trial: EvaluationPolicy | None,
    *,
    pilot_configuration: PilotConfiguration | None = None,
) -> Iterator[None]:
    """跨分类和角色绑定同一后端。丢失上下文时禁止回落到默认模型。"""
    if provider not in ("codex", "gemma") or not is_current_request(request_id):
        raise ValueError("Agent 请求无效")
    if pilot_configuration is not None and (provider != "codex" or trial or in_evaluation()):
        raise ValueError("角色配置仅可用于日常 Pilot 请求")
    token = _active.set(
        _AgentRequest(provider, request_id, test_targets, settings, trial, pilot_configuration)
    )
    try:
        yield
    finally:
        _active.reset(token)


class AgentModel(BaseChatModel):
    """分类器和每个角色各绑定一个实例。只在外层生成 LangChain 调用事件。"""

    role: Role | None = None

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
        if self.role is not None and self.role is not Role.PILOT:
            raise ValueError("旧工作台角色已退役")
        request = _active.get()
        request_id = request.request_id
        config = ensure_config().get("configurable", {})
        if request_id != config.get("jobpilot_request_id") or not is_current_request(request_id):
            raise RuntimeError("Agent 请求编号不一致")
        if request.provider == "codex":
            pilot_configuration = request.pilot_configuration
            if pilot_configuration is not None and self.role is not Role.PILOT:
                raise ValueError("不能将 Pilot 配置传给其他角色")
            model = CodexChatModel(
                settings=request.settings,
                role=self.role,
                cache=False,
                pilot_effort=pilot_configuration.effort if pilot_configuration else None,
                pilot_model=pilot_configuration.model if pilot_configuration else None,
            )
            result = model._generate(messages, stop, run_manager, **kwargs)
            if pilot_configuration is not None and pilot_configuration.effort is not None:
                from workbench.logger.llm_log import log_pilot_role_settings

                log_pilot_role_settings(
                    request_id,
                    "pilot",
                    pilot_configuration.revision,
                    pilot_configuration.effort,
                )
            return result
        if stop or kwargs or self.cache is not False:
            raise ValueError("不支持的本机 Agent 参数")
        if in_evaluation():
            trial = request.trial
            if (
                trial is None
                or trial is not _evaluation_policy.get()
                or trial.root != evaluation_root()
            ):
                raise ValueError("当前评测未提供本机角色调用")
            return trial.run_local(request.settings, self.role, request_id, messages)
        return run_gemma(request.settings, self.role, request_id, messages, request.test_targets)
