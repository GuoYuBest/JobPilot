"""开发角色的执行回执和可供入口逐项核实的复用依据。"""

import re
from pathlib import PureWindowsPath
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from pydantic_core import PydanticCustomError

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


def require_output_fields(schema: dict[str, Any]) -> None:
    """旧快照可省略新增空字段，模型输出契约仍须列出全部字段。"""
    schema["required"] = list(schema["properties"])


class ReuseCheck(BaseModel):
    """实查接口，补充或放弃复用须说明具体缺口。"""

    model_config = _REPORT_CONFIG
    source: Literal["langchain", "project", "stdlib", "dependency"]
    interface: Evidence
    decision: Literal["reused", "extended", "rejected"]
    reason: Evidence
    verification: Evidence


class ReuseReview(BaseModel):
    """列核对结果，无 LangChain 候选须说明适用范围。"""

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


class CodeLocation(BaseModel):
    """待核实的代码位置。"""

    # 不预先 strip，避免换行、制表符等被静默修正为有效位置。
    model_config = ConfigDict(
        extra="forbid",
        hide_input_in_errors=True,
        strict=True,
        frozen=True,
        json_schema_extra=require_output_fields,
    )
    path: str = Field(max_length=160)
    symbol: str = Field(max_length=96)
    line: Annotated[int, Field(ge=1)] | None
    interface: Annotated[Evidence, Field(max_length=160)] | None
    end_line: Annotated[int, Field(ge=1)] | None = Field(
        default_factory=lambda: None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_location(self) -> Self:
        if self.end_line is not None and (self.line is None or self.line > self.end_line):
            raise PydanticCustomError("location_range", "代码位置须从有效起始行开始且行号不能倒序")
        if any(
            not re.fullmatch(r"\w[\w.-]*", part)
            or part.endswith(".")
            or PureWindowsPath(part).is_reserved()
            for part in self.path.split("/")
        ):
            raise PydanticCustomError("location_path", "代码位置须使用仓库相对路径")
        if not all(part.isidentifier() for part in self.symbol.split(".")):
            raise PydanticCustomError("location_symbol", "代码符号须为标识符或点分限定名")
        if self.interface is not None and (
            not self.interface.isprintable()
            or not self.interface
            or self.interface.strip() != self.interface
        ):
            raise PydanticCustomError("location_interface", "接口说明须为非空单行文本")
        return self


class CallSite(BaseModel):
    """两端引用同项 locations，行号指向调用表达式。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    caller: int = Field(ge=1, le=3)
    callee: int = Field(ge=1, le=3)
    line: int = Field(ge=1, le=9_999_999_999)


def validate_call_sites(calls: tuple[CallSite, ...], count: int) -> None:
    if len(set(calls)) != len(calls) or any(max(c.caller, c.callee) > count for c in calls):
        raise ValueError("调用关系须去重，且只能引用本项已有定位")


class DevelopmentHandoff(BaseModel):
    """仅传行为变化及自检结果供依赖项核对。"""

    model_config = ConfigDict(
        **_REPORT_CONFIG,
        strict=True,
        frozen=True,
        str_max_length=512,
        json_schema_extra=require_output_fields,
    )
    change: Evidence
    verification: Evidence
    passed: bool
    root_cause: Evidence | None
    locations: tuple[CodeLocation, ...] = Field(max_length=3)
    calls: tuple[CallSite, ...] = Field(
        default_factory=tuple, max_length=3, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def _check_calls(self) -> Self:
        validate_call_sites(self.calls, len(self.locations))
        for call in self.calls:
            caller = self.locations[call.caller - 1]
            if (
                caller.line is not None
                and call.line < caller.line
                or (caller.end_line is not None and call.line > caller.end_line)
            ):
                raise ValueError("调用行须在已知调用方范围内")
        return self


class ExecutionReport(BaseModel):
    """明确报告执行结果，CLI 正常退出不代表成功。"""

    model_config = _REPORT_CONFIG
    status: Literal["completed", "blocked", "failed"]
    message: str
    reuse_review: ReuseReview | None
    handoff: DevelopmentHandoff | None

    def check_development(self, *, is_repair: bool) -> None:
        if self.status != "completed":
            return
        if not self.handoff or not self.handoff.passed:
            raise ValueError("开发完成须提交已通过的针对性自检依据")
        if is_repair and not self.handoff.root_cause:
            raise ValueError("修复完成须说明缺陷根因")

    @model_validator(mode="after")
    def validate_completion(self) -> Self:
        if self.status == "completed" and self.reuse_review is None:
            raise ValueError("完成回执缺少复用依据")
        return self


class StandaloneTestReport(ExecutionReport):
    """单独测试无需开发交接。"""

    handoff: None
