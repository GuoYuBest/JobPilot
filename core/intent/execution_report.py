"""开发角色的执行回执和可供入口逐项核实的复用依据。"""

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

_REPORT_CONFIG = ConfigDict(
    extra="forbid", hide_input_in_errors=True, str_strip_whitespace=True, str_min_length=1
)


def _reject_placeholder(value: str) -> str:
    if value.casefold() in {
        "-",
        "n/a",
        "none",
        "null",
        "todo",
        "无",
        "不适用",
        "未核对",
        "待补充",
        "未知",
        "无证据",
    }:
        raise ValueError("验证依据不能仅填占位符")
    return value


Evidence = Annotated[str, AfterValidator(_reject_placeholder)]


class ReuseCheck(BaseModel):
    """一个实际核对过的候选接口。补充或放弃复用时须说明具体缺口。"""

    model_config = _REPORT_CONFIG
    source: Literal["langchain", "project", "stdlib", "dependency"]
    interface: Evidence
    decision: Literal["reused", "extended", "rejected"]
    reason: Evidence
    verification: Evidence


class ReuseReview(BaseModel):
    """列明核对结果。没有 LangChain 候选时必须说明适用范围。"""

    model_config = _REPORT_CONFIG
    checks: tuple[ReuseCheck, ...] = Field(min_length=1)
    langchain_not_applicable_reason: Evidence | None

    @model_validator(mode="after")
    def validate_checks(self) -> Self:
        has_langchain = any(check.source == "langchain" for check in self.checks)
        has_exclusion_reason = self.langchain_not_applicable_reason is not None
        if has_langchain == has_exclusion_reason:
            raise ValueError("须提供 LangChain 接口核对记录或不适用的具体理由，二者不能并存")
        return self


class DevelopmentHandoff(BaseModel):
    """供依赖项核对的行为变化及自检结果，不传递整份开发答复。"""

    model_config = ConfigDict(**_REPORT_CONFIG, strict=True, frozen=True, str_max_length=512)
    change: Evidence
    verification: Evidence
    passed: bool
    root_cause: Evidence | None


class ExecutionReport(BaseModel):
    """角色必须明确报告执行结果。CLI 正常退出只表示它完成了回答。"""

    # CLI 的严格输出要求每个属性必填。读取旧版受阻和失败回执时允许缺少复用记录。
    model_config = ConfigDict(**_REPORT_CONFIG, json_schema_serialization_defaults_required=True)
    status: Literal["completed", "blocked", "failed"]
    message: str
    reuse_review: ReuseReview | None = Field(default_factory=lambda: None)
    # 已保存的旧回执没有交接记录。只在接收新开发回执时核对本轮要求。
    handoff: DevelopmentHandoff | None = Field(default_factory=lambda: None)

    @model_validator(mode="after")
    def validate_completion(self) -> Self:
        if self.status == "completed" and self.reuse_review is None:
            raise ValueError("完成回执缺少复用依据")
        return self
