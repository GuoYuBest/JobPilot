"""固定原生测试角色的宿主注册参数和结构化回执。"""

import json
import tomllib
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

from .pilot_developer import PilotRunId

_ROLE_FILE = Path(__file__).resolve().with_name("pilot-tester.toml")
PilotCandidateTree = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
PilotCheckId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")]
PilotCheckIds = Annotated[tuple[PilotCheckId, ...], Field(min_length=1, max_length=32)]
_DESCRIPTION = TypeAdapter(Annotated[str, StringConstraints(min_length=1, max_length=512)])


def pilot_tester_description() -> str:
    with _ROLE_FILE.open("rb") as handle:
        description = _DESCRIPTION.validate_python(tomllib.load(handle)["description"], strict=True)
    if not description.strip() or "\n" in description or "\r" in description:
        raise ValueError("原生测试角色缺少有效公开描述")
    return description


def pilot_tester_role_args() -> tuple[str, str, str, str]:
    """可信宿主将固定参数加入原生启动参数列表，禁止交给 Shell 解释。"""
    description = json.dumps(pilot_tester_description(), ensure_ascii=False)
    config_file = json.dumps(_ROLE_FILE.as_posix(), ensure_ascii=False)
    return (
        "-c",
        f"agents.pilot_tester.description={description}",
        "-c",
        f"agents.pilot_tester.config_file={config_file}",
    )


class PilotTestOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    check_id: PilotCheckId
    outcome: Literal["passed", "failed", "unverified"]


type PilotTestReason = Literal[
    "timeout", "tool_unavailable", "stream_interrupted", "evidence_unavailable"
]


class PilotTestResult(PilotTestOutcome):
    """可信宿主记录的实际结果及固定诊断。"""

    reason: PilotTestReason | None = Field(default=None, exclude_if=lambda value: value is None)
    timeout_seconds: int | None = Field(default=None, ge=1, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def check_reason(self) -> Self:
        if self.reason is not None and self.outcome != "unverified":
            raise ValueError("技术诊断须对应未验证的检查")
        return self


class PilotTesterReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    task_id: PilotRunId
    developer_call_id: PilotRunId
    call_id: PilotRunId
    candidate_tree: PilotCandidateTree
    status: Literal["passed", "failed", "blocked"]
    results: tuple[PilotTestOutcome, ...] = Field(max_length=32)

    @model_validator(mode="after")
    def check_results(self) -> Self:
        if len({result.check_id for result in self.results}) != len(self.results):
            raise ValueError("测试回执包含重复检查编号")
        if self.status == "passed" and (
            not self.results or any(result.outcome != "passed" for result in self.results)
        ):
            raise ValueError("通过回执须逐项通过")
        if self.status == "failed" and not any(
            result.outcome == "failed" for result in self.results
        ):
            raise ValueError("失败回执须报告已失败的检查")
        return self
