"""流程统计只允许固定标签、角色枚举和有界任务编号。正文不进入日志。"""

import re
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from .event_labels import is_request_summary, summarize_request

type Stage = Literal[
    "intent",
    "enhancement",
    "validation",
    "document",
    "breakdown",
    "prioritization",
    "development",
    "testing",
    "review",
    "delivery",
]
type Status = Literal["pending", "running", "completed", "blocked", "failed", "skipped", "unknown"]
type DocumentField = Literal[
    "goal",
    "scope",
    "acceptance",
    "questions",
    "reverse",
    "counterexample",
    "conflict",
    "feasibility",
]
MAX_TASKS = 16
_CONFIG = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class Note(StrEnum):
    """只描述宿主能观察到的结果，不推断测试通过、提交或交付。"""

    AUTHORIZED = "已确认执行意图、本轮授权和候选角色。"
    ENHANCING = "项目经理正在整理目标、约束和验收标准。"
    ENHANCED = "已提取目标、范围与验收标准。"
    VALIDATED = "已收到反例、冲突与可行性说明，文档字段校验通过。"
    DOCUMENTED = "已生成结构化文档。此处仅显示脱敏主题，完整内容供 Codex 核对。"
    LEGACY_CLARIFY = "请在 Codex 中核对待澄清事项，未开始拆分。"
    CLARIFY = "等待用户确认，尚未拆分任务。"
    CONFLICT = "项目经理报告阻塞，未启动开发。请在 Codex 中核对原因。"
    INVALID = "结构化结果、验证依据、角色范围或任务依赖不合规，已停止。"
    ORDERED = "先满足前置依赖，再按 P0、P1、P2 依次处理，同级按原编号。"
    RECEIVED = "已收到并校验完成回执，实际结果仍需核验。"
    NOT_ASSIGNED = "本次未单独分派该角色。"
    BLOCKED = "角色报告受阻，已停止后续工作。"
    FAILED = "角色报告失败或回执无效，请在 Codex 中核对。"
    UNCONFIRMED = "调用中断或结果未确认，请先核查工作区，勿自动重试。"
    AGENT_ERROR = "Agent 运行异常，结果待核实，已停止后续执行。"
    STOPPED = "前序步骤未完成，未启动此项。"
    CANCELLED = "已取消后续步骤，保留已执行结果。"
    REVIEWED = "只读审查已返回，未报告阻断问题。"
    REPAIR = "已确认代码缺陷，按原任务修复后重新测试和审查。"
    REPAIR_LIMIT = "三轮修复后仍有代码缺陷，需要人工介入。"
    PREFLIGHT_UNSUPPORTED = "当前角色或工具通道无法签收开工测试，未启动后续执行角色。"
    PREFLIGHT_UNVERIFIED = "宿主无法核实开工测试早于首个生产补丁，已保留独测回执并停止审查。"
    AWAITING = "等待入口核验实际改动、测试和提交，尚无交付记录。"


_SEPARATOR = " · "
_MAX_CLAUSES = 3


def summarize_field(text: str) -> str:
    """分句提取主题，使‘调整页面，不改存储’中的限制也能显示。"""
    topics: dict[str, None] = {}
    for part in re.split(r"[，,。；;！!\n]", text):
        if part.strip() and (topic := summarize_request(part)) != "未识别主题":
            topics[topic] = None
        if len(topics) == _MAX_CLAUSES:
            break
    return _SEPARATOR.join(topics) or summarize_request(text)


def _validate_topic(value: str) -> str:
    parts = value.split(_SEPARATOR, _MAX_CLAUSES)
    if len(parts) > _MAX_CLAUSES or not all(is_request_summary(part) for part in parts):
        raise ValueError("流程只接受固定词表摘要")
    return value


_Topic = Annotated[str, AfterValidator(_validate_topic)]
_TaskId = Annotated[int, Field(ge=1, le=MAX_TASKS)]


class StageProgress(BaseModel):
    model_config = _CONFIG
    stage: Stage
    status: Status
    summary: Note | None = None


class TaskProgress[RoleType: StrEnum](BaseModel):
    model_config = ConfigDict(**_CONFIG, serialize_by_alias=True)
    id: _TaskId
    title: _Topic
    role: RoleType
    priority: Literal["P0", "P1", "P2"]
    depends_on: tuple[_TaskId, ...] = Field(alias="dependsOn")
    acceptance: _Topic
    status: Status
    summary: Note | None = None


class WorkflowProgress[RoleType: StrEnum](BaseModel):
    """单次请求的完整统计，截断或重连后无需拼接早先的计划。"""

    model_config = _CONFIG
    stages: tuple[StageProgress, ...]
    document: dict[DocumentField, _Topic] | None = None
    tasks: tuple[TaskProgress[RoleType], ...] | None = Field(default=None, max_length=MAX_TASKS)

    @model_validator(mode="after")
    def validate_progress(self) -> Self:
        if len({item.stage for item in self.stages}) != len(self.stages):
            raise ValueError("重复的开发阶段")
        seen: set[int] = set()
        for task in self.tasks or ():
            parents = set(task.depends_on)
            if task.id in seen or len(parents) != len(task.depends_on) or not parents <= seen:
                raise ValueError("任务顺序与依赖不一致")
            seen.add(task.id)
        return self
