"""历史角色匹配及旧路由的退役回执。"""

from typing import Literal

from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel, ConfigDict, Field

from workbench.agents import LEGACY_ROLE_CAPABILITIES, Role

from .execution_report import ReuseReview
from .intent_recognition import Intent, IntentDecision
from .work_plan import DEVELOPERS, RequirementDocument, TaskBreakdown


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
    """核对历史角色和能力。匹配结果仅用于读取旧记录。"""
    roles: dict[Role, None] = {}
    for target in decision.targets:
        try:
            role = Role(target.role)
        except ValueError:
            return ()
        if LEGACY_ROLE_CAPABILITIES.get(role) != target.capability:
            return ()
        roles[role] = None
    if decision.intent == "execution" and DEVELOPERS.intersection(roles):
        roles[Role.TEST_ENGINEER] = None
    return tuple(roles)


class IntentRouter:
    """保留旧内部调用的退役回执，不初始化意图模型。"""

    def route(self, _text: str, **_options: object) -> RouteResult:
        return RouteResult(
            status="unavailable", message="旧工作台开发流程已退役。历史任务仍可查询。"
        )


_router = IntentRouter()


def get_router(_model: BaseChatModel) -> IntentRouter:
    return _router
