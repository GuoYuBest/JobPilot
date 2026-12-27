"""保留旧项目经理复盘的退役回执契约。"""

import argparse
import sys
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from workbench.agents import Role
from workbench.capture.desktop_source import check_text

from .intent.task_state import TaskPhase, TaskStatus

_LIMIT = 20


type ReviewText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=350),
    AfterValidator(check_text),
]
type Destination = Literal["engineering", "rag_candidate", "training_candidate", "needs_evidence"]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)


class _Issue(_Record):
    id: int
    event: str
    description: str
    role: Role | None
    phase: str | None
    count: int
    model_output_error: bool = False


class _Evidence(_Record):
    status: TaskStatus
    phase: TaskPhase
    commit: str | None
    completed_ids: tuple[int, ...]
    issues: tuple[_Issue, ...]
    partial: bool


class _Suggestion(_Record):
    issue_id: int = Field(ge=1, le=_LIMIT)
    destination: Destination
    next_step: ReviewText


class _Advice(_Record):
    summary: ReviewText
    suggestions: tuple[_Suggestion, ...] = Field(max_length=_LIMIT)


class RetrospectiveResult(_Record):
    """确认事实和模型建议分别返回，均不产生执行或审核授权。"""

    status: Literal["reviewed", "unavailable", "error"]
    request_id: str | None = None
    revision: int | None = None
    evidence: _Evidence | None = None
    advice: _Advice | None = None
    message: str


def run_retrospective(
    request_id: str, *, expected_revision: int | None = None
) -> RetrospectiveResult:
    """报告旧复盘入口已退役。"""
    return RetrospectiveResult(
        status="unavailable",
        message="旧项目经理复盘入口已退役。原任务记录仍可查询。",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--request", required=True, help="已结束的工作台请求编号")
    parser.add_argument("--revision", type=int, help="原任务当前版本")
    args = parser.parse_args()
    result = run_retrospective(args.request, expected_revision=args.revision)
    sys.stdout.buffer.write((result.model_dump_json() + "\n").encode("utf-8"))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
