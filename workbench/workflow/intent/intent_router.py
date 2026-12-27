"""校验候选角色，按入口和本轮授权处理对话或执行。"""

import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack
from threading import Lock
from typing import Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, ConfigDict, Field, InstanceOf, TypeAdapter, ValidationError

from workbench.agents import ROLE_REGISTRY, Role
from workbench.context.project_context import ProjectContext
from workbench.logger import get_request_id, is_request_tracked, log_event
from workbench.logger.plan_issue import PlanCheck, plan_issue
from workbench.logger.workflow_progress import Note
from workbench.workflow.chat_request import HostPlanningMaterial

from .development_flow import DevelopmentFlow
from .execution_report import ExecutionReport, ReuseReview
from .intent_recognition import Intent, IntentDecision, Target, build_recognizer, recognize_intent
from .output_schema import parse_role_output
from .plan_execution import Stop, run_plan
from .role_dispatch import RoleDispatch
from .role_inputs import BreakdownCorrection, BreakdownCorrectionReason
from .simple_plan import SimplePlan
from .task_state import (
    ModelInputError,
    MonitoringInterruptedError,
    Report,
    StopReason,
    TaskCancelledError,
    TaskPersistenceError,
    TaskRecorder,
    UnconfirmedResultError,
    WorkspaceBusyError,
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
        if entry is None or not entry.is_routable or entry.capability != target.capability:
            return ()
        roles[role] = None
    if decision.intent == "execution" and DEVELOPERS.intersection(roles):
        tester = ROLE_REGISTRY.get(Role.TEST_ENGINEER)
        reviewer = ROLE_REGISTRY.get(Role.CODE_REVIEWER)
        if (
            tester is None
            or tester.capability != "testing"
            or reviewer is None
            or reviewer.capability != "review"
            or reviewer.can_execute
        ):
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
        verify_frontend: bool = False,
        managed_preflight: bool = False,
        execution_roles: frozenset[Role] | None = None,
        plan_execution: bool = False,
        prepare_only: bool = False,
        project_manager_mode: Literal["discussion", "classify"] | None = None,
        simple_chat: bool = False,
        recorder: TaskRecorder | None = None,
        host_planning: HostPlanningMaterial | None = None,
        execution_guard: Callable[[], AbstractContextManager[None]] | None = None,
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
        simple_plan = None
        if simple_chat and project_manager_mode == "classify":
            if not (
                allow_execution
                and decision is None
                and recorder
                and not prepare_only
                and not recorder.is_evaluation
                and not recorder.has_execution_handoff
                and plan_execution
                and models
                and Role.PROJECT_MANAGER in models
                and is_request_tracked(request_id)
            ):
                return RouteResult(
                    status="unavailable", message="最小执行线路缺少有效授权、角色或监测。"
                )
            launch = RoleDispatch(
                decision=IntentDecision(intent="discussion", summary="", targets=[]),
                roles=tuple(
                    role
                    for role in models
                    if ROLE_REGISTRY[role].can_execute
                    and (execution_roles is None or role in execution_roles)
                ),
                request_id=request_id,
                models=models,
                text=text,
                history=previous,
                context=context,
                recorder=recorder,
                host_planning=host_planning,
                prepare_only=False,
                planning_execution_authorized=True,
            )
            planned = _ask_simple_manager(launch)
            if isinstance(planned, RouteResult):
                return planned
            simple_plan = planned
            assert planned.breakdown is not None
            decision = IntentDecision(
                intent="execution",
                summary=planned.message,
                targets=[
                    Target(role=role, capability=ROLE_REGISTRY[role].capability, optional=False)
                    for role in dict.fromkeys(item.role for item in planned.breakdown.tasks)
                ],
            )
        if (
            decision is None
            and project_manager_mode == "discussion"
            and not (allow_execution or prepare_only)
        ):
            role = Role.PROJECT_MANAGER
            decision = IntentDecision(
                intent="discussion",
                summary="项目经理对话",
                targets=[
                    Target(role=role, capability=ROLE_REGISTRY[role].capability, optional=False)
                ],
            )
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
        if project_manager_mode is not None and intent in ("discussion", "draft"):
            roles = (Role.PROJECT_MANAGER,)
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

        if (
            intent == "execution"
            and execution_roles is not None
            and not execution_roles.issuperset(roles)
        ):
            log_event("intent.blocked", "当前 Agent 不支持所选执行角色", level=logging.WARNING)
            return RouteResult(
                status="unavailable",
                intent=intent,
                roles=roles,
                message="当前 Agent 仅支持单独执行测试，未调用任何角色。",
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
            if simple_plan is None:
                recorder.save(status="ready", decision=decision)
            else:
                assert simple_plan.analysis is not None and simple_plan.breakdown is not None
                try:
                    document = simple_plan.analysis.to_document(
                        allow_host_delivery=managed_preflight
                    )
                    if not simple_plan.breakdown.matches_roles(roles):
                        raise ValueError("计划角色不匹配")
                    simple_plan.breakdown.check_coverage(document)
                except ValueError:
                    recorder.save(status="unconfirmed", stop_reason="invalid_receipt")
                    return RouteResult(
                        status="error",
                        intent=intent,
                        message="项目经理的计划未通过校验，未启动执行角色。",
                    )
                recorder.save(
                    status="ready",
                    decision=decision,
                    document=document,
                    breakdown=simple_plan.breakdown,
                )
        dispatch = RoleDispatch(
            decision=decision,
            roles=roles,
            request_id=request_id,
            models={role: self._model if models is None else models[role] for role in required},
            text=text,
            history=previous,
            context=context,
            recorder=recorder if should_plan else None,
            host_planning=host_planning,
            prepare_only=prepare_only,
            planning_execution_authorized=allow_execution is True and intent == "execution",
            verify_frontend=allow_execution is True and verify_frontend is True,
            managed_preflight=managed_preflight is True,
        )
        return _dispatch_roles(
            dispatch, DevelopmentFlow(request_id) if should_plan else None, execution_guard
        )


def _ask_simple_manager(dispatch: RoleDispatch) -> SimplePlan | RouteResult:
    """单次只读规划，完成记录先于任何后续角色选择落盘。"""
    try:
        dispatch.bind((Role.PROJECT_MANAGER,))
        reply = dispatch.invoke(Role.PROJECT_MANAGER, "document", simple_planning=True)
    except TaskPersistenceError:
        raise
    except Exception as error:
        reason: StopReason = "agent_error"
        if isinstance(error, MonitoringInterruptedError) or not is_request_tracked(
            dispatch.request_id
        ):
            reason = "monitor_interrupted"
        elif isinstance(error, UnconfirmedResultError):
            reason = "unknown_result"
        dispatch.save(status="unconfirmed", stop_reason=reason)
        return RouteResult(status="error", message="项目经理规划中断，未启动执行角色。")
    if not is_request_tracked(dispatch.request_id):
        dispatch.save(status="unconfirmed", stop_reason="monitor_interrupted")
        return RouteResult(status="error", message="项目经理规划监测中断，未启动执行角色。")
    try:
        result = parse_role_output(SimplePlan, reply)
    except ValueError:
        dispatch.save(status="unconfirmed", stop_reason="invalid_receipt")
        return RouteResult(status="error", message="项目经理答复未通过校验，未启动执行角色。")
    dispatch.save(status="unconfirmed")
    if result.intent == "execution":
        return result
    status: Literal["clarify", "unsupported", "routed"] = (
        "clarify"
        if result.intent == "clarify"
        else ("unsupported" if result.intent == "unsupported" else "routed")
    )
    return RouteResult(status=status, intent=result.intent, message=result.message)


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


def _breakdown_correction(
    plan: TaskBreakdown, document: RequirementDocument, dispatch: RoleDispatch
) -> BreakdownCorrection | None:
    """仅传递宿主的角色和验收约束，不转发被拒绝的模型输出。"""
    reason: BreakdownCorrectionReason
    if not plan.matches_roles(dispatch.roles, dispatch.optional):
        reason = "纠正分派角色，遵守以下原授权角色范围"
    else:
        try:
            plan.check_coverage(document)
        except ValueError:
            reason = "纠正验收案例覆盖及文档定位编号"
        else:
            return None
    return BreakdownCorrection(
        reason=reason,
        case_ids=document.case_ids,
        location_count=len(document.location_hints()[1]),
    )


def _can_correct_breakdown(dispatch: RoleDispatch) -> bool:
    """只允许有原执行授权的日常开发在首次拆分后只读修订一次。"""
    recorder = dispatch.recorder
    return (
        recorder is not None
        and dispatch.managed_preflight
        and dispatch.planning_execution_authorized
        and not dispatch.prepare_only
        and not recorder.is_evaluation
        and not recorder.has_execution_handoff
        and not dispatch.has_started_execution
        and bool(DEVELOPERS.intersection(dispatch.roles))
        and not any(run.phase == "breakdown" for run in dispatch.state.dispatch_runs)
        and is_request_tracked(dispatch.request_id)
    )


def _prepare_plan(dispatch: RoleDispatch, flow: DevelopmentFlow) -> Stop | None:
    """恢复、单项交付与再次拆分共用计划检查和确认步骤。"""
    saved = dispatch.state
    roles = dispatch.roles
    if not saved.can_resume_plan(roles):
        return "error", "原计划缺少授权角色或独立测试依据，已停止。"
    needs_review = Role.CODE_REVIEWER in dispatch.models
    flow.restore(saved, needs_review=needs_review, prepare_only=dispatch.prepare_only)
    if saved.breakdown is not None:
        return None

    document = saved.document
    optional = dispatch.optional
    check: PlanCheck | None = None
    try:
        plan = None
        if document is None or document.verdict != "ready":
            flow.start_analysis(prepare_only=dispatch.prepare_only)
            reply = dispatch.invoke(Role.PROJECT_MANAGER, "document")
            check = "需求分析"
            analysis = parse_role_output(RequirementAnalysis, reply)
            check = "文档定稿"
            document = analysis.to_document(
                allow_host_delivery=dispatch.managed_preflight
                and not (dispatch.recorder and dispatch.recorder.is_evaluation)
            )
            check = None
            clarify = document.verdict == "clarify"
            dispatch.save(
                document=document,
                status="waiting_confirmation" if clarify else document.verdict,
                question=document.questions if clarify else None,
            )
            flow.record_document(document)
            if document.verdict != "ready":
                log_event(
                    "intent.clarify" if clarify else "agent.plan.blocked",
                    "需求验证未通过",
                    level=logging.WARNING,
                    role=Role.PROJECT_MANAGER,
                )
                return ("clarify" if clarify else "unavailable"), document.questions
            if not dispatch.prepare_only and saved.document is None and analysis.single_delivery:
                check = "任务拆分"
                plan = TaskBreakdown.from_single_delivery(
                    document, analysis.single_delivery, roles, optional
                )
                check = None
        if plan is None:
            reply = dispatch.invoke(Role.PROJECT_MANAGER, "breakdown")
            check = "任务拆分"
            plan = parse_role_output(TaskBreakdown, reply)
            check = None
            correction = _breakdown_correction(plan, document, dispatch)
            if correction is not None and _can_correct_breakdown(dispatch):
                # 先保存首次调用。中断时仍是待核实，不能把这次机会误当成未执行。
                dispatch.save(status="unconfirmed")
                log_event(
                    "agent.plan.correcting", "项目经理只读修订初始拆分", role=Role.PROJECT_MANAGER
                )
                reply = dispatch.invoke(
                    Role.PROJECT_MANAGER, "breakdown", breakdown_correction=correction
                )
                check = "任务拆分"
                plan = parse_role_output(TaskBreakdown, reply)
                check = None
                correction = _breakdown_correction(plan, document, dispatch)
            if correction is not None:
                raise ValueError(correction.reason)
        else:
            plan.check_coverage(document)
        question = None
        if dispatch.prepare_only:
            question = "请核对目标、范围、验收条件和执行角色，是否授权按此计划执行？"
            if needs_review:
                question += "包括独立测试、只读审查和原范围内最多三轮缺陷修复。"
        dispatch.save(
            status="waiting_confirmation" if question else "ready",
            question=question,
            breakdown=plan,
        )
        flow.record_plan(plan, needs_review=needs_review)
        return ("clarify", question) if question else None
    except ValueError as error:
        issue = plan_issue(check, error) if check and isinstance(error, ValidationError) else None
        log_event(
            "agent.plan.failed",
            "需求文档、任务或角色不合规",
            role=Role.PROJECT_MANAGER,
            plan_issue=issue,
            level=logging.ERROR,
            exc_info=True,
        )
        flow.stop("failed", Note.INVALID)
        dispatch.save(status="unconfirmed", stop_reason="invalid_receipt")
        message = "需求文档、验证依据、角色或任务依赖无效，未启动开发。"
        return "error", message + (f"首项校验错误（下标从 0 开始）{issue}。" if issue else "")


def _dispatch_roles(
    dispatch: RoleDispatch,
    flow: DevelopmentFlow | None,
    execution_guard: Callable[[], AbstractContextManager[None]] | None = None,
) -> RouteResult:
    """有计划的开发按依赖推进，讨论、草案和直接测试保留原有答复契约。"""
    intent = dispatch.decision.intent
    roles = dispatch.roles
    request_id = dispatch.request_id
    recorder = dispatch.recorder
    replies: list[str] = []
    reviews: dict[Role, ReuseReview] = {}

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
            summary=dispatch.decision.summary if status == "routed" else "",
            document=dispatch.state.document,
            breakdown=dispatch.state.breakdown,
        )

    try:
        with ExitStack() as stack:
            return _run_roles(dispatch, flow, stack, execution_guard, finish, replies, reviews)
    except WorkspaceBusyError:
        raise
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
            if not dispatch.has_started_execution and not isinstance(error, ModelInputError):
                return finish("error", "需求分析或任务规划中断，未启动执行角色。")
        if isinstance(error, ModelInputError):
            return finish("error", str(error))
        if intent == "execution":
            return finish("error", _EXECUTION_UNCONFIRMED)
        if isinstance(error, UnconfirmedResultError):
            return finish("error", "角色或摘要调用结果未确认，勿自动重试。")
        return finish("error", "角色调用失败，未获得完整答复。")


def _run_roles(
    dispatch: RoleDispatch,
    flow: DevelopmentFlow | None,
    stack: ExitStack,
    execution_guard: Callable[[], AbstractContextManager[None]] | None,
    finish: Callable[..., RouteResult],
    replies: list[str],
    reviews: dict[Role, ReuseReview],
) -> RouteResult:
    intent = dispatch.decision.intent
    roles = dispatch.roles
    dispatch.bind(role for role in dispatch.models if role not in dispatch.optional)
    if flow is not None:
        stopped = _prepare_plan(dispatch, flow)
        if stopped:
            return finish(*stopped)
    if intent == "execution" and execution_guard is not None:
        stack.enter_context(execution_guard())
    if flow is not None:
        plan = dispatch.state.breakdown
        assert plan is not None
        dispatch.bind(task.role for task in plan.tasks)

        def collect(number: int | None, report: Report) -> None:
            active_plan = dispatch.state.breakdown
            assert active_plan is not None
            role = active_plan.tasks[number - 1].role if number else Role.CODE_REVIEWER
            label = f"T{number} · {role.value}" if number else role.value
            replies.append(f"【{label}】\n{report.message}")
            if isinstance(report, ExecutionReport | IndependentTestReport) and report.reuse_review:
                _collect_review(reviews, role, report.reuse_review)

        stopped = run_plan(dispatch, flow, collect)
        if stopped:
            return finish(*stopped)
    else:
        for role in roles:
            if intent == "execution":
                receipt = dispatch.invoke_report(role)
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
            else:
                reply = dispatch.invoke(role)
            if not reply.strip():
                return finish("error", "角色答复不完整。")
            replies.append(f"【{role.value}】\n{reply}" if len(roles) > 1 else reply)
            if intent == "execution" and not is_request_tracked(dispatch.request_id):
                log_event("request.tracking.failed", "执行期间监测中断", level=logging.ERROR)
                return finish("error", _EXECUTION_UNCONFIRMED)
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
