"""校验全部候选角色后独立调用，任何角色都不作为默认接收者。"""

import logging
from collections.abc import Mapping, Sequence
from threading import Lock
from typing import Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, ConfigDict, Field, InstanceOf, TypeAdapter

from workbench.agents import ROLE_REGISTRY, Role
from workbench.agents.role_agents import RolePhase, get_agent, invoke_role
from workbench.context.project_context import ProjectContext
from workbench.logger import get_request_id, is_request_tracked, log_event
from workbench.logger.workflow_progress import Note
from workbench.tools.tool_cache import read_counts

from .development_flow import DevelopmentFlow
from .dispatch import DispatchRun
from .execution_report import ExecutionReport, ReuseReview
from .intent_recognition import Intent, IntentDecision, build_recognizer, recognize_intent
from .plan_execution import Report, read_report, run_plan
from .task_state import (
    ModelInputError,
    MonitoringInterruptedError,
    ReceiptTrackingError,
    StopReason,
    TaskCancelledError,
    TaskPersistenceError,
    TaskRecorder,
    TaskState,
    UnconfirmedResultError,
)
from .work_plan import (
    DEVELOPERS,
    IndependentTestReport,
    RequirementAnalysis,
    RequirementDocument,
    TaskBreakdown,
)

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


def match_roles(decision: IntentDecision) -> tuple[Role, ...]:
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
    if decision.intent == "execution" and DEVELOPERS.intersection(roles):
        tester = ROLE_REGISTRY.get(Role.TEST_ENGINEER)
        if tester is None or tester.capability != "testing":
            return ()
        roles[Role.TEST_ENGINEER] = None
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
        prepare_only: bool = False,
        recorder: TaskRecorder | None = None,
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
        if prepare_only and (not recorder or allow_execution or recorder.state.breakdown):
            return RouteResult(status="unavailable", message="只能为未拆分的原任务整理方案。")
        if recorder and (
            recorder.request_id != request_id
            or recorder.state.status != "ready"
            or (plan_execution is not True and recorder.state.decision is not None)
        ):
            return RouteResult(status="unavailable", message="无法核对当前开发任务。")
        decision = recorder.state.decision if recorder else None
        if decision is None:
            if recorder and plan_execution is True and (allow_execution is True or prepare_only):
                recorder.save(status="unconfirmed")
            try:
                decision = recognize_intent(
                    self._recognizer, text=text, history=previous, request_id=request_id
                )
            except TaskPersistenceError:
                raise
            except Exception as error:
                # 链的错误已由开发日志监听器记录，不能把解析异常中的原文返回给用户。
                reason: StopReason = "agent_error"
                message = "暂时无法可靠识别需求，未调用角色。"
                if isinstance(error, ModelInputError):
                    message = str(error)
                elif isinstance(error, UnconfirmedResultError):
                    reason = "unknown_result"
                    message = "分类或摘要调用结果未确认，未调用角色，勿自动重试。"
                elif isinstance(error, MonitoringInterruptedError):
                    reason = "monitor_interrupted"
                    message = "分类或摘要调用监测中断，未调用角色，勿自动重试。"
                if recorder and recorder.state.status == "unconfirmed":
                    recorder.save(status="unconfirmed", stop_reason=reason)
                return RouteResult(status="error", message=message)

        intent = decision.intent
        roles = match_roles(decision)
        can_clarify_without_role = intent == "clarify" and not decision.targets
        if intent == "unsupported" or (not roles and not can_clarify_without_role):
            log_event("intent.unsupported", "未匹配到可用角色")
            return RouteResult(status="unsupported", intent="unsupported", message=_NO_MATCH)
        if intent == "clarify" or decision.question:
            log_event("intent.clarify", "意图待澄清")
            return RouteResult(
                status="clarify", intent="clarify", message=decision.question or _CLARIFY
            )
        if prepare_only and intent != "execution":
            return RouteResult(status="unavailable", intent=intent, message="未识别到开发需求。")
        for role in roles:
            log_event("intent.matched", "已匹配候选角色", intent=intent, role=role)
        if intent == "execution" and (
            (allow_execution is not True and not prepare_only)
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

        needs_review = intent == "execution" and bool(DEVELOPERS.intersection(roles))
        should_plan = needs_review or (intent == "execution" and plan_execution is True)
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
        if should_plan and recorder and recorder.state.decision is None:
            recorder.save(status="ready", decision=decision)
        return _dispatch_roles(
            decision,
            roles,
            request_id,
            models={role: self._model if models is None else models[role] for role in required},
            text=text,
            previous=previous,
            context=context,
            flow=DevelopmentFlow(request_id) if should_plan else None,
            recorder=recorder if should_plan else None,
            prepare_only=prepare_only,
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
    recorder: TaskRecorder | None,
    prepare_only: bool,
) -> RouteResult:
    """仅跳过已核验步骤，复用原角色和依赖检查。规划与复核不取得写权限。"""
    intent = decision.intent
    replies: list[str] = []
    reviews: dict[Role, ReuseReview] = {}
    saved = recorder.state if recorder else TaskState()
    optional = decision.optional_developers
    candidates: dict[str, object] = (
        {"roles": roles, "optional": tuple(r for r in roles if r in optional)} if optional else {}
    )
    runs = list(saved.dispatch_runs)
    document = saved.document
    plan = saved.breakdown
    needs_review = flow is not None and Role.CODE_REVIEWER in models
    has_started_execution = bool(saved.reports)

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
        phase: RolePhase | None = None,
        material: dict[str, object] | None = None,
        current: TaskState | None = None,
    ) -> str:
        nonlocal has_started_execution
        if intent == "execution" and not is_request_tracked(request_id):
            log_event("request.tracking.failed", "调用前监测中断", level=logging.ERROR)
            raise RuntimeError("无法核对执行监测")
        can_execute = (
            not prepare_only
            and intent == "execution"
            and role in roles
            and phase in (None, "task", "test", "repair")
        )
        number = current.task_id if current else None
        effort = None
        prior = None
        if current and plan and plan.dispatch:
            repairs = sum(number in batch.finding.repair_ids(plan) for batch in current.batches)
            effort = plan.dispatch.requested_effort(number, repairs)
            if phase == "repair":
                prior = next((r.effort for r in reversed(runs) if r.task_id == number), None)
        metrics: dict[str, object] = {}
        before = read_counts()

        def record_run() -> None:
            if phase:
                runs.append(
                    DispatchRun.from_metrics(
                        role, phase, number, metrics, before, read_counts(), prior
                    )
                )

        if recorder:
            # 先落盘再把控制权交给角色。进程在调用或保存回执期间退出时禁止重放。
            recorder.save(status="unconfirmed")
        has_started_execution |= can_execute
        try:
            reply = invoke_role(
                agents[role],
                text=text,
                history=previous,
                material=material,
                context=context,
                request_id=request_id,
                phase=phase,
                execution_role=role if can_execute else None,
                effort=effort,
                metrics=metrics,
            )
        except ReceiptTrackingError as error:
            # 留存可核实的回执，不把本步骤算作完成，也不能据此启动修复。
            if recorder and phase != "document" and phase != "breakdown":
                record_run()
                receipt = read_report(error.reply, role, phase or "task", plan)
                recorder.save(
                    status="unconfirmed",
                    stop_reason="monitor_interrupted" if receipt else "invalid_receipt",
                    interrupted_report=receipt,
                    dispatch_runs=tuple(runs),
                )
            raise
        record_run()
        return reply

    try:
        agents = {role: get_agent(role, model) for role, model in models.items()}
        if flow is not None:
            if not saved.can_resume_plan(roles):
                return finish("error", "原计划缺少授权角色或独立测试依据，已停止。")
            flow.restore(saved, needs_review=needs_review, prepare_only=prepare_only)
            try:
                suggestion = None
                if document is None or document.verdict != "ready":
                    flow.start_analysis(prepare_only=prepare_only)
                    analysis = RequirementAnalysis.model_validate_json(
                        invoke(Role.PROJECT_MANAGER, "document", candidates or None)
                    )
                    document = analysis.to_document()
                    if not prepare_only and saved.document is None:
                        suggestion = analysis.single_delivery
                    if recorder:
                        recorder.save(
                            document=document,
                            dispatch_runs=tuple(runs),
                            status="waiting_confirmation"
                            if document.verdict == "clarify"
                            else document.verdict,
                            question=document.questions if document.verdict == "clarify" else None,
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
                if plan is None:
                    proposal = (
                        TaskBreakdown.from_single_delivery(document, suggestion, roles, optional)
                        if suggestion
                        else None
                    )
                    if proposal is None:
                        proposal = TaskBreakdown.model_validate_json(
                            invoke(
                                Role.PROJECT_MANAGER,
                                "breakdown",
                                {"document": document.model_dump(), "roles": roles, **candidates},
                            )
                        )
                    if not proposal.matches_roles(roles, optional):
                        raise ValueError("计划与本轮角色范围或独立测试顺序不一致")
                    plan = proposal
                    if prepare_only:
                        question = "请核对目标、范围、验收条件和执行角色，是否授权按此计划执行？"
                        if needs_review:
                            question += "包括独立测试、只读审查和原范围内最多三轮缺陷修复。"
                        assert recorder is not None
                        recorder.save(
                            status="waiting_confirmation",
                            question=question,
                            breakdown=plan,
                            dispatch_runs=tuple(runs),
                        )
                        flow.record_plan(plan, needs_review=needs_review)
                        return finish("clarify", question)
                    if recorder:
                        recorder.save(status="ready", breakdown=plan, dispatch_runs=tuple(runs))
                    flow.record_plan(plan, needs_review=needs_review)
            except ValueError:
                log_event(
                    "agent.plan.failed",
                    "需求文档、任务或角色不合规",
                    role=Role.PROJECT_MANAGER,
                    level=logging.ERROR,
                    exc_info=True,
                )
                flow.stop("failed", Note.INVALID)
                if recorder:
                    recorder.save(
                        status="unconfirmed",
                        stop_reason="invalid_receipt",
                        dispatch_runs=tuple(runs),
                    )
                return finish("error", "需求文档、验证依据、角色或任务依赖无效，未启动开发。")

            state = (
                recorder.state
                if recorder
                else TaskState(decision=decision, document=document, breakdown=plan)
            )

            def collect(number: int | None, report: Report) -> None:
                assert plan is not None
                role = plan.tasks[number - 1].role if number else Role.CODE_REVIEWER
                label = f"T{number} · {role.value}" if number else role.value
                replies.append(f"【{label}】\n{report.message}")
                if (
                    isinstance(report, ExecutionReport | IndependentTestReport)
                    and report.reuse_review
                ):
                    _collect_review(reviews, role, report.reuse_review)

            stopped = run_plan(state, plan, flow, recorder, invoke, collect, request_id, runs)
            if stopped:
                return finish(*stopped)
        else:
            for role in roles:
                reply = invoke(role)
                if intent == "execution":
                    receipt = read_report(reply, role)
                    if not isinstance(receipt, ExecutionReport):
                        return finish(
                            "error",
                            f"【{role.value}】\n执行回执或复用依据无效。{_EXECUTION_UNCONFIRMED}",
                        )
                    reply = receipt.message
                    if receipt.reuse_review is not None:
                        _collect_review(reviews, role, receipt.reuse_review)
                    if receipt.status != "completed":
                        return finish(
                            "unavailable" if receipt.status == "blocked" else "error",
                            f"【{role.value}】\n{reply}",
                        )
                if not reply.strip():
                    log_event("agent.empty", "角色未返回有效文本", level=logging.ERROR, role=role)
                    return finish("error", "角色答复不完整。")
                replies.append(f"【{role.value}】\n{reply}" if len(roles) > 1 else reply)
                if intent == "execution" and not is_request_tracked(request_id):
                    log_event("request.tracking.failed", "执行期间监测中断", level=logging.ERROR)
                    return finish("error", _EXECUTION_UNCONFIRMED)
    except TaskCancelledError:
        if flow is not None and recorder is not None:
            flow.cancel(recorder.state)
        raise
    except TaskPersistenceError:
        if flow is not None:
            flow.stop("unknown", Note.UNCONFIRMED)
        raise
    except Exception as error:
        if flow is not None:
            reason: StopReason = "agent_error"
            if isinstance(error, MonitoringInterruptedError) or not is_request_tracked(request_id):
                reason = "monitor_interrupted"
            elif isinstance(error, UnconfirmedResultError):
                reason = "unknown_result"
            if recorder and not recorder.state.needs_intervention:
                recorder.save(status="unconfirmed", question=None, stop_reason=reason)
            flow.stop("unknown", Note.AGENT_ERROR if reason == "agent_error" else Note.UNCONFIRMED)
            if not has_started_execution and not isinstance(error, ModelInputError):
                return finish("error", "需求分析或任务规划中断，未启动执行角色。")
        if isinstance(error, ModelInputError):
            return finish("error", str(error))
        if intent == "execution":
            return finish("error", _EXECUTION_UNCONFIRMED)
        if isinstance(error, UnconfirmedResultError):
            return finish("error", "角色或摘要调用结果未确认，勿自动重试。")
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
