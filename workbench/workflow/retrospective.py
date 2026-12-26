"""从已结束的工作台任务生成只读项目经理复盘。"""

import argparse
import os
import sqlite3
import sys
from collections import Counter
from typing import Annotated, Literal

from langchain_core.globals import get_debug, get_verbose
from langchain_core.prompts import ChatPromptTemplate
from langsmith import tracing_context
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from backend.config import DevelopmentSettings, get_development_settings
from workbench.agents import Role
from workbench.capture.case_events import monitor_incident
from workbench.capture.desktop_source import check_text
from workbench.logger import request_context
from workbench.logger.event_labels import MATERIAL_FAILURES
from workbench.logger.llm_log import get_llm_log_directory, is_incident
from workbench.models.codex_judge import request_judgment
from workbench.models.codex_workspace import CHILD_MARKER, configured_codex_model, in_evaluation
from workbench.monitor.backend.event_feed import iter_history

from .intent.output_schema import parse_role_output, render_role_schema
from .intent.task_state import TaskPhase, TaskStatus
from .task_store import DevelopmentTask, read_task_snapshot

_LIMIT = 20
_TERMINAL_FAILURES = {"failed", "blocked", "cancelled"}
_MODEL_ANSWER_FAILURES = frozenset(
    MATERIAL_FAILURES[key]
    for key in ("json", "duplicate", "range", "schema", "unexpected", "empty")
)
_MATERIAL_EVENTS = frozenset(
    ("material.diff", "material.read", "material.test", "material.handoff")
)
_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "你是工作台项目经理。为已结案的任务做一次只读复盘。"
            "仅根据宿主给出的脱敏证据，用简短中文总结已核实结果。"
            "每条已编号问题都给出一条可追溯建议。工程问题选 engineering。"
            "仅在已确认交付且证据完整时建议 rag_candidate。"
            "只有标为 model_output_error 的已观察到的输出错误才可建议 training_candidate，"
            "明确仍需另行核对真实输入和正确输出。缺少依据时选 needs_evidence。"
            "候选全部待人工核验。勿猜根因、填写原始内容或发布。",
        ),
        ("human", "已核实的脱敏证据\n{evidence}"),
    ]
)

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


def _collect(task: DevelopmentTask, settings: DevelopmentSettings) -> _Evidence | None:
    current = task.state
    events: Counter[tuple[str, str, Role | None, str | None, bool]] = Counter()
    saw_start = saw_end = active = False
    partial = False
    try:
        for row in iter_history(get_llm_log_directory(settings.logging)):
            if row is None:
                partial = True
                continue
            if row.request_id != task.request_id:
                continue
            if row.event in ("request.started", "request.resumed", "agent.started"):
                saw_start |= row.event == "request.started"
                active = True
            elif row.event in ("request.finished", "request.cancelled"):
                active = False
                saw_end = True
            if row.event in (
                "request.finished",
                "codex.requested",
                "gemma.requested",
            ) or not is_incident(row.event, row.level, row.status):
                continue
            item = monitor_incident(row)
            incorrect_output = (
                row.event in _MATERIAL_EVENTS
                and row.status == "failed"
                and row.failure_reason in _MODEL_ANSWER_FAILURES
            )
            key = row.event, item.message, row.role, item.stage, incorrect_output
            if key in events or len(events) < _LIMIT:
                events[key] += 1
            else:
                partial = True
    except (OSError, ValueError, RuntimeError):
        partial = True
    if active:
        return None

    for run, (_, report) in zip(
        current.receipt_runs(include_interrupted_prefix=True), current.saved_reports(), strict=False
    ):
        if report.status not in ("blocked", "failed", "defects"):
            continue
        key = (
            "receipt",
            {"blocked": "角色回执受阻", "failed": "角色回执失败", "defects": "角色回执发现缺陷"}[
                report.status
            ],
            run.role,
            run.phase,
            False,
        )
        if key in events or len(events) < _LIMIT:
            events[key] += 1
        else:
            partial = True
    issues = tuple(
        _Issue(
            id=i,
            event=event,
            description=description,
            role=role,
            phase=phase,
            count=count,
            model_output_error=error,
        )
        for i, ((event, description, role, phase, error), count) in enumerate(events.items(), 1)
    )
    return _Evidence(
        status=current.status,
        phase=current.phase,
        commit=task.delivery.commit_id if task.delivery else None,
        completed_ids=current.completed_ids,
        issues=issues,
        partial=partial or not (saw_start and saw_end),
    )


def _ask_manager(evidence: _Evidence, settings: DevelopmentSettings) -> _Advice:
    model, _ = settings.resolve_role(None, planning=True)
    with request_context(), tracing_context(enabled=False):
        answer = request_judgment(
            _PROMPT.format_prompt(evidence=evidence.model_dump_json()),
            settings=settings,
            model=model or configured_codex_model(),
            schema=render_role_schema(_Advice),
        )
    return parse_role_output(_Advice, answer)


def _check_suggestions(evidence: _Evidence, advice: _Advice) -> None:
    issues = {issue.id: issue for issue in evidence.issues}
    if sorted(issues) != sorted(item.issue_id for item in advice.suggestions):
        raise ValueError("建议与已记录的问题编号不符")
    for item in advice.suggestions:
        if item.destination == "rag_candidate" and (not evidence.commit or evidence.partial):
            raise ValueError("无法核实 RAG 候选的交付或监测依据")
        if (
            item.destination == "training_candidate"
            and not issues[item.issue_id].model_output_error
        ):
            raise ValueError("缺少模型答复出错的证据")


def run_retrospective(
    request_id: str, *, expected_revision: int | None = None
) -> RetrospectiveResult:
    """仅可信本机入口可复盘终态任务。不会写入任务、候选库或训练产物。"""
    if CHILD_MARKER in os.environ or in_evaluation() or get_debug() or get_verbose():
        return RetrospectiveResult(status="unavailable", message="仅可信本机入口可执行只读复盘。")
    try:
        task = read_task_snapshot(request_id)
        if (
            task is None
            or task.is_evaluation
            or (task.delivery is None and task.state.status not in _TERMINAL_FAILURES)
            or (expected_revision is not None and task.revision != expected_revision)
        ):
            return RetrospectiveResult(
                status="unavailable", message="未核实可复盘的原任务终态或版本。"
            )
        settings = get_development_settings()
        evidence = _collect(task, settings)
        if not settings.enabled or evidence is None:
            return RetrospectiveResult(
                status="unavailable", message="复盘入口已关闭或原请求仍有活动记录。"
            )
    except (OSError, ValueError, sqlite3.Error):
        return RetrospectiveResult(status="error", message="原任务证据读取失败。")

    try:
        advice = _ask_manager(evidence, settings)
        _check_suggestions(evidence, advice)
        if read_task_snapshot(task.request_id) != task:
            raise ValueError("原任务版本已变化")
    except Exception:
        return RetrospectiveResult(
            status="error",
            request_id=task.request_id,
            revision=task.revision,
            evidence=evidence,
            message="项目经理复盘结果未确认，保留已核对的原任务证据。",
        )
    return RetrospectiveResult(
        status="reviewed",
        request_id=task.request_id,
        revision=task.revision,
        evidence=evidence,
        advice=advice,
        message="项目经理已提交复盘建议。候选待核验。",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--request", required=True, help="已结束的工作台请求编号")
    parser.add_argument("--revision", type=int, help="原任务当前版本")
    args = parser.parse_args()
    result = run_retrospective(args.request, expected_revision=args.revision)
    sys.stdout.buffer.write((result.model_dump_json() + "\n").encode("utf-8"))
    return 0 if result.status == "reviewed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
