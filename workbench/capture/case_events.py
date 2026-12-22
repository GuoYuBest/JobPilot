"""只从本机日常采集请求提取故障证据。旧请求按可信来源回查白名单事件。"""

import json
from dataclasses import dataclass, replace
from typing import Any, Literal

from pydantic import TypeAdapter

from backend.config import get_development_settings
from workbench.agents import Role
from workbench.logger.llm_log import (
    INCIDENT_FIELDS,
    INCIDENT_LIMIT,
    IncidentBuffer,
    get_llm_log_directory,
    is_failure_event,
    is_incident,
)
from workbench.logger.workflow_progress import MAX_TASKS
from workbench.monitor.backend.event_feed import iter_history
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.workflow.intent.work_plan import CodeDefect

from .candidate_review import Review, ReviewConflictError
from .candidate_sources import _actor, _check_source, _row, report_source
from .desktop_source import DesktopErrors, check_text
from .sample_store import ReviewSource, SampleStore

type Row = dict[str, Any]
type RepairAssessment = Literal["evidence_pending", "business_defect", "workbench_blocker"]


@dataclass(frozen=True, slots=True)
class Incident:
    event: str
    message: str
    stage: str | None = None
    time: str | None = None
    role: str | None = None
    model: str | None = None
    elapsed_ms: float | None = None


_DRAFT_SYMPTOMS = {
    "capture.preflight_unsupported": "计划要求开工测试签收，当前没有适用的签收通道",
    "capture.preflight_unverified": "宿主未能核实开工测试与首处生产改动的先后",
    "capture.failure": "开发请求报告失败、受阻或服务不可用",
    "desktop.reported": "桌面 Codex 报告本阶段发生错误",
    "execution.report": "执行回执报告失败或受阻",
    "request.finished": "开发请求结束时报告异常",
}


def _preflight_unsupported(outcome: Row) -> bool:
    return (
        outcome["status"] == "unavailable"
        and outcome.get("task_status") == "blocked"
        and outcome.get("stop_reason") == "preflight_unsupported"
    )


def repair_assessment(outcome: Row) -> RepairAssessment | None:
    """只评估当前批次的处理方向，不改变任务状态或授权。"""
    if _preflight_unsupported(outcome):
        return "workbench_blocker"
    if outcome["status"] == "delivery_confirmed" or outcome.get("task_status") in (
        "completed",
        "cancelled",
        "cancel_requested",
    ):
        return None
    if (
        outcome["status"] != "clarify"
        or outcome.get("task_status") != "waiting_confirmation"
        or outcome.get("stop_reason") != "repair_limit"
    ):
        return "evidence_pending"
    feedback = outcome.get("feedback")
    if not isinstance(feedback, dict) or feedback.get("receipts_matched") is not True:
        return "evidence_pending"
    receipts = feedback.get("receipts")
    if not isinstance(receipts, list) or not receipts or not isinstance(receipts[-1], dict):
        return "evidence_pending"
    finding = receipts[-1]
    proof = finding.get("proof")
    if (
        finding.get("status") != "defects"
        or not isinstance(proof, dict)
        or proof.get("is_confirmed") is not True
    ):
        return "evidence_pending"
    if finding.get("phase") == "test" and finding.get("role") == Role.TEST_ENGINEER.value:
        task = finding.get("task_id")
        if (
            finding.get("passed") is not False
            or type(task) is not int
            or not 1 <= task <= MAX_TASKS
            or not (proof.get("has_test_failure") is True or proof.get("has_verified") is True)
        ):
            return "evidence_pending"
    elif finding.get("phase") == "review" and finding.get("role") == Role.CODE_REVIEWER.value:
        if (
            "task_id" not in finding
            or finding["task_id"] is not None
            or finding.get("review") != "defects"
            or proof.get("diff_read") is not True
            or proof.get("review_complete") is not True
        ):
            return "evidence_pending"
    else:
        return "evidence_pending"
    defects = finding.get("defects")
    if not isinstance(defects, list) or not 1 <= len(defects) <= 32:
        return "evidence_pending"
    try:
        if _actor(finding, {}) is None:
            return "evidence_pending"
        # 已配对的采集回执在编排器中核对过缺陷归属，旧投影缺少定位证据时仍待核实。
        for defect in defects:
            if CodeDefect.model_validate(defect).task_id == finding["task_id"]:
                return "evidence_pending"
    except (KeyError, ValueError):
        return "evidence_pending"
    return "business_defect"


def draft_failure(events: list[Incident], outcome: Row) -> Row | None:
    """从已校验的案例来源生成待核验草稿。证据位置不依赖事件展示顺序。"""
    failure = None
    if _preflight_unsupported(outcome):
        failure = next(
            (event for event in reversed(events) if event.event == "capture.preflight_unsupported"),
            None,
        )
    elif outcome.get("stop_reason") == "preflight_unverified":
        failure = next(
            (event for event in reversed(events) if event.event == "capture.preflight_unverified"),
            None,
        )
    if failure is None and _request_failed(outcome):
        # 已结束请求应先显示本段停止依据。此前的工具异常继续留在事件列表。
        terminal = _receipts(outcome, terminal_only=True)
        failure = next(reversed(terminal), None) or next(
            (event for event in reversed(events) if event.event == "capture.failure"), None
        )
    if failure is None:
        failure = next(
            (
                event
                for event in events
                if event.event in _DRAFT_SYMPTOMS
                or event.event in ("codex.timeout", "gemma.failure", "tool.unconfirmed")
                or is_failure_event(event.event, "INFO", None)
            ),
            None,
        )
    if failure is None:
        return None
    # 桌面报告的说明为自由文本，固定现象仅确认曾有报告。其他事件已使用白名单说明。
    task_status = outcome.get("task_status")
    impact = {
        "blocked": "任务受阻",
        "failed": "任务失败",
        "unconfirmed": "当前步骤结果待核实",
    }.get(task_status if isinstance(task_status, str) else "", "待核实")
    return {
        "symptom": _DRAFT_SYMPTOMS.get(failure.event, failure.message),
        "evidence": {
            "event": failure.event,
            "stage": failure.stage,
            "time": failure.time,
            "role": failure.role,
        },
        "impact": impact,
        "root_cause": "待核实",
        "fix": "待核实",
        "retest": "待核实",
        "evidence_gap": any(event.event == "capture.gap" for event in events),
    }


def _legacy(meta: Row) -> str:
    directory = get_llm_log_directory(get_development_settings().logging)
    buffer = IncidentBuffer()
    started = False
    ended = False
    for item in iter_history(directory):
        if not item or item.request_id != meta["request_id"]:
            continue
        if item.event == "request.started":
            if (
                started
                or not meta["build"]
                or item.build_id != meta["build"]
                or item.entry != meta["source"]
            ):
                return '{"events":[],"gap":true}'
            started = True
        if not started:
            continue
        if item.event in ("request.finished", "request.paused"):
            ended = True
            break
        if is_incident(item.event, item.level, item.status):
            buffer.record(
                item.event, item.model_dump(mode="json", include=INCIDENT_FIELDS, exclude_none=True)
            )
    # 旧日志只能佐证已看到的信号，不能证明中间没有遗漏。
    return json.dumps({"events": buffer.events if ended else [], "gap": True})


def _recorded(data: Row, request: str) -> list[Incident]:
    contexts: dict[tuple[str, str | None, str | None], MonitorEvent] = {}
    events = []
    if (
        set(data) != {"events", "gap"}
        or type(data["gap"]) is not bool
        or not isinstance(data["events"], list)
        or len(data["events"]) > INCIDENT_LIMIT * 2
    ):
        raise ValueError("错误摘要无效")
    for row in data["events"]:
        if not isinstance(row, dict) or row.keys() - INCIDENT_FIELDS:
            raise ValueError("错误摘要字段无效")
        item = MonitorEvent.model_validate_json(json.dumps(row))
        if item.request_id != request or not is_incident(item.event, item.level, item.status):
            raise ValueError("错误不属于当前请求")
        key = (item.event.split(".")[0], item.agent_call_id, item.role)
        if item.event.endswith(".requested"):
            contexts[key] = item
            continue
        prior = contexts.get(key)
        events.append(monitor_incident(item, prior))
    return events


def monitor_incident(item: MonitorEvent, prior: MonitorEvent | None = None) -> Incident:
    """只展示白名单事件的固定说明，排除请求摘要和原始消息。"""
    return Incident(
        item.event,
        item.model_copy(update={"request_summary": None, "tool_action": None}).model_dump(
            include={"message"}
        )["message"],
        item.stage or (prior.stage if prior else None),
        item.timestamp.isoformat(),
        item.role,
        item.model or (prior.model if prior else None),
        item.elapsed_ms,
    )


def _request_failed(outcome: Row) -> bool:
    return (
        outcome["status"] in ("unavailable", "error")
        or outcome.get("task_status") in ("blocked", "failed")
        or outcome.get("stop_reason") == "repair_limit"
    )


def _receipts(outcome: Row, *, terminal_only: bool = False) -> list[Incident]:
    events = []
    feedback = outcome.get("feedback")
    if feedback is not None and not isinstance(feedback, dict):
        raise ValueError("反馈类型无效")
    for receipt in (feedback or {}).get("receipts", []):
        if not isinstance(receipt, dict) or (
            receipt.get("proof") is not None and not isinstance(receipt["proof"], dict)
        ):
            raise ValueError("回执类型无效")
        proof = receipt.get("proof") or {}
        if (
            terminal_only
            and receipt["status"] not in ("failed", "blocked")
            and not (
                receipt["status"] == "defects" and outcome.get("stop_reason") == "repair_limit"
            )
        ):
            continue
        if (
            receipt["status"] in ("failed", "blocked", "defects")
            or receipt.get("passed") is False
            or receipt.get("self_check_passed") is False
            or proof.get("has_test_failure")
            or proof.get("failed")
        ):
            phase = receipt["phase"]
            if phase not in ("document", "breakdown", "task", "repair", "test", "review"):
                raise ValueError("回执阶段无效")
            events.append(
                Incident(
                    "receipt.failed",
                    "角色回执记录失败、受阻或缺陷",
                    phase,
                    role=Role(receipt["role"]).value,
                )
            )
    return events


def collect_events(
    store: SampleStore, snapshot: ReviewSource, reviews: list[Review], days: int
) -> tuple[ReviewSource, list[Incident]]:
    events: list[Incident] = []
    gap = False
    for index, run in enumerate(snapshot.runs):
        meta = _row(run.metadata)
        outcome = _row(run.outcome or "")
        status = outcome["status"]
        if meta["source"] == "desktop_report":
            errors = report_source(run).errors
            events.extend(Incident("desktop.reported", e.message, e.stage) for e in errors)
            continue
        if meta["source"] == "desktop":
            if not reviews:
                return snapshot, []
            if "errors" in outcome:
                errors = TypeAdapter(DesktopErrors).validate_python(outcome["errors"], strict=True)
                events.extend(Incident("desktop.reported", e.message, e.stage) for e in errors)
            continue
        _check_source(meta, run, index > 0)
        task = meta.get("task")
        if task is not None:
            if not isinstance(task, str):
                raise ValueError("任务说明类型无效")
            check_text(" ".join(task.split()))
        if outcome.get("label") != "unverified" or status not in (
            "error",
            "unavailable",
            "routed",
            "delivery_confirmed",
            "unsupported",
            "clarify",
            "cancelled",
            "cancel_requested",
        ):
            return snapshot, []
        data = outcome.get("incidents")
        if data is None and index == 0:
            if snapshot.archive is None:
                archive = _legacy(meta)
                try:
                    store.save_case(snapshot, days, archive=archive, review=snapshot.case_review)
                except ValueError as exc:
                    raise ReviewConflictError from exc
                snapshot = replace(snapshot, archive=archive)
            data = _row(snapshot.archive or "")
        if data is None:
            gap = True
        else:
            events.extend(_recorded(data, meta["request_id"]))
            gap |= data["gap"]
        events.extend(_receipts(outcome))
        if _preflight_unsupported(outcome):
            events.append(
                Incident(
                    "capture.preflight_unsupported",
                    _DRAFT_SYMPTOMS["capture.preflight_unsupported"],
                    "preflight_admission",
                )
            )
        elif (
            status == "unavailable"
            and outcome.get("task_status") == "blocked"
            and outcome.get("stop_reason") == "preflight_unverified"
        ):
            events.append(
                Incident(
                    "capture.preflight_unverified",
                    _DRAFT_SYMPTOMS["capture.preflight_unverified"],
                    "preflight",
                )
            )
        elif _request_failed(outcome):
            events.append(Incident("capture.failure", "开发请求失败、受阻或服务不可用"))
    for review in reviews:
        item = review.item
        if item.result["status"] == "failed":
            events.append(
                Incident(
                    "gemma.failure",
                    "Gemma 调用或结果校验失败",
                    item.candidate["stage"],
                    model=item.candidate["model"],
                )
            )
        elif review.proposal and review.proposal.answer != item.original:
            events.append(
                Incident(
                    "gemma.correction",
                    "Gemma 答复有纠正记录",
                    item.candidate["stage"],
                    model=item.candidate["model"],
                )
            )
    if events and gap:
        events.append(Incident("capture.gap", "历史或截断记录，部分过程可能缺失"))
    return snapshot, events
