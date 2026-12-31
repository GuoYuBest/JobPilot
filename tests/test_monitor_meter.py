"""A2 从离线宿主子轮到开发日志和本地只读事件接口。"""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import test_pilot_developer as dev
from fastapi.testclient import TestClient
from test_monitor_api import _ORIGIN, _line
from test_pilot_developer import developer_project as developer_project

from backend.config import DevelopmentLogSettings
from workbench.logger import configure_llm_logging, shutdown_llm_logging
from workbench.logger.llm_log import log_pilot_native_metrics
from workbench.monitor.backend.monitor_api import create_app
from workbench.workflow import entry
from workbench.workflow import pilot_native_run as native

_TASK = "a" * 32
_ZERO = dict(
    input_tokens=0,
    cached_input_tokens=0,
    output_tokens=0,
    elapsed_ms=0,
    tool_count=0,
    failed_tool_count=0,
    native_complete=True,
)
_USAGE = dict(
    input_tokens=21,
    cached_input_tokens=6,
    output_tokens=4,
    elapsed_ms=27,
    tool_count=1,
    failed_tool_count=1,
    native_complete=True,
)
_TEST = "pilot.native.tester.metrics"
_DEV = "pilot.native.developer.metrics"


def _events(directory: Path) -> list[dict[str, Any]]:
    with TestClient(create_app(directory), base_url=_ORIGIN) as client:
        response = client.get("/api/events")
        assert response.status_code == 200
        return [row for row in response.json()["events"] if row["event"] in (_TEST, _DEV)]


def _exchange(child: object, session: native._Session, timeout: float) -> None:
    """仅替代外部进程通信，保留计量生命周期、授权检查和完整日志写入。"""
    session.on_started()
    session.pending.clear()
    session.bound = session.root_done = True
    session.turn = turn = native._ChildTurn("one", "root", 0)
    is_test = session.role == "pilot_tester"
    counts = (21, 6, 4) if is_test else (0, 0, 0)
    usage = {
        "inputTokens": counts[0],
        "cachedInputTokens": counts[1],
        "outputTokens": counts[2],
        "totalTokens": counts[0] + counts[2],
    }
    for _ in range(2):
        turn.observe(
            "thread/tokenUsage/updated",
            {"turnId": "one", "tokenUsage": {"total": usage}},
            0,
            bound=True,
        )
        if is_test:
            tool = {
                "id": "tool",
                "type": "commandExecution",
                "exitCode": 1,
                "aggregatedOutput": "fixture-private",
            }
            turn.observe("item/completed", {"turnId": "one", "item": tool}, 0, bound=True)
    turn.final = ("report", "fixture-private")
    turn.observe(
        "turn/completed",
        {"turn": {"id": "one", "status": "completed"}},
        27_000_000 if is_test else 0,
        bound=True,
    )


def test_events_from_host_bind_usage_and_zero_without_private_fields(
    developer_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H2 宿主实测字段、日志和接口逐项一致，缓存不重计，重复通知只观察一次。"""
    run = dev._claim(dev._approve())
    with monkeypatch.context() as isolated:
        isolated.setattr(native, "resolve_codex_cli", lambda settings: "fixture")
        isolated.setattr(native, "build_child_environment", lambda: {})
        isolated.setattr(native, "_pilot_mcp_overrides", lambda *args: [])
        process = MagicMock()
        process.__enter__.return_value.poll.return_value = 0
        isolated.setattr(
            native,
            "subprocess",
            SimpleNamespace(
                Popen=lambda *a, **kw: process,
                PIPE=subprocess.PIPE,
                DEVNULL=subprocess.DEVNULL,
                SubprocessError=subprocess.SubprocessError,
            ),
        )
        isolated.setattr(native, "_exchange", _exchange)
        native.run_pilot_native_role(
            run.task_id,
            stage="developer",
            run=run,
            message="fixture-private",
            authorized=True,
            on_started=lambda: entry.record_pilot_developer_stage(run=run, status="started"),
        )
        (developer_project / dev._PATH).write_text("candidate", encoding="utf-8")
        dev._status(run, "ready")
        test = dev._claim_test(run)
        native.run_pilot_native_role(
            run.task_id,
            stage="tester",
            run=test,
            message="fixture-private",
            authorized=True,
            on_started=lambda: entry.record_pilot_tester_stage(run=test, status="started"),
        )
    shutdown_llm_logging()
    lines = (tmp_path / "llm.jsonl").read_text("utf-8")
    raw = [
        row for line in lines.splitlines() if (row := json.loads(line))["event"] in (_DEV, _TEST)
    ]
    events = _events(tmp_path)
    for private in (run.call_id, test.call_id, "fixture-private"):
        assert private not in lines and private not in json.dumps(events)
    expected = (
        dict(_ZERO, native_round=0, native_revision=0, event=_DEV, request_id=_TASK),
        dict(
            _USAGE,
            native_round=0,
            native_revision=0,
            native_attempt=0,
            event=_TEST,
            request_id=_TASK,
        ),
    )
    for logged, read, fields in zip(raw, events, expected, strict=True):
        assert set(logged) == {"timestamp", "level", "message", *fields}
        assert (
            {name: logged[name] for name in fields}
            == {name: read[name] for name in fields}
            == fields
        )


def test_events_filter_invalid_binding_and_incomplete_counts(tmp_path: Path) -> None:
    """H4 负数、缺工具、额外字段、部分归属和越界序号分别经过写入及原始行读取。"""
    valid: dict[str, object] = dict(_USAGE, native_round=2, native_revision=3, native_attempt=1)
    invalid: list[dict[str, object]] = [
        dict(valid, native_round=None),
        dict(valid, native_revision=-1),
        dict(valid, native_attempt=True),
        dict(valid, native_attempt=2),
        {k: v for k, v in valid.items() if k != "native_round"},
        {k: v for k, v in valid.items() if k != "native_attempt"},
    ]
    partial: list[dict[str, object]] = [
        dict(valid, elapsed_ms=-1),
        {k: v for k, v in valid.items() if k != "tool_count"},
        dict(valid, input_tokens=-1),
    ]
    private = {"developer_call_id": "fixture-private", "prompt": "fixture-private"}
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        for record in [valid, *partial, *invalid]:
            log_pilot_native_metrics(_TASK, "tester", record | private)
        log_pilot_native_metrics(_TASK, "developer", valid)
        log_pilot_native_metrics(_TASK, "manager", valid)
    finally:
        shutdown_llm_logging()
    path = tmp_path / "llm.jsonl"
    lines = path.read_text("utf-8")
    assert "fixture-private" not in lines
    logged = [json.loads(line) for line in lines.splitlines()]
    assert all(
        row["native_complete"] is False
        and "native_revision" not in row
        and "input_tokens" not in row
        for row in logged[4:]
    )
    with path.open("ab") as stream:
        for record in [valid, *partial, *invalid]:
            stream.write(_line(_TEST, request_id=_TASK, **record, **private))
        stream.write(_line("turn.completed", request_id=_TASK, **valid))
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        body = client.get("/api/events").json()
    assert "fixture-private" not in json.dumps(body)
    assert body["skipped"] == 2
    rows = body["events"]
    assert "native_revision" not in rows[-1] and "native_attempt" not in rows[-1]
    assert len(rows) == len(logged) + 1 + len(partial) + len(invalid) - 2 + 1
    for group in [rows[: len(logged)], rows[len(logged) : -1]]:
        assert {name: group[0][name] for name in valid} == valid
        assert all(row["native_complete"] is False for row in group[1:])
        assert group[1].get("elapsed_ms") is None and group[1]["input_tokens"] == 21
        assert "tool_count" not in group[2] and "failed_tool_count" not in group[2]
        assert group[2]["elapsed_ms"] == 27 and group[2]["native_attempt"] == 1
        assert group[3].get("input_tokens") is None and group[3]["tool_count"] == 1
        assert all(
            row.get("input_tokens") is None and "native_revision" not in row for row in group[4:]
        )


def test_events_keep_historical_and_first_coverage_separate(tmp_path: Path) -> None:
    """T5 同一请求的旧计量不回填编号，新补测与技术续测保留明确归属。"""
    path = tmp_path / "llm.jsonl"
    old = _line(_TEST, request_id=_TASK, **_USAGE)
    path.write_bytes(old)
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        for attempt in (0, 1):
            log_pilot_native_metrics(
                _TASK,
                "tester",
                dict(
                    _USAGE,
                    native_round=0,
                    native_revision=1,
                    native_attempt=attempt,
                ),
            )
    finally:
        shutdown_llm_logging()
    assert path.read_bytes().startswith(old)
    legacy, first, retry = _events(tmp_path)
    assert {name: legacy[name] for name in _USAGE} == _USAGE
    assert not {"native_round", "native_revision", "native_attempt"} & legacy.keys()
    assert first["native_round"] == retry["native_round"] == 0
    assert first["native_revision"] == retry["native_revision"] == 1
    assert (first["native_attempt"], retry["native_attempt"]) == (0, 1)
