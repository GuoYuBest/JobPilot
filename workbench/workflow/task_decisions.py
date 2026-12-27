"""历史人工决定的输入契约与退役边界。"""

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .task_store import DecisionAction, DevelopmentTask, TaskSession


class DecisionDeniedError(RuntimeError):
    """当前宿主、角色权限或已确认范围不允许该操作。"""


class TaskDecision(BaseModel):
    """只有确认可以明确授权，只有未拆分的问题可以接收正文。"""

    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        str_strip_whitespace=True,
    )
    action: DecisionAction
    expected_revision: int = Field(ge=1, le=2**53 - 1)
    authorize_execution: bool | None = None
    clarification: str | None = Field(default=None, min_length=1, max_length=4096)

    @model_validator(mode="after")
    def validate_action(self) -> Self:
        if self.action == "confirm":
            if self.authorize_execution is None:
                raise ValueError("确认须明确是否授权执行")
            if self.authorize_execution and "clarification" in self.model_fields_set:
                raise ValueError("执行授权不能同时修改计划")
        elif "authorize_execution" in self.model_fields_set:
            raise ValueError("补充或取消不能授权")
        elif self.action == "supplement" and not self.clarification:
            raise ValueError("需要补充说明")
        elif self.action == "cancel" and "clarification" in self.model_fields_set:
            raise ValueError("取消不接收正文")
        return self


def get_decision_actions(_task: DevelopmentTask) -> tuple[DecisionAction, ...]:
    """旧快照供只读查询。"""
    return ()


def apply_task_decision(_task: DevelopmentTask, _decision: TaskDecision) -> TaskSession:
    raise DecisionDeniedError("旧工作台任务已退役，历史记录仅供查询。")
