"""验证开发 LLM 日志的独立生命周期、请求隔离和输出边界。"""

import json
import logging
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import get_args
from unittest.mock import patch
from uuid import UUID

import pytest

from backend import logger as business
from backend.config import DevelopmentLogSettings, LoggingSettings
from workbench.agents import Role
from workbench.capture.case_events import monitor_incident
from workbench.capture.decisions import Reason
from workbench.logger import (
    agent_call_context,
    configure_llm_logging,
    get_request_id,
    log_event,
    request_context,
    shutdown_llm_logging,
)
from workbench.logger.event_labels import MATERIAL_FAILURES, RECEIPT_ISSUES
from workbench.logger.llm_log import log_pilot_role_settings
from workbench.monitor.backend.monitor_events import MonitorEvent


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    shutdown_llm_logging()
    business.shutdown_logging()


def _read_events(directory: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in (directory / "llm.jsonl").read_text("utf-8").splitlines()]


def test_role_settings_evidence_only_projects_the_confirmed_version(tmp_path: Path) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    task_id = "a" * 32
    log_pilot_role_settings(task_id, "pilot_developer", 3, "high")
    log_pilot_role_settings(task_id, "pilot_tester", 3, "low")
    log_pilot_role_settings(task_id, "pilot_reviewer", 3, "medium")
    with pytest.raises(ValueError, match="证据无效"):
        log_pilot_role_settings(task_id, "原始补充文字", 3, "high")
    rows = _read_events(tmp_path)
    assert len(rows) == 3
    assert rows[0]["settings_revision"] == 3 and rows[0]["settings_effort"] == "high"
    assert rows[1]["settings_effort"] == "low"
    reviewer = MonitorEvent.model_validate_json(json.dumps(rows[2]))
    assert reviewer.model_dump()["message"] == "只读审查 Agent · 配置版本 3 · 推理强度 中"
    raw = rows[0] | {"message": "模拟原始补充文字", "supplement": "模拟原始补充文字"}
    projected = MonitorEvent.model_validate_json(json.dumps(raw))
    assert projected.request_id == task_id
    assert projected.model_dump()["message"] == "开发 Agent · 配置版本 3 · 推理强度 高"
    assert "模拟原始补充文字" not in projected.model_dump_json()
    invalid = {key: value for key, value in rows[1].items() if key != "settings_effort"}
    with pytest.raises(ValueError, match="证据无效"):
        MonitorEvent.model_validate_json(json.dumps(invalid))
    unrelated = MonitorEvent.model_validate_json(json.dumps(rows[0] | {"event": "request.started"}))
    assert unrelated.settings_revision is None


def test_material_reasons_are_scoped_to_failed_selections(tmp_path: Path) -> None:
    assert set(MATERIAL_FAILURES) == set(get_args(Reason.__value__))
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    for label in MATERIAL_FAILURES.values():
        log_event("material.read", "模拟选材", status="failed", failure_reason=label)
    rows = _read_events(tmp_path)
    assert [
        MonitorEvent.model_validate_json(json.dumps(row)).failure_reason for row in rows
    ] == list(MATERIAL_FAILURES.values())
    label = "编号重复"
    log_event("material.read", "模拟选材", status="completed", failure_reason=label)
    log_event("material.diff", "模拟选材", failure_reason=label)
    log_event("material.test", "模拟选材", status="failed", failure_reason="private")
    log_event("material.reread", "模拟重读", status="failed", failure_reason=label)
    log_event("tool.failed", "模拟工具", tool="command_execution", failure_reason=label)
    invalid = _read_events(tmp_path)[len(rows) :]
    assert len(invalid) == 5
    for row, reason in zip(invalid, (label, label, "private", label, label), strict=True):
        assert "failure_reason" not in row
        with pytest.raises(ValueError, match="白名单"):
            MonitorEvent.model_validate_json(json.dumps({**row, "failure_reason": reason}))


def test_receipt_issues_use_fixed_labels_in_logs_and_monitor_messages(tmp_path: Path) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    for label in RECEIPT_ISSUES.values():
        log_event("execution.invalid", "模拟无效回执", level=logging.ERROR, receipt_issue=label)
        log_event("agent.review.invalid", "模拟无效审查", level=logging.ERROR, receipt_issue=label)

    rows = _read_events(tmp_path)
    labels = [label for label in RECEIPT_ISSUES.values() for _ in range(2)]
    assert [row["receipt_issue"] for row in rows] == labels
    for row, label in zip(rows, labels, strict=True):
        event = MonitorEvent.model_validate_json(json.dumps(row))
        projected = event.model_dump()
        assert event.receipt_issue == label
        assert projected["message"].endswith(" · " + label)
        assert monitor_incident(event).message == projected["message"]
        assert "receipt_issue" not in projected


def test_receipt_issues_reject_other_events_and_free_text(tmp_path: Path) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    private = "private-receipt-value"
    issue = RECEIPT_ISSUES["proof"]
    log_event("execution.invalid", "模拟无效回执", level=logging.ERROR, receipt_issue=private)
    log_event(
        "tool.failed",
        "模拟工具失败",
        level=logging.ERROR,
        tool="command_execution",
        failure_reason="权限不足",
        receipt_issue=issue,
    )
    log_event("agent.review.invalid", "模拟历史审查", level=logging.ERROR)

    invalid, wrong_event, legacy = _read_events(tmp_path)
    assert all("receipt_issue" not in row for row in (invalid, wrong_event, legacy))
    assert private not in (tmp_path / "llm.jsonl").read_text("utf-8")
    for row, label in ((invalid, private), (wrong_event, issue)):
        with pytest.raises(ValueError, match="白名单"):
            MonitorEvent.model_validate_json(json.dumps({**row, "receipt_issue": label}))
    assert MonitorEvent.model_validate_json(json.dumps(wrong_event)).failure_reason == "权限不足"
    assert (
        MonitorEvent.model_validate_json(json.dumps(legacy)).model_dump()["message"]
        == "只读审查回执无效，请先核查已有改动"
    )


def test_agent_call_id_is_host_owned_and_expires_with_context(tmp_path: Path) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    role = Role.TEST_ENGINEER

    def emit() -> None:
        log_event("agent.started", "模拟角色", role=role, agent_call_id="a" * 32)

    with request_context("same") as request:
        emit()
        with agent_call_context(request, role) as first:
            emit()
            copied = copy_context()
            log_event("agent.started", "不同角色", role=Role.PROJECT_MANAGER)
            with request_context(request):
                emit()
            with agent_call_context("wrong", role):
                emit()
            with pytest.raises(RuntimeError), agent_call_context(request, role) as second:
                emit()
                raise RuntimeError
            emit()
        copied.run(emit)
        emit()
    assert first != second
    for call_id in (first, second):
        assert UUID(hex=call_id).version == 4 and UUID(hex=call_id).hex == call_id
    rows = _read_events(tmp_path)
    assert [row.get("agent_call_id") for row in rows] == [
        None,
        first,
        None,
        None,
        None,
        second,
        first,
        None,
        None,
    ]
    for row in rows:
        view = MonitorEvent.model_validate_json(json.dumps(row)).model_dump()
        assert view.get("agent_call_id") == row.get("agent_call_id")
        assert ("agent_call_id" in view) == ("agent_call_id" in row)
    for changes in (
        {"request_id": "-"},
        {"role": None},
        {"agent_call_id": "private"},
        {"event": "intent.matched"},
    ):
        with pytest.raises(ValueError):
            MonitorEvent.model_validate_json(json.dumps({**rows[1], **changes}))


@pytest.mark.parametrize(
    ("event", "model", "source", "allowed"),
    [
        ("codex.requested", "gpt-6.3-astra", "requested", True),
        ("codex.requested", "gpt-5.3-codex", "configured", True),
        ("gemma.requested", "gemma4:12b", "requested", True),
        ("gemma.requested", "gemma4:12b-it-q4_K_M", "requested", True),
        ("gemma.requested", "gemma4:12b", "configured", False),
        ("codex.requested", "gemma4:12b", "requested", False),
        ("codex.requested", "gpt-5-private", "requested", False),
        ("codex.requested", "sk-private-sample", "configured", False),
        ("codex.requested", "gpt-5", "private", False),
        ("codex.requested", "gpt-5", None, False),
        ("gemma.requested", "gemma4:12b-cloud", "requested", False),
        ("gemma.requested", "gemma4:12b/private", "requested", False),
        ("turn.completed", "gpt-5", "requested", False),
    ],
)
def test_model_labels_are_verified_on_write_and_read(
    tmp_path: Path,
    event: str,
    model: str,
    source: str | None,
    allowed: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    with request_context("sample"):
        log_event(event, "模拟事件", model=model, model_source=source)
    [row] = _read_events(tmp_path)
    raw = json.dumps(dict(row, model=model, model_source=source))
    display = MonitorEvent.model_validate_json(raw).model_dump(exclude_none=True)
    assert display["event"] == event
    assert "private" not in capsys.readouterr().err
    for data in (row, display):
        if allowed:
            assert (data["model"], data["model_source"]) == (model, source)
        else:
            assert "model" not in data and "model_source" not in data


def test_concurrent_setup_and_level_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = DevelopmentLogSettings(directory=tmp_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(configure_llm_logging, [settings] * 8))
    with request_context("demo"):
        log_event("request.started", "开发请求开始", authorized=True)
    [event] = _read_events(tmp_path)
    assert event["timestamp"] and event["request_id"] == "demo"
    assert event["event"] == "request.started" and event["level"] == "INFO"
    assert event["message"] == "开发请求开始" and event["authorized"] is True
    assert capsys.readouterr().err.count("开发请求开始") == 1

    second = tmp_path / "second"
    configure_llm_logging(DevelopmentLogSettings(directory=second, level="WARNING"))
    log_event("request.started", "低于阈值")
    log_event("stream.warning", "事件损坏", level=logging.WARNING)
    log_event("turn.failed", "调用失败", level=logging.ERROR)
    assert [row["level"] for row in _read_events(second)] == ["WARNING", "ERROR"]
    assert _read_events(tmp_path) == [event]
    stdout, stderr = capsys.readouterr()
    assert not stdout and "低于阈值" not in stderr and "事件损坏" in stderr


def test_independent_of_business_logging_in_both_directions(tmp_path: Path) -> None:
    root = logging.getLogger()
    original = (root.level, list(root.handlers))
    business.configure_logging(LoggingSettings(directory=tmp_path))
    with patch.object(Path, "home", return_value=tmp_path):
        configure_llm_logging(DevelopmentLogSettings())
    jobs = business.get_logger("jobs")
    with business.request_context("business"), request_context("development"):
        jobs.info("业务查询")
        log_event("request.started", "开发请求开始")
    shutdown_llm_logging()
    jobs.info("业务查询结束")
    output = (tmp_path / "jobpilot.log").read_text("utf-8")
    assert "request_id=business" in output and "业务查询结束" in output
    assert "开发请求开始" not in output and "development" not in output

    directory = tmp_path / ".jobpilot" / "development"
    configure_llm_logging(DevelopmentLogSettings(directory=directory))
    business.shutdown_logging()
    log_event("request.finished", "开发请求结束")
    first, last = _read_events(directory)
    assert first["request_id"] == "development"
    assert [first["message"], last["message"]] == ["开发请求开始", "开发请求结束"]
    assert "业务查询" not in (directory / "llm.jsonl").read_text("utf-8")
    assert (root.level, root.handlers) == original


def test_log_rejects_free_text_and_misplaced_labels(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    log_event("request.started", "开发请求开始", request_summary="检查日志监测、private")
    log_event("tool.started", "工具调用开始", tool="command_execution", tool_name="git private")
    log_event("tool.started", "工具调用开始", tool="web_search", tool_name="git")
    log_event("tool.started", "工具调用开始", request_summary="检查日志监测", tool_name="git")
    log_event("request.finished", "开发请求结束", tool="command_execution", tool_name="git")
    rows = _read_events(tmp_path)
    assert len(rows) == 5
    assert all({"request_summary", "tool_name"}.isdisjoint(row) for row in rows)
    assert "private" not in str(rows) + capsys.readouterr().err


def test_log_filters_diagnostics_at_write_time(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    log_event(
        "tool.completed",
        "完成",
        tool="command_execution",
        tool_name="git",
        tool_action="git status",
        failure_reason="权限不足",
    )
    log_event(
        "tool.failed",
        "失败",
        tool="command_execution",
        tool_name="git",
        tool_action="git status private",
        failure_reason="private",
    )
    log_event(
        "tool.failed",
        "失败",
        tool="command_execution",
        tool_name="git",
        tool_action="npm test",
        failure_reason="权限不足",
    )
    log_event(
        "request.started",
        "开始",
        tool="command_execution",
        tool_name="git",
        tool_action="git status",
        failure_reason="权限不足",
    )
    success, invalid, mismatch, unrelated = _read_events(tmp_path)
    assert success["tool_action"] == "git status" and "failure_reason" not in success
    assert mismatch["failure_reason"] == "权限不足" and "tool_action" not in mismatch
    assert all({"tool_action", "failure_reason"}.isdisjoint(row) for row in (invalid, unrelated))
    assert "private" not in str(invalid) + capsys.readouterr().err


def test_concurrent_requests_restore_context_after_failure(tmp_path: Path) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    ready = Barrier(2)

    def emit(name: str) -> None:
        with request_context(name):
            with pytest.raises(ValueError), request_context("nested"):
                raise ValueError
            ready.wait(timeout=5)
            assert get_request_id() == name
            log_event("request.started", "开发请求开始", authorized=name == "first")

    with request_context() as parent, ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(emit, ("first", "second")))
        assert parent and parent != "-" and get_request_id() == parent
    events = _read_events(tmp_path)
    assert len(events) == 2
    assert {e["request_id"]: e["authorized"] for e in events} == {"first": True, "second": False}


def test_file_failure_keeps_console_without_exposing_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blocked = tmp_path / "private-path"
    blocked.touch()
    configure_llm_logging(DevelopmentLogSettings(directory=blocked))
    log_event("request.started", "开发请求开始")
    stdout, stderr = capsys.readouterr()
    assert not stdout and "WARNING" in stderr and "开发请求开始" in stderr
    assert blocked.name not in stderr


def test_daily_rollover_limits_only_llm_archives(tmp_path: Path) -> None:
    today = date.today()
    oldest, keep, yesterday = (today - timedelta(days=i) for i in (3, 2, 1))
    active = tmp_path / "llm.jsonl"
    expired = tmp_path / f"llm.jsonl.{oldest}"
    retained = tmp_path / f"llm.jsonl.{keep}"
    unrelated = tmp_path / f"jobpilot.log.{oldest}"
    for path in (active, expired, retained, unrelated):
        path.write_text("旧内容", encoding="utf-8")
    stamp = datetime.combine(yesterday, datetime.min.time()).replace(hour=12).timestamp()
    os.utime(active, (stamp, stamp))
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path, backup_count=2))
    log_event("request.started", "开发请求开始")
    assert not expired.exists() and retained.exists() and unrelated.exists()
    assert (tmp_path / f"llm.jsonl.{yesterday}").read_text("utf-8") == "旧内容"
    assert _read_events(tmp_path)[0]["event"] == "request.started"
