"""最小入口由项目经理在一次只读调用中给出意图和计划。"""

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .intent_recognition import Intent
from .work_plan import DailyRequirementAnalysis, TaskBreakdown


class SimplePlan(BaseModel):
    """角色由已验证的任务计划导出，模型无需再重复填写候选名单。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    intent: Intent
    message: str = Field(min_length=1, max_length=4096)
    analysis: DailyRequirementAnalysis | None
    breakdown: TaskBreakdown | None

    @model_validator(mode="after")
    def check_bundle(self) -> Self:
        if self.intent == "execution":
            if (
                self.analysis is None
                or self.analysis.verdict != "ready"
                or self.analysis.single_delivery is not None
                or self.breakdown is None
            ):
                raise ValueError("最小执行计划须包含已定稿需求和完整分派")
        elif self.analysis is not None or self.breakdown is not None:
            raise ValueError("非执行意图不允许提供执行计划")
        if not self.message.strip():
            raise ValueError("项目经理答复不能为空")
        return self
