"""只投影已收尾的日常工作台调用与独立的桌面旁路批次。"""

from collections import defaultdict
from typing import Any, get_args

from pydantic import TypeAdapter

from backend.config.settings import GemmaStages, LlmSettings
from workbench.agents import Role
from workbench.logger.llm_log import REQUEST_ID_PATTERN, AgentCallId
from workbench.monitor.backend.json_body import parse_unique_json

from .candidate_records import Candidate, SourceRun
from .decisions import Reason, Stage, Use
from .desktop_source import DesktopErrors, DesktopEvidence, DesktopSource, ReportSource
from .session import alias

type _Row = dict[str, Any]
_ID = TypeAdapter(AgentCallId)
_STAGES = get_args(Stage.__value__)
_USE = get_args(Use.__value__)
_REASONS = get_args(Reason.__value__)
_LINKS = ("original_call", "previous_call", "finding_call", "repair_call")


def _row(text: str) -> _Row:
    value = parse_unique_json(text)
    if not isinstance(value, dict) or "is_evaluation" in value:
        raise ValueError("样本字段无效")
    return value


def _actor(row: _Row, owners: dict[str, Role]) -> str | None:
    if row.get("agent_call_id") is None and row.get("call") is None:
        if row.get("event") and "role" in row:
            raise ValueError("角色事件缺少调用编号")
        return None
    call = alias(_ID.validate_python(row["agent_call_id"], strict=True))
    role = Role(row["role"])
    if row["call"] != call or owners.setdefault(call, role) != role:
        raise ValueError("角色调用身份冲突")
    return call


def _check_source(meta: _Row, run: SourceRun, resumed: bool) -> None:
    request = meta["request_id"]
    if (
        type(meta["version"]) is not int
        or meta["version"] != 2
        or not isinstance(request, str)
        or request == "-"
        or not REQUEST_ID_PATTERN.fullmatch(request)
        or alias(request) != run.alias
        or run.resume is not resumed
        or meta["source"] not in (("resume",) if resumed else ("chat", "manual"))
        or meta.keys() - {"version", "request_id", "task", "source", "build", "revision", "stages"}
    ):
        raise ValueError("非日常采集来源")
    _ID.validate_python(run.run, strict=True)
    GemmaStages.model_validate(meta["stages"])


def _check_input(row: _Row, meta: _Row) -> None:
    stage = row["stage"]
    parts = row["candidates"]
    kind = row.get("kind")
    # 只复用采集时的本机模型名校验，不读取当前偏好或连接服务。
    model = LlmSettings.model_validate({"model": row["model"], "base_url": "http://127.0.0.1"})
    if (
        stage not in _STAGES
        or not all(meta["stages"][key] is True for key in stage)
        or row["label"] != "unverified"
        or model.require_gemma() != row["model"]
        or not isinstance(parts, list)
        or not all(isinstance(part, str) for part in parts)
        or row["lengths"] != [len(part) for part in parts]
        or (stage == "g" and kind not in ("read", "diff", "test"))
        or (stage == "h" and kind != "handoff")
        or (stage not in ("g", "h") and kind is not None)
    ):
        raise ValueError("决策来源无效")


def _has_input(result: _Row) -> bool:
    if type(result["called"]) is not bool or result["status"] not in ("success", "failed"):
        raise ValueError("模型调用状态无效")
    if not result["called"] or "messages" not in result:
        return False
    messages = result["messages"]
    if not isinstance(messages, list) or len(messages) not in (2, 3):
        raise ValueError("模型消息不完整")
    for index, row in enumerate(messages):
        if (
            not isinstance(row, dict)
            or set(row) != {"role", "content"}
            or row["role"] != ("system", "user", "assistant")[index]
            or not isinstance(row["content"], str)
            or (index < 2 and not row["content"].strip())
        ):
            raise ValueError("模型消息无效")
    if result["status"] == "failed":
        if result["reason"] not in _REASONS:
            raise ValueError("模型失败原因无效")
    elif len(messages) != 3 or result.get("reason") is not None:
        raise ValueError("模型成功记录缺少答复或状态冲突")
    return True


def _calls(
    run: SourceRun, meta: _Row, owners: dict[str, Role], reads: dict[str, _Row]
) -> list[Candidate]:
    decisions: dict[str, _Row] = {}
    results: dict[str, _Row] = {}
    uses: dict[str, list[_Row]] = defaultdict(list)
    for record in run.records:
        row = _row(record)
        call = _actor(row, owners)
        event = row["event"]
        if event == "skip":
            continue
        if event == "role":
            if not call or call in reads:
                raise ValueError("读取统计缺少唯一角色")
            reads[call] = row
            continue
        key = _ID.validate_python(row["decision"], strict=True)
        if event == "candidate" and key not in decisions:
            _check_input(row, meta)
            decisions[key] = row
        elif event == "result" and key in decisions and key not in results:
            results[key] = row
        elif event == "use" and key in results and row["action"] in _USE:
            uses[key].append(row)
        else:
            raise ValueError("未配对的决策记录")
    if decisions.keys() != results.keys():
        raise ValueError("决策缺少结果")
    return [
        Candidate(run.run, key, meta["request_id"], meta, source, results[key], uses[key], {}, [])
        for key, source in decisions.items()
        if _has_input(results[key])
    ]


def _check_correction(fix: _Row, receipts: dict[str, _Row]) -> None:
    original, previous, finding, repair = (receipts[fix[k]] for k in _LINKS)
    defects = [d for d in finding["defects"] if d["task_id"] == fix["task_id"]]
    if (
        original["phase"] != "task"
        or previous["phase"] not in ("task", "repair")
        or finding["phase"] not in ("test", "review")
        or finding["phase"] != fix["finding_phase"]
        or repair["phase"] != "repair"
        or any(r["task_id"] != fix["task_id"] for r in (original, previous, repair))
        or not previous["round"] <= finding["round"] < repair["round"] == fix["round"]
        or not defects
        or defects != fix["defects"]
    ):
        raise ValueError("返修证据不匹配")


def desktop_candidate(run: SourceRun) -> Candidate:
    """补录时与审核时核对同一份快照、决策和真实送模内容。"""
    meta = _row(run.metadata)
    source = DesktopSource.model_validate(meta)
    _ID.validate_python(run.run, strict=True)
    if run.resume or alias(source.request_id) != run.alias or len(run.records) != 2:
        raise ValueError("旁路批次不完整")
    (item,) = _calls(run, meta, {}, {})
    source.check_cards(item)
    messages = item.result["messages"]
    rows = [{"id": i, "symbol": v} for i, v in enumerate(item.candidate["candidates"], 1)]
    if parse_unique_json(messages[1]["content"]) != {"task": source.task, "candidates": rows}:
        raise ValueError("旁路输入不一致")
    return item


def report_source(run: SourceRun) -> ReportSource:
    source = ReportSource.model_validate(_row(run.metadata))
    if (
        run.resume
        or run.records
        or alias(source.request_id) != run.alias
        or _row(run.outcome or "") != {"status": "desktop_reported", "label": "unverified"}
    ):
        raise ValueError("错误报告来源无效")
    return source


def _project(runs: list[SourceRun]) -> list[Candidate]:
    owners: dict[str, Role] = {}
    reads: dict[str, _Row] = {}
    receipts: dict[str, _Row] = {}
    corrections: list[_Row] = []
    outcomes: dict[str, _Row] = {}
    items: list[Candidate] = []
    for index, run in enumerate(runs):
        if run.outcome is None:
            return []
        meta = _row(run.metadata)
        if meta.get("version") == 1:
            return []
        if meta.get("source") == "desktop_report":
            if len(runs) != 1:
                raise ValueError("错误报告禁止混合来源")
            report_source(run)
            return []
        if meta.get("source") == "desktop":
            if len(runs) != 1:
                raise ValueError("旁路禁止混合来源或恢复")
            outcome = _row(run.outcome)
            if outcome.get("status") != "desktop_completed":
                return []
            if "errors" in outcome:
                TypeAdapter(DesktopErrors).validate_python(outcome.pop("errors"), strict=True)
            if set(outcome) != {"status", "label", "desktop"} or outcome["label"] != "unverified":
                raise ValueError("旁路收尾无效")
            item = desktop_candidate(run)
            evidence = DesktopEvidence.model_validate(outcome["desktop"])
            evidence.check_usage(len(item.candidate["candidates"]))
            outcomes[run.run] = outcome
            items.append(item)
            continue
        _check_source(meta, run, index > 0)
        if run.run in outcomes or run.alias != runs[0].alias:
            raise ValueError("采集批次不匹配")
        outcome = _row(run.outcome)
        if (
            outcome.get("label") != "unverified"
            or outcome["status"]
            not in (
                "routed",
                "clarify",
                "unsupported",
                "unavailable",
                "error",
                "delivery_confirmed",
            )
            or outcome.get("task_status")
            not in (None, "completed", "ready", "blocked", "failed", "waiting_confirmation")
            or outcome.get("stop_reason")
            not in (None, "invalid_receipt", "agent_error", "repair_limit", "preflight_unverified")
        ):
            return []
        outcomes[run.run] = {k: v for k, v in outcome.items() if k not in ("feedback", "incidents")}
        items.extend(_calls(run, meta, owners, reads))
        feedback = outcome.get("feedback")
        if feedback is not None:
            for receipt in feedback["receipts"]:
                if not isinstance(receipt, dict):
                    raise ValueError("角色回执类型无效")
                call = _actor(receipt, owners)
                if call:
                    if call in receipts:
                        raise ValueError("角色回执重复")
                    receipts[call] = receipt
            for fix in feedback["corrections"]:
                _check_correction(fix, receipts)
                corrections.append(fix)
    for item in items:
        call = item.candidate.get("call")
        related = [fix for fix in corrections if call and any(fix[k] == call for k in _LINKS)]
        calls = {call, *(fix[k] for fix in related for k in _LINKS)}
        item.feedback.update(
            outcomes[item.run],
            request_outcomes=outcomes,
            receipts=[r for key, r in receipts.items() if key in calls],
            reads=[r for key, r in reads.items() if key in calls],
            corrections=related,
        )
        if item.result["status"] == "failed":
            item.signals.append("failed")
        if item.original is None:
            item.signals.append("missing_output")
        for action in ("reread", "rejected"):
            if any(u["action"] == action for u in item.uses):
                item.signals.append(action)
        if related:
            item.signals.append("repair")
        if call in receipts and receipts[call]["status"] in ("failed", "blocked", "defects"):
            item.signals.append("role_failure")
    return items


def project_candidates(runs: list[SourceRun]) -> list[Candidate]:
    """一次传入同一请求按创建顺序排列的全部批次。损坏时拒绝部分结果。"""
    try:
        return _project(runs)
    except (LookupError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("采集来源不完整或关联冲突") from exc
