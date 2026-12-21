"""把本机监测与代码评测的已有证据投影为只读案例，禁止接入训练写路径。"""

import hashlib
import json
import logging
import re
import sqlite3
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from fastapi import HTTPException

from workbench.capture.candidates import CandidateNotFoundError
from workbench.capture.case_events import Incident, Row, monitor_incident
from workbench.capture.cases import CaseDetail, list_cases, process_case
from workbench.evaluation.issue_records import Decision, IssueCase
from workbench.evaluation.issue_store import read_issue_history
from workbench.logger.llm_log import is_incident

from .event_feed import iter_history
from .monitor_events import MonitorEvent
from .swe_api import Outcome, attach_assistance, read_swe_history

_logger = logging.getLogger("uvicorn.monitor")
_FAILURES = {"unresolved": "未通过验收", "error": "执行出错", "blocked": "执行受阻"}
_FINDINGS = {"failure": "角色报告失败或受阻", "review": "审查发现缺陷", "test": "独立测试发现缺陷"}
_LIMIT = 512


def _hash(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


@dataclass
class _Trace:
    request: str | None
    time: datetime | None = None
    events: list[Incident] = field(default_factory=list)
    build: str | None = None
    outcome: str = "unknown"
    gap: bool = False

    def add(self, event: Incident) -> None:
        if len(self.events) < _LIMIT:
            self.events.append(event)
        else:
            self.gap = True

    def supplement_count(self, count: int, event: Incident) -> None:
        """归档计数可能很大，仅补充未见的次数，并限制实际展开数量。"""
        missing = count - sum(e.event == event.event for e in self.events)
        if missing > 0:
            remaining = _LIMIT - len(self.events)
            self.gap |= missing > remaining
            self.events.extend([event] * min(missing, remaining))


def _logs(directory: Path) -> tuple[dict[str, _Trace], bool]:
    groups: dict[str, _Trace] = {}
    contexts: dict[tuple[str, str, str | None, str | None], MonitorEvent] = {}
    anonymous: Counter[str] = Counter()
    incomplete = False
    for row in iter_history(directory):
        if row is None:
            incomplete = True
            continue
        key = row.request_id
        if key == "-":
            if not is_incident(row.event, row.level, row.status) or row.event.endswith(
                ".requested"
            ):
                continue
            stamp = _hash((row.timestamp.isoformat(), row.event, row.role))
            anonymous[stamp] += 1
            key = f"unbound:{stamp}:{anonymous[stamp]}"
        trace = groups.setdefault(
            key, _Trace(None if row.request_id == "-" else row.request_id, row.timestamp)
        )
        if row.event == "request.started":
            trace.build = row.build_id
        if row.event in ("request.finished", "request.paused", "request.cancelled"):
            trace.outcome = row.status or row.event
        if row.event == "agent.repair.completed" and not any(
            e.event == "agent.defects" for e in trace.events
        ):
            trace.add(monitor_incident(row))
        if not is_incident(row.event, row.level, row.status):
            continue
        call = (key, row.event.partition(".")[0], row.agent_call_id, row.role)
        if row.event.endswith(".requested"):
            contexts[call] = row
            continue
        event = monitor_incident(row, contexts.get(call))
        if row.event == "request.finished":
            event = Incident(row.event, "开发请求结束，结果为失败或受阻", time=event.time)
        trace.add(event)
    return groups, incomplete


def _merge(trace: _Trace, events: list[Incident]) -> None:
    """同一时间的同一信号只在跨来源时抵扣，保留原来源内的重复次数。"""
    counts = Counter((e.time, e.event) for e in trace.events)
    for event in events:
        key = (event.time, event.event)
        if counts[key]:
            counts[key] -= 1
        else:
            trace.add(event)


def _observations(issue: IssueCase, trace: _Trace) -> None:
    extra = []
    for item in issue.timeline.events:
        if trace.time is None:
            trace.time = item.timestamp
        if not is_incident(item.event, "INFO", item.status) or item.event.endswith(".requested"):
            continue
        try:
            row = MonitorEvent(
                timestamp=item.timestamp,
                level="INFO",
                event=item.event,
                request_id=issue.request_id,
                status=item.status,
            )
        except ValueError:
            trace.gap = True
            continue
        extra.append(monitor_incident(row))
    _merge(trace, extra)
    for finding in issue.timeline.findings:
        if finding.source in _FINDINGS:
            trace.add(
                Incident("issue." + finding.source, _FINDINGS[finding.source], finding.source)
            )
    trace.gap |= bool(issue.timeline.gaps)
    if issue.build and re.fullmatch("[a-f0-9]{16}", issue.build):
        trace.build = trace.build or issue.build


@dataclass
class _Trial:
    round_id: str
    case: str
    arm: str
    request: str | None
    created: datetime | None = None
    result: Outcome | None = None
    issue: IssueCase | None = None
    base: str | None = None
    decision: Decision = "pending"

    def attach(self, trace: _Trace) -> None:
        if self.issue:
            _observations(self.issue, trace)
            trace.outcome = self.issue.result
        if self.result:
            trace.outcome = self.result.status
            trace.time = trace.time or self.created
            # 只补日志和复盘未覆盖的失败次数，不使用命令、输出或题面。
            failures = sum(
                tool.status == "failed"
                for turn in self.result.tool_trace or ()
                for response in turn.responses
                for tool in response.tools
            )
            if self.result.gp and self.result.gp.actions:
                failures = max(failures, sum(a.failed for a in self.result.gp.actions))
            if self.result.gp and self.result.gp.repair_rounds:
                observed = sum(
                    e.event
                    in {"agent.defects", "agent.repair.completed", "issue.review", "issue.test"}
                    for e in trace.events
                )
                trace.supplement_count(
                    self.result.gp.repair_rounds - observed,
                    Incident("evaluation.repair", "工作台曾因代码缺陷返修", "evaluation"),
                )
            trace.supplement_count(failures, Incident("tool.failed", "代码评测工具调用失败"))
            assist = self.result.gemma_assist
            if assist and assist.usage:
                for stage in assist.usage.stages:
                    trace.supplement_count(
                        stage.failures,
                        Incident("retrieval." + stage.stage, "评测中 Gemma 辅助失败", stage.stage),
                    )
        if trace.outcome in _FAILURES:
            trace.add(
                Incident(
                    "evaluation." + trace.outcome,
                    "代码评测" + _FAILURES[trace.outcome],
                    "evaluation",
                    self.created.isoformat() if self.created else None,
                    elapsed_ms=self.result.elapsed_ms if self.result else None,
                )
            )


def _render(key: str, trace: _Trace, trial: _Trial | None = None) -> Row:
    events = sorted(
        trace.events,
        key=lambda e: (e.time is None, datetime.fromisoformat(e.time).timestamp() if e.time else 0),
    )
    primary = next((e for e in events if e.event == "codex.timeout"), events[0])
    if trace.gap:
        events.append(Incident("capture.gap", "部分事件缺失或超过展示上限"))
    title = primary.message
    origin = "monitor"
    request = trace.request
    if trial:
        origin = "evaluation"
        arm = "工作台" if trial.arm == "platform" else "Codex 直连"
        label = _FAILURES.get(trace.outcome, "执行中出现异常")
        title = f"{trial.case} · {arm}{label}"
    elif primary.event.startswith("desktop."):
        origin = "desktop"
        request = None
    record: Row = dict(
        id=("e-" if trial else "l-") + _hash(key)[:32],
        request_id=request,
        origin=origin,
        time=trace.time.astimezone(UTC).isoformat() if trace.time else None,
        title=title,
        stage=primary.stage or ("evaluation" if trial else "unknown"),
        status="pending",
        rag=False,
        gemma=False,
        event_count=len(events),
        events=[asdict(e) for e in events],
        outcome=trace.outcome,
        build=trace.build,
        revision=trial.base if trial else None,
        samples=[],
        draft=None,
        reviewer=None,
        verification=None,
        rag_document=None,
        training_json=None,
    )
    if trial:
        record["round_id"] = trial.round_id
    record["version"] = _hash(record)
    return record


def _trials(directory: Path, reports: Path | None) -> tuple[list[_Trial], bool]:
    trials: dict[tuple[str, str, str], _Trial] = {}
    incomplete = False
    try:
        history = read_swe_history(directory)
        incomplete = bool(history.skipped)
        if reports:
            attach_assistance(history.reports, reports)
        for report in history.reports:
            for case in report.cases:
                for arm, result in (("platform", case.platform), ("direct", case.direct)):
                    if result:
                        key = report.id, case.id, arm
                        trials[key] = _Trial(
                            *key,
                            result.request_id,
                            datetime.fromisoformat(report.created),
                            result,
                            base=case.base,
                        )
    except (OSError, HTTPException, ValueError, RuntimeError):
        incomplete = True
    try:
        issues, skipped = read_issue_history()
        incomplete |= bool(skipped)
        for issue, decision in issues:
            key = issue.round_id, issue.case, "platform"
            trial = trials.setdefault(key, _Trial(*key, issue.request_id))
            if trial.request and trial.request != issue.request_id:
                incomplete = True
                continue
            trial.request = issue.request_id
            trial.issue = issue
            trial.decision = decision
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        incomplete = True
    return list(trials.values()), incomplete


def _supplement(detail: Row, log: _Trace | None) -> Row:
    """原日常编号和来源不变，显示旧摘要遗漏的中途错误。"""
    if not log or not log.events:
        return detail
    stored = [Incident(**e) for e in detail["events"]]
    combined = _Trace(log.request, log.time, stored.copy(), log.build, log.outcome)
    captured = any(old.event == "capture.failure" for old in stored)
    _merge(combined, [e for e in log.events if not (e.event == "request.finished" and captured)])
    if (log.gap or combined.gap) and not any(e.event == "capture.gap" for e in stored):
        combined.events.append(Incident("capture.gap", "部分事件缺失或超过展示上限"))
    if combined.events != stored:
        combined.events.sort(
            key=lambda e: datetime.fromisoformat(e.time).timestamp() if e.time else float("inf")
        )
        detail["events"] = [asdict(event) for event in combined.events]
        detail["event_count"] = len(combined.events)
        # 外部只读事件不参与日常案例的版本校验或复盘写入。
    return detail


def read_history(
    directory: Path,
    case_id: str | None = None,
    *,
    reports: Path | None = None,
    include_events: bool = False,
) -> Row:
    """列表与详情都读取同一组来源。只转换固定标签，读操作不生成样本。"""
    trials, incomplete = _trials(directory, reports)
    try:
        logs, gap = _logs(directory)
        incomplete |= gap
    except (OSError, ValueError, RuntimeError):
        logs = {}
        incomplete = True
    if case_id and "-" not in case_id:
        detail = process_case(CaseDetail(id=case_id))
        return _supplement(detail, logs.get(detail["request_id"]))
    records = []
    seen: set[str] = set()
    for trial in trials:
        key = trial.request or f"{trial.round_id}:{trial.case}:{trial.arm}"
        if key in seen:
            incomplete = True
            continue
        seen.add(key)
        trace = logs.pop(key, _Trace(trial.request, trial.created))
        trial.attach(trace)
        if trace.events:
            record = _render(key, trace, trial)
            if include_events and trial.issue:
                record["status"] = "dismissed" if trial.decision == "dismiss" else trial.decision
                # 仅在本机统计路径保留结构化工具原因，不改变原始案例及页面契约。
                failures: dict[str, list[tuple[str | None, str]]] = {}
                for e in trial.issue.timeline.events:
                    if e.event == "tool.failed" and e.reason:
                        failures.setdefault(e.timestamp.isoformat(), []).append((e.tool, e.reason))
                for event in record["events"]:
                    if event["event"] == "tool.failed" and (matches := failures.get(event["time"])):
                        event["failure"] = matches.pop()
            records.append(record)
    try:
        daily = list_cases(include_events=True) if include_events else list_cases()
    except (sqlite3.Error, OSError, RuntimeError):
        if not records and not any(t.events for t in logs.values()):
            raise
        _logger.error("日常案例库暂不可用")
        daily = {"items": [], "invalid": 0}
        incomplete = True
    items = []
    for row in daily["items"]:
        key = row["request_id"]
        if key in seen:
            incomplete = True
            continue
        log = logs.pop(key, None)
        if log and log.events:
            try:
                detail = _supplement(
                    row if include_events else process_case(CaseDetail(id=row["id"])), log
                )
            except (CandidateNotFoundError, ValueError, sqlite3.Error, OSError, RuntimeError):
                incomplete = True
                logs[key] = log
                continue
            row = {name: detail[name] for name in row}
        items.append(row)
    for key, trace in logs.items():
        if trace.events:
            records.append(_render(key, trace))
    if case_id is not None:
        for record in records:
            if record["id"] == case_id:
                return record
        raise CandidateNotFoundError
    for record in records:
        items.append(
            {
                k: v
                for k, v in record.items()
                if (include_events and k == "events")
                or k
                not in {
                    "events",
                    "outcome",
                    "build",
                    "revision",
                    "samples",
                    "draft",
                    "reviewer",
                    "verification",
                    "rag_document",
                    "training_json",
                }
            }
        )
    items.sort(key=lambda row: row["time"] or "", reverse=True)
    return dict(
        items=items, invalid=daily["invalid"], **({"incomplete": True} if incomplete else {})
    )
