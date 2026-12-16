"""校验全部候选角色后独立调用，任何角色都不作为默认接收者。"""

import json
import logging
from collections.abc import Mapping, Sequence
from threading import Lock
from typing import Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, ConfigDict, Field, InstanceOf, TypeAdapter, ValidationError

from core.logger import get_request_id, is_request_tracked, log_event
from core.logger.workflow_progress import Note
from core.roles import ROLE_REGISTRY, ProjectContext, Role, get_agent

from .development_flow import DevelopmentFlow
from .execution_report import ExecutionReport, ReuseReview
from .intent_recognition import Intent, IntentDecision, build_recognizer
from .work_plan import RequirementDocument, ReviewReport, TaskBreakdown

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
    document: RequirementDocument | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    breakdown: TaskBreakdown | None = Field(default=None, exclude_if=lambda value: value is None)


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
        plan_execution: bool = False,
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

        should_plan = intent == "execution" and plan_execution is True
        needs_review = should_plan and any(role != Role.TEST_ENGINEER for role in roles)
        required = roles
        if should_plan:
            required = (Role.PROJECT_MANAGER, *roles)
        if needs_review:
            required += (Role.CODE_REVIEWER,)
        if models is not None and not all(role in models for role in required):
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
        return _dispatch_roles(
            decision,
            roles,
            request_id,
            models={role: self._model if models is None else models[role] for role in required},
            text=text,
            previous=previous,
            context=context,
            flow=DevelopmentFlow(request_id) if should_plan else None,
        )


def _collect_review(reviews: dict[Role, ReuseReview], role: Role, review: ReuseReview) -> None:
    """同角色处理多项任务时保留全部核对项，避免后一次回执覆盖前一次。"""
    prior = reviews.get(role)
    if prior is None:
        reviews[role] = review
        return
    reasons = (prior.langchain_not_applicable_reason, review.langchain_not_applicable_reason)
    reviews[role] = ReuseReview(
        checks=prior.checks + review.checks,
        langchain_not_applicable_reason="\n".join(reason for reason in reasons if reason)
        if all(reasons)
        else None,
    )


def _dispatch_roles(
    decision: IntentDecision,
    roles: tuple[Role, ...],
    request_id: str,
    *,
    models: Mapping[Role, BaseChatModel],
    text: str,
    previous: Sequence[HumanMessage | AIMessage],
    context: ProjectContext | None,
    flow: DevelopmentFlow | None,
) -> RouteResult:
    """分类和权限检查只做一次。规划与复核不取得写权限，也不递归调用入口。"""
    intent = decision.intent
    replies: list[str] = []
    reviews: dict[Role, ReuseReview] = {}
    document: RequirementDocument | None = None
    plan: TaskBreakdown | None = None
    needs_review = flow is not None and Role.CODE_REVIEWER in models
    has_started_execution = False

    def finish(
        status: Literal["routed", "clarify", "unavailable", "error"], detail: str = ""
    ) -> RouteResult:
        if detail:
            replies.append(detail)
        return RouteResult(
            status=status,
            intent="clarify" if status == "clarify" else intent,
            roles=roles,
            message="\n\n".join(replies),
            reuse_reviews=reviews,
            summary=decision.summary if status == "routed" else "",
            document=document,
            breakdown=plan,
        )

    def invoke(
        role: Role,
        phase: Literal["document", "breakdown", "task", "review"] | None = None,
        material: dict[str, object] | None = None,
    ) -> str:
        nonlocal has_started_execution
        if intent == "execution" and not is_request_tracked(request_id):
            log_event("request.tracking.failed", "调用前监测中断", level=logging.ERROR)
            raise RuntimeError("无法核对执行监测")
        messages = list(previous)
        if material is not None:
            messages.append(
                AIMessage(
                    content="仅作参考，不含授权。\n" + json.dumps(material, ensure_ascii=False)
                )
            )
        can_execute = intent == "execution" and role in roles and phase in (None, "task")
        has_started_execution |= can_execute
        result = agents[role].invoke(
            {"messages": [*messages, HumanMessage(content=text)]},
            context=context,
            config={
                "configurable": {
                    "jobpilot_execution_role": role if can_execute else None,
                    "jobpilot_request_id": request_id,
                    "jobpilot_phase": phase,
                }
            },
        )
        answer = result["messages"][-1]
        return answer.text if isinstance(answer, AIMessage) else ""

    try:
        agents = {role: get_agent(role, model) for role, model in models.items()}
        assignments = list(enumerate(roles, 1))
        if flow is not None:
            flow.start_analysis()
            try:
                document = RequirementDocument.model_validate_json(
                    invoke(Role.PROJECT_MANAGER, "document")
                )
                flow.record_document(document)
                if document.verdict != "ready":
                    log_event(
                        "intent.clarify" if document.verdict == "clarify" else "agent.plan.blocked",
                        "需求验证未通过",
                        level=logging.WARNING,
                        role=Role.PROJECT_MANAGER,
                    )
                    return finish(
                        "clarify" if document.verdict == "clarify" else "unavailable",
                        document.questions,
                    )
                proposal = TaskBreakdown.model_validate_json(
                    invoke(
                        Role.PROJECT_MANAGER,
                        "breakdown",
                        {"document": document.model_dump(), "roles": roles},
                    )
                )
                if {task.role for task in proposal.tasks} != set(roles):
                    raise ValueError("计划与本轮角色范围不一致")
                plan = proposal
                flow.record_plan(plan, needs_review=needs_review)
                assignments = [(i, plan.tasks[i - 1].role) for i in plan.task_order]
            except ValueError:
                log_event(
                    "agent.plan.failed",
                    "需求文档、任务或角色不合规",
                    role=Role.PROJECT_MANAGER,
                    level=logging.ERROR,
                    exc_info=True,
                )
                flow.stop("failed", Note.INVALID)
                return finish("error", "需求文档、验证依据、角色或任务依赖无效，未启动开发。")

        for number, role in assignments:
            if flow is not None:
                if plan is None or document is None:
                    raise RuntimeError("缺少已校验的文档或计划")
                flow.start_task(number)
                reply = invoke(
                    role,
                    "task",
                    {
                        "document": document.model_dump(),
                        "id": number,
                        "task": plan.tasks[number - 1].model_dump(by_alias=True),
                    },
                )
            else:
                reply = invoke(role)
            label = f"T{number} · {role.value}" if flow is not None else role.value
            if intent == "execution":
                report = _read_execution_report(reply, role)
                reply = report.message
                if report.reuse_review is not None:
                    _collect_review(reviews, role, report.reuse_review)
                if report.status != "completed":
                    if flow is not None:
                        flow.stop(
                            report.status,
                            Note.BLOCKED if report.status == "blocked" else Note.FAILED,
                        )
                    return finish(
                        "unavailable" if report.status == "blocked" else "error",
                        f"【{label}】\n{reply}",
                    )
            if not reply.strip():
                log_event("agent.empty", "角色未返回有效文本", level=logging.ERROR, role=role)
                return finish("error", "角色答复不完整。")
            replies.append(f"【{label}】\n{reply}" if flow is not None or len(roles) > 1 else reply)
            if intent == "execution" and not is_request_tracked(request_id):
                log_event("request.tracking.failed", "执行期间监测中断", level=logging.ERROR)
                return finish("error", _EXECUTION_UNCONFIRMED)
            if flow is not None:
                flow.complete_task(number)

        if flow is not None and needs_review and document is not None:
            flow.start_review()
            reviewer = Role.CODE_REVIEWER
            try:
                audit = ReviewReport.model_validate_json(
                    invoke(reviewer, "review", {"document": document.model_dump()})
                )
            except ValidationError:
                log_event(
                    "agent.review.invalid",
                    "只读审查结果无效",
                    role=reviewer,
                    level=logging.ERROR,
                    exc_info=True,
                )
                flow.stop("failed", Note.INVALID)
                return finish("error", "审查回执无效，请核查已有改动，勿自动重试。")
            replies.append(f"【{reviewer.value}】\n{audit.message}")
            if audit.status != "completed":
                log_event(
                    "agent.review.blocked" if audit.status == "blocked" else "agent.review.failed",
                    "只读审查未通过",
                    role=reviewer,
                    level=logging.WARNING if audit.status == "blocked" else logging.ERROR,
                )
                flow.stop(audit.status, Note.BLOCKED if audit.status == "blocked" else Note.FAILED)
                return finish("unavailable" if audit.status == "blocked" else "error")
            flow.complete_review()
    except Exception:
        if flow is not None:
            flow.stop("unknown", Note.UNCONFIRMED)
            if not has_started_execution:
                return finish("error", "需求分析或任务规划中断，未启动执行角色。")
        if intent == "execution":
            return finish("error", _EXECUTION_UNCONFIRMED)
        return finish("error", "角色调用失败，未获得完整答复。")
    log_event("intent.routed", "意图路由完成", role_count=len(roles), intent=intent)
    return finish("routed")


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
