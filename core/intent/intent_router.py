"""校验全部候选角色后独立调用，任何角色都不作为默认接收者。"""

import logging
from collections.abc import Mapping, Sequence
from threading import Lock
from typing import Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, ConfigDict, Field, InstanceOf, TypeAdapter, ValidationError

from core.logger import get_request_id, is_request_tracked, log_event
from core.roles import ROLE_REGISTRY, ProjectContext, Role, get_agent

from .execution_report import ExecutionReport, ReuseReview
from .intent_recognition import Intent, IntentDecision, build_recognizer
from .work_plan import WorkProposal, is_plan_request

_NO_MATCH = "暂时找不到能处理这项需求的 Agent。"
_CLARIFY = "请说明具体需求和希望得到的结果。"
_EXECUTION_UNCONFIRMED = "执行结果未确认，可能已有部分改动。请先检查工作区，勿自动重试。"
_ROLE_MODELS = TypeAdapter(
    dict[Role, InstanceOf[BaseChatModel]], config=ConfigDict(hide_input_in_errors=True)
)


class RouteResult(BaseModel):
    """面向调用方的路由结果。只有 routed 表示所有选中角色都已答复。"""

    model_config = ConfigDict(frozen=True)
    status: Literal["routed", "clarify", "unsupported", "unavailable", "error"]
    message: str
    roles: tuple[Role, ...] = ()
    intent: Intent | None = None
    summary: str = ""
    request_id: str | None = None
    monitor_url: str | None = None
    reuse_reviews: dict[Role, ReuseReview] = Field(default_factory=dict)


def _read_execution_report(reply: str, role: Role) -> ExecutionReport:
    """识别执行受限、角色报告失败和无法确认结果三种情况。"""
    try:
        report = ExecutionReport.model_validate_json(reply)
    except ValidationError:
        log_event(
            "execution.invalid",
            "角色执行回执无效",
            role=role,
            level=logging.ERROR,
            exc_info=True,
        )
        return ExecutionReport(
            status="failed", message=f"执行回执或复用依据无效。{_EXECUTION_UNCONFIRMED}"
        )
    log_event(
        "execution.report",
        "角色执行回执",
        role=role,
        status=report.status,
        level={"completed": logging.INFO, "blocked": logging.WARNING, "failed": logging.ERROR}[
            report.status
        ],
    )
    return report


def _match_roles(decision: IntentDecision) -> tuple[Role, ...]:
    """先验证每一项再去重，防止错误能力或虚构角色被部分匹配掩盖。"""
    roles: dict[Role, None] = {}
    for target in decision.targets:
        try:
            role = Role(target.role)
        except ValueError:
            return ()
        entry = ROLE_REGISTRY.get(role)
        if entry is None or entry.capability != target.capability:
            return ()
        roles[role] = None
    return tuple(roles)


class IntentRouter:
    """识别模型只建议角色。实际调用使用原始消息和宿主提供的项目上下文。"""

    def __init__(self, model: BaseChatModel) -> None:
        self._model = model
        self._recognizer = build_recognizer(model)

    def route(
        self,
        text: str,
        *,
        history: Sequence[HumanMessage | AIMessage] = (),
        context: ProjectContext | None = None,
        role_models: Mapping[Role, BaseChatModel] | None = None,
        allow_execution: bool = False,
        expected_role: Role | None = None,
    ) -> RouteResult:
        """处理一条用户消息。历史属于当前请求，不写入单例。"""
        if not text.strip():
            log_event("intent.clarify", "请求为空，需要澄清")
            return RouteResult(status="clarify", intent="clarify", message=_CLARIFY)
        previous = []
        for item in history:
            if not isinstance(item, HumanMessage | AIMessage):
                raise ValueError("历史只接受用户和助手消息")
            # LangChain 可能为传入消息补充 ID，避免改变调用方保存的历史。
            previous.append(item.model_copy())
        if context is not None and not isinstance(context, ProjectContext):
            raise TypeError("请通过 ProjectContext 提供项目资料")
        models = None if role_models is None else _ROLE_MODELS.validate_python(role_models)

        request_id = get_request_id()
        try:
            decision = self._recognizer.invoke(
                {"text": text, "history": previous},
                config={"configurable": {"jobpilot_request_id": request_id}},
            )
        except Exception:
            # 链的错误已由开发日志监听器记录，不能把解析异常中的原文返回给用户。
            return RouteResult(status="error", message="暂时无法可靠识别需求，未调用角色。")

        intent = decision.intent
        roles = _match_roles(decision)
        can_clarify_without_role = intent == "clarify" and not decision.targets
        if intent == "unsupported" or (not roles and not can_clarify_without_role):
            log_event("intent.unsupported", "未匹配到可用角色")
            return RouteResult(status="unsupported", intent="unsupported", message=_NO_MATCH)
        if intent == "clarify" or decision.question:
            log_event("intent.clarify", "意图待澄清")
            return RouteResult(
                status="clarify", intent="clarify", message=decision.question or _CLARIFY
            )
        for role in roles:
            log_event("intent.matched", "已匹配候选角色", intent=intent, role=role)
        # 工作台约束只缩小允许范围。分类结果仍须通过角色注册表和下方的执行授权检查。
        is_analysis = is_plan_request(text)
        if (is_analysis and (roles != (Role.PROJECT_MANAGER,) or intent == "execution")) or (
            expected_role is not None
            and (
                roles != (expected_role,)
                or (intent == "execution") != ROLE_REGISTRY[expected_role].can_execute
            )
        ):
            log_event("intent.blocked", "工作台角色或操作不匹配", level=logging.WARNING)
            return RouteResult(
                status="unavailable",
                intent=intent,
                roles=roles,
                message="识别结果与工作台要求的角色或操作不符，未调用任何角色。",
            )
        if intent == "execution" and (
            allow_execution is not True
            or models is None
            or any(not ROLE_REGISTRY[role].can_execute for role in roles)
        ):
            log_event("intent.blocked", "本次请求或匹配角色没有执行权限", level=logging.WARNING)
            return RouteResult(
                status="unavailable",
                intent=intent,
                roles=roles,
                message="本次请求未授权执行，或有匹配角色只允许讨论。未调用任何角色。",
            )

        if models is not None and not all(role in models for role in roles):
            log_event("intent.unavailable", "未为全部匹配角色提供模型", level=logging.WARNING)
            return RouteResult(
                status="unavailable",
                intent=intent,
                roles=roles,
                message="部分匹配角色未配置模型，未调用任何角色。",
            )
        if intent == "execution" and not is_request_tracked(request_id):
            log_event("request.tracking.failed", "执行分派缺少本轮监测记录", level=logging.ERROR)
            return RouteResult(
                status="unavailable",
                intent=intent,
                roles=roles,
                message="无法核对本次 JobPilot 请求编号与开发日志，未调用任何角色。",
            )
        replies: list[str] = []
        reuse_reviews: dict[Role, ReuseReview] = {}
        try:
            agents = [
                get_agent(role, self._model if models is None else models[role]) for role in roles
            ]
            for role, agent in zip(roles, agents, strict=True):
                result = agent.invoke(
                    {"messages": [*previous, HumanMessage(content=text)]},
                    context=context,
                    config={
                        "configurable": {
                            "jobpilot_execution_role": role if intent == "execution" else None,
                            "jobpilot_request_id": request_id,
                            "jobpilot_work_plan": is_analysis,
                        }
                    },
                )
                answer = result["messages"][-1]
                reply = answer.text if isinstance(answer, AIMessage) else ""
                if is_analysis:
                    try:
                        proposal = WorkProposal.model_validate_json(reply)
                    except ValidationError:
                        log_event(
                            "agent.plan.failed",
                            "需求建议格式、验证依据或任务依赖无效",
                            role=role,
                            level=logging.ERROR,
                            exc_info=True,
                        )
                        return RouteResult(
                            status="error",
                            intent=intent,
                            roles=roles,
                            message="项目经理建议无效，请核对字段、验证依据和任务依赖。未启动开发。",
                        )
                    reply = proposal.model_dump_json(by_alias=True)
                if intent == "execution":
                    report = _read_execution_report(reply, role)
                    reply = report.message
                    if report.reuse_review is not None:
                        reuse_reviews[role] = report.reuse_review
                    if report.status != "completed":
                        replies.append(f"【{role.value}】\n{reply}")
                        return RouteResult(
                            status="unavailable" if report.status == "blocked" else "error",
                            intent=intent,
                            roles=roles,
                            reuse_reviews=reuse_reviews,
                            message="\n\n".join(replies),
                        )
                if not reply.strip():
                    log_event("agent.empty", "角色未返回有效文本", level=logging.ERROR, role=role)
                    return RouteResult(
                        status="error", intent=intent, roles=roles, message="角色答复不完整。"
                    )
                replies.append(f"【{role.value}】\n{reply}" if len(roles) > 1 else reply)
                if intent == "execution" and not is_request_tracked(request_id):
                    log_event("request.tracking.failed", "执行期间监测中断", level=logging.ERROR)
                    return RouteResult(
                        status="error",
                        intent=intent,
                        roles=roles,
                        reuse_reviews=reuse_reviews,
                        message="\n\n".join([*replies, _EXECUTION_UNCONFIRMED]),
                    )
        except Exception:
            if intent == "execution":
                return RouteResult(
                    status="error",
                    intent=intent,
                    roles=roles,
                    reuse_reviews=reuse_reviews,
                    message="\n\n".join([*replies, _EXECUTION_UNCONFIRMED]),
                )
            return RouteResult(
                status="error", intent=intent, roles=roles, message="角色调用失败，未获得完整答复。"
            )
        log_event("intent.routed", "意图路由完成", role_count=len(roles), intent=intent)
        return RouteResult(
            status="routed",
            intent=intent,
            summary=decision.summary,
            roles=roles,
            reuse_reviews=reuse_reviews,
            message="\n\n".join(replies),
        )


_lock = Lock()
_router: IntentRouter | None = None


def get_router(model: BaseChatModel) -> IntentRouter:
    """获取进程内共享的路由服务，复用首次传入的识别模型实例。"""
    global _router
    if not isinstance(model, BaseChatModel):
        raise TypeError("请传入 LangChain 聊天模型实例")
    with _lock:
        if _router is None:
            try:
                _router = IntentRouter(model)
            except Exception:
                log_event("router.failed", "初始化意图路由失败", level=logging.ERROR, exc_info=True)
                raise
            log_event("router.created", "意图路由已初始化", level=logging.DEBUG)
        elif _router._model is not model:
            raise ValueError("意图路由已绑定其他模型，请复用首次传入的模型实例")
        return _router
