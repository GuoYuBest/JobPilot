"""开发监控接口只使用临时日志和进程内 ASGI 客户端。"""

import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from starlette.types import Message, Scope

from backend.config import DevelopmentLogSettings, DevelopmentSettings
from workbench.agents import ROLE_REGISTRY, Role
from workbench.logger import configure_llm_logging, log_event, request_context, shutdown_llm_logging
from workbench.logger.codex_events import CodexEvents
from workbench.logger.llm_log import log_pilot_native_metrics
from workbench.monitor.backend.event_feed import EventFeed, iter_history
from workbench.monitor.backend.monitor_api import create_app
from workbench.monitor.backend.monitor_events import MonitorEvent

_ORIGIN = "http://127.0.0.1:8765"


def _line(event: str = "request.started", **fields: object) -> bytes:
    row = {
        "timestamp": "2026-12-16T09:00:00+08:00",
        "request_id": "task-1",
        "level": "INFO",
        "event": event,
        **fields,
    }
    return json.dumps(row).encode() + b"\n"


def _workflow_line(request_id: str, status: str, **fields: object) -> bytes:
    return _line(
        "request.workflow",
        request_id=request_id,
        progress={
            "stages": [{"stage": "development", "status": status}],
            "document": {"goal": "调整界面展示"},
            "tasks": [
                {
                    "id": 1,
                    "role": "frontend_developer",
                    "title": "调整界面展示",
                    "dependsOn": [],
                    "priority": "P1",
                    "acceptance": "检查界面展示",
                    "status": status,
                }
            ],
            **fields,
        },
    )


def test_workflows_are_request_scoped_and_separate_from_exportable_events(tmp_path: Path) -> None:
    active = tmp_path / "llm.jsonl"
    active.write_bytes(
        _workflow_line("task-1", "running")
        + _workflow_line("task-10", "running")
        + _workflow_line("task-1", "completed")
        + _line("request.finished", status="routed")
    )
    with TestClient(create_app(tmp_path, tmp_path / "dist"), base_url=_ORIGIN) as client:
        body = client.get("/api/events").json()
    assert body["skipped"] == 0
    assert all("progress" not in event for event in body["events"])
    first, second = body["workflows"]
    assert first == {
        "request_id": "task-1",
        **json.loads(_workflow_line("task-1", "completed"))["progress"],
    }
    assert second["request_id"] == "task-10" and second["tasks"][0]["status"] == "running"


def test_native_developer_and_tester_stage_events_expose_only_fixed_messages(
    tmp_path: Path,
) -> None:
    task_id = "a" * 32
    (tmp_path / "llm.jsonl").write_bytes(
        _line("pilot.developer.claimed", request_id=task_id)
        + _line("pilot.developer.started", request_id=task_id)
        + _line("pilot.developer.ready", request_id=task_id, message="internal text")
        + _line("pilot.tester.claimed", request_id=task_id)
        + _line("pilot.tester.started", request_id=task_id)
        + _line("pilot.tester.check.passed", request_id=task_id, message="private tool output")
        + _line("pilot.tester.report.unconfirmed", request_id=task_id, message="private error")
        + _line("pilot.tester.recovery_claimed", request_id=task_id)
        + _line("pilot.tester.started", request_id=task_id)
        + _line("pilot.tester.passed", request_id=task_id, message="private check output")
        + _line("pilot.audit.disabled", request_id=task_id, message="private settings")
        + _line("pilot.tester.passed", request_id="bad-request")
        + _line("pilot.developer.completed", request_id="bad-request")
    )
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        body = client.get("/api/events").json()
    assert body["skipped"] == 2
    assert {row["request_id"] for row in body["events"]} == {task_id}
    assert [row["event"] for row in body["events"]] == [
        "pilot.developer.claimed",
        "pilot.developer.started",
        "pilot.developer.ready",
        "pilot.tester.claimed",
        "pilot.tester.started",
        "pilot.tester.check.passed",
        "pilot.tester.report.unconfirmed",
        "pilot.tester.recovery_claimed",
        "pilot.tester.started",
        "pilot.tester.passed",
        "pilot.audit.disabled",
    ]
    assert "private" not in str(body)
    assert body["events"][5]["message"] == "已保存一项通过证据，整轮待签收"
    assert body["events"][6]["message"] == "独测回执格式校验失败"
    assert body["events"][2]["message"] == "开发 Agent 已回传，等待独立验收"
    assert body["events"][-2]["message"] == "独立测试已通过，等待只读审查"
    assert body["events"][-1]["message"] == "工作台已关闭，未认领只读审查"


def test_native_metrics_whitelist_at_write_and_monitor_boundaries(tmp_path: Path) -> None:
    request_id = "a" * 32
    metrics = dict(
        input_tokens=0,
        cached_input_tokens=0,
        output_tokens=0,
        elapsed_ms=0,
        tool_count=0,
        failed_tool_count=0,
        native_complete=True,
    )
    private = {
        "command": "private command",
        "stdout": "private output",
        "prompt": "private prompt",
        "role": "pilot",
        "item_id": "item_123",
        "file_count": 12,
    }
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        log_pilot_native_metrics(request_id, "manager", {**metrics, **private})
    finally:
        shutdown_llm_logging()
    active = tmp_path / "llm.jsonl"
    logged = json.loads(active.read_bytes())
    assert {key: logged[key] for key in metrics} == metrics
    assert set(logged) == {"event", "request_id", "timestamp", "level", "message", *metrics}
    with active.open("ab") as writer:
        writer.write(
            _line(
                "pilot.native.tester.metrics",
                request_id=request_id,
                native_round=2,
                **metrics,
                **private,
            )
        )
        writer.write(
            _line(
                "pilot.native.developer.metrics",
                request_id=request_id,
                input_tokens=3,
                cached_input_tokens=4,
                output_tokens=0,
                elapsed_ms=20,
                tool_count=-1,
                native_complete=True,
            )
        )
        writer.write(_line("pilot.native.manager.metrics", request_id="bad-request", **metrics))
        writer.write(_line("pilot.repair.4.claimed", request_id=request_id))
        writer.write(_line("turn.completed", request_id=request_id, native_round=2, **metrics))
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        body = client.get("/api/events").json()
    assert body["skipped"] == 2
    events = {row["event"]: row for row in body["events"]}
    for event in ("pilot.native.manager.metrics", "pilot.native.tester.metrics"):
        row = events[event]
        assert {key: row[key] for key in metrics} == metrics
        assert all(row.get(key) is None for key in private)
    partial = events["pilot.native.developer.metrics"]
    assert partial["native_complete"] is False and partial["elapsed_ms"] == 20
    assert partial.get("input_tokens") is None and partial.get("tool_count") is None
    assert events["pilot.native.tester.metrics"]["native_round"] == 2
    assert "native_round" not in events["pilot.native.manager.metrics"]
    assert "tool_count" not in events["turn.completed"]
    assert "native_round" not in events["turn.completed"]


def test_manual_tester_round_preserves_only_safe_measured_values(tmp_path: Path) -> None:
    request_id = "a" * 32
    rounds = (0, 3, 4, 5, 2**53 - 1)
    invalid = (-1, True, 4.5, "4", 2**53)
    metrics = dict(
        input_tokens=9,
        cached_input_tokens=3,
        output_tokens=1,
        elapsed_ms=12,
        tool_count=1,
        failed_tool_count=0,
        native_complete=True,
    )
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        for number in (*rounds, *invalid):
            log_pilot_native_metrics(request_id, "tester", {**metrics, "native_round": number})
        log_pilot_native_metrics(request_id, "tester", {"native_round": 4, "elapsed_ms": 0})
    finally:
        shutdown_llm_logging()
    with (tmp_path / "llm.jsonl").open("ab") as writer:
        for number in invalid:
            writer.write(
                _line("pilot.native.tester.metrics", request_id=request_id, native_round=number)
            )
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        body = client.get("/api/events").json()
    assert body["skipped"] == len(invalid)
    events = body["events"]
    assert len(events) == len(rounds) + len(invalid) + 1
    for number, event in zip(rounds, events[: len(rounds)], strict=True):
        assert event["native_round"] == number
        assert {name: event[name] for name in metrics} == metrics
    for event in events[len(rounds) : -1]:
        assert "native_round" not in event and event["native_complete"] is False
        assert event.get("input_tokens") is None
    assert events[-1]["native_round"] == 4 and events[-1]["elapsed_ms"] == 0
    assert events[-1]["native_complete"] is False


def test_workflow_rejects_raw_text_bad_references_and_forged_identity(tmp_path: Path) -> None:
    progress = json.loads(_workflow_line("task-1", "running"))["progress"]
    task = progress["tasks"][0]
    bad = [
        _line("request.started", progress=progress),
        _workflow_line("-", "running"),
        _workflow_line("task-1", "running", document={"goal": "PRIVATE"}),
        _workflow_line("task-1", "running", document={"command": "PRIVATE"}),
        _workflow_line("task-1", "running", stages=progress["stages"] * 2),
        _workflow_line(
            "task-1", "running", stages=[{**progress["stages"][0], "summary": "PRIVATE"}]
        ),
        _workflow_line("task-1", "running", tasks=[task, task]),
        _workflow_line("task-1", "running", tasks=[{**task, "dependsOn": [1]}]),
        _workflow_line("task-1", "running", tasks=[{**task, "role": "PRIVATE"}]),
        _workflow_line("task-1", "running", tasks=[{**task, "acceptance": "PRIVATE"}]),
        _line("request.workflow", progress={**progress, "request_id": "PRIVATE"}),
    ]
    (tmp_path / "llm.jsonl").write_bytes(b"".join(bad) + _line())
    with TestClient(create_app(tmp_path, tmp_path / "dist"), base_url=_ORIGIN) as client:
        response = client.get("/api/events")
    assert response.json()["skipped"] == len(bad)
    assert "PRIVATE" not in response.text and "workflows" not in response.json()


def test_reads_configured_development_log(tmp_path: Path) -> None:
    settings = DevelopmentSettings(logging=DevelopmentLogSettings(directory=tmp_path))
    configure_llm_logging(settings.logging)
    try:
        with request_context("task-5"):
            log_event("agent.created", "PRIVATE", role=Role.TEST_ENGINEER, stage="agent")
        with patch(
            "workbench.monitor.backend.monitor_api.get_development_settings", return_value=settings
        ):
            app = create_app(static_directory=tmp_path / "dist")
        with TestClient(app, base_url=_ORIGIN) as client:
            response = client.get("/api/events")
            assert "PRIVATE" not in response.text
            (event,) = response.json()["events"]
            assert event["request_id"] == "task-5" and event["role"] == "test_engineer"
            assert event["event"] == "agent.created" and event["stage"] == "agent"
    finally:
        shutdown_llm_logging()


def test_snapshot_orders_archives_and_rebuilds_safe_messages(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    with TestClient(create_app(logs, tmp_path / "dist"), base_url=_ORIGIN) as client:
        assert "npm run build" in client.get("/").text
        assert client.get("/api/events").json() == {
            "events": [],
            "skipped": 0,
            "truncated": False,
            "source": "empty",
        }
        assert not logs.exists()
        logs.mkdir()
        (logs / "llm.jsonl.2026-12-15").write_bytes(
            _line("agent.created", role="backend_developer")
        )
        (logs / "llm.jsonl.2026-12-14").write_bytes(_line(request_id="-"))
        (logs / "llm.jsonl.2026-12-32").write_bytes(_line("agent.failed"))
        (logs / "other.jsonl").write_bytes(_line("agent.failed"))
        active = logs / "llm.jsonl"
        original = (
            _line(
                "tool.completed",
                tool="command_execution",
                item_id="item_42",
                message="PRIVATE",
                command="PRIVATE",
                stack="PRIVATE",
                error="PRIVATE",
                path="PRIVATE",
                elapsed_ms=2.5,
                authorized=False,
                input_tokens=82,
            )
            + _line("PRIVATE")
            + _line(item_id="PRIVATE")
            + _line(input_tokens=-1)
            + _line(request_id="../PRIVATE")
            + _line(tool="PRIVATE")
            + _line(status="PRIVATE")
            + _line(stage="PRIVATE")
            + _line(sandbox="PRIVATE")
            + _line(intent="PRIVATE")
            + _line(entry="PRIVATE")
            + _line(timestamp="PRIVATE")
            + _line(message="x" * 65536)
            + b"\x80bad-json\n"
            + _line("request.finished")[:-1]
        )
        active.write_bytes(original)
        response = client.get("/api/events", headers={"Origin": _ORIGIN})
        assert response.status_code == 200 and "PRIVATE" not in response.text
        assert response.headers["Cache-Control"] == "no-store"
        batch = response.json()
        assert batch["source"] == "ready" and batch["skipped"] == 13
        first, second, last = batch["events"]
        assert first["request_id"] == "-"
        assert second["role"] == "backend_developer"
        assert last == {
            "event": "tool.completed",
            "message": "工具调用完成",
            "request_id": "task-1",
            "timestamp": "2026-12-16T09:00:00+08:00",
            "level": "INFO",
            "tool": "command_execution",
            "item_id": "item_42",
            "elapsed_ms": 2.5,
            "authorized": False,
            "input_tokens": 82,
        }
        assert active.read_bytes() == original


def test_agent_call_survives_stream_and_history_without_raw_fields(tmp_path: Path) -> None:
    active = tmp_path / "llm.jsonl"
    active.write_bytes(_line())
    feed = EventFeed(tmp_path)
    first = feed.read()
    assert first and first[1] == "snapshot"
    with active.open("ab") as log:
        for event in ("agent.started", "tool.started", "turn.completed", "execution.report"):
            log.write(_line(event, role="backend_developer", agent_call_id="a" * 32, raw="PRIVATE"))
    update = feed.read(first[0])
    assert update and update[1] == "append" and update[2].skipped == 0
    assert [row.agent_call_id for row in update[2].events] == ["a" * 32] * 4
    assert "PRIVATE" not in update[2].model_dump_json()
    assert list(iter_history(tmp_path))[1:] == list(update[2].events)
    snapshot = EventFeed(tmp_path).read()
    assert snapshot and snapshot[2].events[1:] == update[2].events


def test_review_retrieval_and_summary_events_survive_live_and_history_reads(tmp_path: Path) -> None:
    active = tmp_path / "llm.jsonl"
    active.write_bytes(_line())
    feed = EventFeed(tmp_path)
    first = feed.read()
    assert first and first[1] == "snapshot"
    expected = [
        ("agent.review.manifest", "审查缺少完整变更清单", "INFO", None),
        ("agent.review.diff", "审查缺少完整差异", "INFO", None),
        ("agent.review.added", "审查缺少新增文件全文", "INFO", None),
        ("agent.review.stale", "审查清单或文件已变化", "INFO", None),
        ("agent.review.unavailable", "审查无法复核变更", "INFO", None),
        *(("retrieval.extracted", "检索词提取完成", "INFO", i + 0.5) for i in range(8)),
        ("retrieval.static", "已提供静态定位候选", "INFO", 2.0),
        ("retrieval.no_match", "预检索未定位，需角色补查", "INFO", 2.0),
        ("retrieval.code_selected", "本机已选择代码坐标", "INFO", 2.0),
        ("retrieval.code_empty", "本机未选出坐标，沿用静态检索", "INFO", 1.0),
        ("retrieval.code_failed", "本机定位不可用，沿用静态检索", "WARNING", 1.0),
        ("retrieval.search_selected", "已筛选长搜索结果", "INFO", 420.0),
        ("retrieval.search_kept", "未选出足够精简的结果，保留原回执", "INFO", 375.0),
        ("retrieval.search_failed", "本机筛选不可用，保留原回执", "WARNING", 1000.0),
        ("retrieval.search_unavailable", "检索清单不可用，保留原回执", "WARNING", None),
        ("retrieval.batch", "只读工具批次已执行", "INFO", 2.0),
        ("retrieval.planned", "已执行角色首批变动读取", "INFO", None),
        ("retrieval.reused", "已核对并复用只读结果", "INFO", None),
        ("retrieval.static_failed", "静态定位不可用，按原范围核实", "WARNING", None),
        ("retrieval.fallback", "本机提词失败，使用原文检索", "WARNING", None),
        ("retrieval.lexical", "语义检索不可用，保留词项排序", "WARNING", None),
        ("retrieval.hybrid", "精排不可用，保留联合排序", "WARNING", None),
        ("retrieval.rules", "本地索引不可用，保留标题规则", "WARNING", None),
        ("semantic.loaded", "语义模型已加载", "INFO", 17.5),
        ("semantic.scored", "语义评分完成", "INFO", 0.25),
        ("rerank.loaded", "精排模型已加载", "INFO", 31.5),
        ("rerank.scored", "精排评分完成", "INFO", 1.25),
        ("request.summary.failed", "请求摘要保存失败", "WARNING", None),
    ]
    private = {"message": "PRIVATE", "query": "PRIVATE", "error": "PRIVATE"}
    with active.open("ab") as log:
        for name, _, level, elapsed in expected:
            metrics = {} if elapsed is None else {"elapsed_ms": elapsed}
            log.write(_line(name, level=level, **private, **metrics))
    update = feed.read(first[0])
    assert update and update[1] == "append" and update[2].skipped == 0
    events = update[2].events
    assert [
        (row.event, row.model_dump()["message"], row.level, row.elapsed_ms) for row in events
    ] == expected
    assert "PRIVATE" not in update[2].model_dump_json()

    invalid = [
        _line("retrieval.unknown"),
        _line("retrieval.extracted", elapsed_ms=-1),
        _line("semantic.scored", elapsed_ms=True),
        _line("request.summary.failed", request_summary="PRIVATE"),
    ]
    with active.open("ab") as log:
        log.writelines(invalid)
    snapshot = feed.read()
    assert snapshot and snapshot[2].skipped == len(invalid)
    assert snapshot[2].events[1:] == events
    assert list(iter_history(tmp_path)) == list(snapshot[2].events) + [None] * len(invalid)


def test_snapshot_validates_topic_and_tool_labels_and_keeps_missing_fields(tmp_path: Path) -> None:
    summary = "检查工具调用日志"
    (tmp_path / "llm.jsonl").write_bytes(
        _line()
        + _line("tool.started", tool="command_execution")
        + _line(request_summary=summary, message="PRIVATE", summary="PRIVATE")
        + _line("tool.failed", tool="mcp_tool_call", tool_name="read_file", arguments="PRIVATE")
        + _line(request_summary="检查日志监测、PRIVATE")
        + _line(request_summary="检查日志监测、工具调用、意图识别、需求摘要")
        + _line(request_summary="检查日志监测、日志监测")
        + _line("agent.started", request_summary=summary)
        + _line("tool.started", tool="command_execution", tool_name="git PRIVATE")
        + _line("tool.completed", tool="web_search", tool_name="git")
        + _line("tool.completed", tool_name="git")
        + _line("request.started", tool="command_execution", tool_name="git")
    )
    with TestClient(create_app(tmp_path, tmp_path / "dist"), base_url=_ORIGIN) as client:
        response = client.get("/api/events")
    assert response.status_code == 200 and "PRIVATE" not in response.text
    batch = response.json()
    assert batch["skipped"] == 8
    bare_start, bare_tool, start, tool = batch["events"]
    assert "request_summary" not in bare_start and bare_start["message"] == "开发请求开始"
    assert "tool_name" not in bare_tool and bare_tool["message"] == "工具调用开始"
    assert start["request_summary"] == summary and summary in start["message"]
    assert tool["tool_name"] == "read_file" and tool["message"] == "工具调用失败 · read_file"


def test_monitor_replays_only_safe_diagnostics_from_codex(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    item = {
        "type": "command_execution",
        "command": "pwsh -Command 'uv run --locked python -m pytest private'",
        "id": "item_1",
        "exit_code": 1,
        "aggregated_output": "Access to private is denied.",
    }
    try:
        with request_context("task-5"):
            stream = CodexEvents(Role.TEST_ENGINEER)
            for kind in ("item.started", "item.completed"):
                stream.handle_line(json.dumps({"type": kind, "item": item}).encode())
    finally:
        shutdown_llm_logging()
    with TestClient(create_app(tmp_path, tmp_path / "dist"), base_url=_ORIGIN) as client:
        response = client.get("/api/events")
    console = capsys.readouterr().err
    raw = (tmp_path / "llm.jsonl").read_text("utf-8")
    assert "private" not in raw + console + response.text
    assert "failure_reason=权限不足" in console and "tool_action=uv run python -m pytest" in console
    start, failed = response.json()["events"]
    assert failed["tool_name"] == start["tool_name"] == "uv"
    assert failed["tool_action"] == start["tool_action"] == "uv run python -m pytest"
    assert "failure_reason" not in start and failed["failure_reason"] == "权限不足"
    assert failed["message"] == "工具调用失败 · uv run python -m pytest · 权限不足"
    assert failed["level"] == "ERROR" and failed["exit_code"] == 1


def test_no_match_is_only_valid_for_rg_failures() -> None:
    labels = {"tool": "command_execution", "failure_reason": "检索无匹配"}
    row = MonitorEvent.model_validate_json(_line("tool.failed", **labels, tool_name="rg"))
    assert row.failure_reason == "检索无匹配"
    with pytest.raises(ValueError):
        MonitorEvent.model_validate_json(_line("tool.failed", **labels, tool_name="git"))
    with pytest.raises(ValueError):
        MonitorEvent.model_validate_json(_line("tool.completed", **labels, tool_name="rg"))


def test_monitor_rejects_modified_diagnostics_and_keeps_partial_failures(tmp_path: Path) -> None:
    labels = {"tool": "command_execution", "tool_name": "git"}
    (tmp_path / "llm.jsonl").write_bytes(
        _line("tool.failed", **labels, exit_code=1)
        + _line("tool.failed", **labels, failure_reason="权限不足 PRIVATE")
        + _line("tool.failed", **labels, tool_action="git status、PRIVATE")
        + _line("tool.failed", **labels, tool_action="npm run build")
        + _line("tool.failed", **labels, tool_action="git log、git log")
        + _line("tool.failed", **labels, tool_action="git log、git status、git diff、uv")
        + _line("tool.failed", tool="web_search", tool_action="git status")
        + _line("tool.completed", **labels, failure_reason="权限不足")
        + _line("request.started", failure_reason="权限不足")
    )
    with TestClient(create_app(tmp_path, tmp_path / "dist"), base_url=_ORIGIN) as client:
        response = client.get("/api/events")
    assert "PRIVATE" not in response.text and response.json()["skipped"] == 8
    (failure,) = response.json()["events"]
    assert "tool_action" not in failure and "failure_reason" not in failure
    assert failure["message"] == "工具调用失败 · git"


@pytest.mark.parametrize(
    "summary",
    [
        "角色管理",
        "日志监测 · 工具调用",
        "角色管理 · 意图识别 · 工具调用",
        "角色管理 · PRIVATE",
        "角色管理 · 工具调用 · 配置管理 · 权限控制",
        "角色管理 · 角色管理",
        "角色管理·工具调用",
        "角色管理 · ",
        "角色管理\n",
        "当前方案",
        "静默告警",
        "检查角色管理 · 工具调用",
    ],
)
def test_monitor_rejects_old_topic_lists_and_invalid_summaries(summary: str) -> None:
    with pytest.raises(ValueError):
        MonitorEvent.model_validate_json(_line(request_summary=summary))


@pytest.mark.parametrize(
    ("event", "level", "message"),
    [
        ("execution.silent", "WARNING", "执行暂无新事件，继续观察"),
        ("stream.failed", "ERROR", "执行通道中断"),
    ],
)
def test_monitor_rebuilds_execution_messages(event: str, level: str, message: str) -> None:
    row = MonitorEvent.model_validate_json(
        _line(event, level=level, role="test_engineer", message="PRIVATE", elapsed_ms=300000)
    )
    assert row.role == Role.TEST_ENGINEER and row.level == level and row.elapsed_ms == 300000
    assert row.model_dump()["message"] == message and "PRIVATE" not in row.model_dump_json()


def test_monitor_keeps_development_recovery_bound_to_role_call() -> None:
    call_id = "c" * 32
    row = MonitorEvent.model_validate_json(
        _line("execution.recovery", role="backend_developer", agent_call_id=call_id)
    )
    assert row.role is Role.BACKEND_DEVELOPER and row.agent_call_id == call_id
    assert row.model_dump()["message"] == "开发角色继续处理已核实的问题"


def test_roles_expose_only_public_registry_fields(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        response = client.get("/api/roles", headers={"Sec-Fetch-Site": "same-origin"})

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    pilot, manager, developer, tester, reviewer = response.json()
    assert pilot == {
        "id": "pilot",
        "name": "总控 Agent",
        "description": ROLE_REGISTRY[Role.PILOT].description,
        "can_execute": False,
    }
    assert set(manager) == set(pilot)
    assert manager["id"] == "pilot_manager" and manager["name"] == "项目经理"
    assert manager["description"] and manager["can_execute"] is False
    assert set(developer) == set(pilot)
    assert developer["id"] == "pilot_developer" and developer["name"] == "开发 Agent"
    assert developer["description"] and developer["can_execute"] is True
    assert set(tester) == set(pilot)
    assert tester["id"] == "pilot_tester" and tester["name"] == "测试 Agent"
    assert tester["description"] and tester["can_execute"] is True
    assert set(reviewer) == set(pilot)
    assert reviewer["id"] == "pilot_reviewer" and reviewer["name"] == "只读审查 Agent"
    assert reviewer["description"] and reviewer["can_execute"] is False


def test_roles_read_the_native_description_from_project_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        "[agents.pilot_manager]\n"
        'description = "指定的只读规划职责"\n'
        'config_file = "private.toml"\n'
        "[agents.pilot_developer]\n"
        'description = "指定的开发职责"\n'
        'config_file = "private-developer.toml"\n'
        "[agents.pilot_reviewer]\n"
        'description = "指定的只读审查职责"\n'
        'config_file = "private-reviewer.toml"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("workbench.monitor.backend.monitor_api._CODEX_CONFIG", config)
    tester_config = tmp_path / "pilot-tester.toml"
    tester_config.write_text(
        'description = "指定的独立测试职责"\ndeveloper_instructions = "private instruction"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("workbench.agents.pilot_tester._ROLE_FILE", tester_config)
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        response = client.get("/api/roles", headers={"Sec-Fetch-Site": "same-origin"})
    assert response.status_code == 200
    assert [role["description"] for role in response.json()[1:]] == [
        "指定的只读规划职责",
        "指定的开发职责",
        "指定的独立测试职责",
        "指定的只读审查职责",
    ]
    assert "private.toml" not in response.text
    assert "private-developer.toml" not in response.text
    assert "private instruction" not in response.text


def test_roles_reject_cross_origin_access(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        response = client.get(
            "/api/roles",
            headers={"Origin": "http://127.0.0.1:9999", "Sec-Fetch-Site": "cross-site"},
        )

    assert response.status_code == 403
    assert response.json() == {"detail": "仅支持本机同源访问"}


def test_roles_reject_query_parameters(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        response = client.get("/api/roles?role=unknown", headers={"Sec-Fetch-Site": "same-origin"})

    assert response.status_code == 400
    assert response.json() == {"detail": "接口不接收查询参数"}


def test_roles_reject_same_origin_post(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        response = client.post(
            "/api/roles", json={}, headers={"Origin": _ORIGIN, "Sec-Fetch-Site": "same-origin"}
        )

    assert response.status_code == 405
    assert response.json() == {"detail": "Method Not Allowed"}


def test_only_local_read_only_access(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("monitor", encoding="utf-8")
    (dist / "llm.jsonl").write_bytes(_line(message="PRIVATE"))
    (dist / "assets").mkdir()
    (dist / "assets" / "index-example.js").write_text("monitor()", encoding="utf-8")
    caplog.set_level(logging.INFO, logger="uvicorn.monitor")
    with TestClient(create_app(tmp_path / "logs", dist), base_url=_ORIGIN) as client:
        assert client.get("/").text == "monitor"
        navigation = {
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
        }
        assert client.get("/", headers=navigation).text == "monitor"
        assert client.get("/api/events", headers=navigation).status_code == 403
        assert client.get("/assets/index-example.js").text == "monitor()"
        assert client.get("/llm.jsonl").status_code == 404
        assert client.get("/docs").status_code == 404
        assert client.post("/api/events").status_code == 405
        for route in ("/api/events", "/api/stream"):
            assert client.get(route + "?path=PRIVATE").status_code == 400
            for headers in (
                {"Host": "localhost.example.org"},
                {"Origin": "http://127.0.0.1:9999"},
                {"Origin": "null"},
                {"Sec-Fetch-Site": "cross-site"},
            ):
                assert client.get(route, headers=headers).status_code == 403
    messages = [r.message for r in caplog.records if r.name == "uvicorn.monitor"]
    assert any("route=/api/events | status=400" in m for m in messages)
    assert all("PRIVATE" not in m for m in messages)


def test_unavailable_link_does_not_disclose_target_and_recovers(tmp_path: Path) -> None:
    private = tmp_path / "other"
    private.write_bytes(_line(request_id="PRIVATE"))
    active = tmp_path / "llm.jsonl"
    active.hardlink_to(private)
    with TestClient(create_app(tmp_path, tmp_path / "dist"), base_url=_ORIGIN) as client:
        response = client.get("/api/events")
        assert response.json()["source"] == "unavailable"
        assert response.json()["events"] == [] and "PRIVATE" not in response.text
        active.unlink()
        active.write_bytes(_line())
        assert client.get("/api/events").json()["source"] == "ready"


def test_feed_handles_partial_lines_reconnection_and_rotation(tmp_path: Path) -> None:
    active = tmp_path / "llm.jsonl"
    active.write_bytes(_line())
    feed = EventFeed(tmp_path)
    first = feed.read()
    assert first and first[1] == "snapshot"
    with patch(
        "workbench.monitor.backend.event_feed._LogFile.read_from", side_effect=AssertionError
    ):
        assert feed.read(first[0]) is None
    with active.open("ab") as file:
        file.write(_line("request.finished")[:-1])
    assert feed.read(first[0]) is None
    with active.open("ab") as file:
        file.write(b"\nbad\n")
    delta = feed.read(first[0])
    assert delta and delta[1] == "append" and delta[2].skipped == 1
    assert [item.event for item in delta[2].events] == ["request.finished"]
    reconnect = feed.read()
    assert reconnect and reconnect[1] == "snapshot" and len(reconnect[2].events) == 2

    archive = tmp_path / "llm.jsonl.2026-12-15"
    active.rename(archive)
    active.write_bytes(_line("agent.started"))
    rotated = feed.read(delta[0])
    assert rotated and rotated[1] == "snapshot" and len(rotated[2].events) == 3
    active.write_bytes(_line("tool.started") + _line("tool.completed"))
    rewritten = feed.read(rotated[0])
    assert rewritten and rewritten[1] == "snapshot" and len(rewritten[2].events) == 4
    archive.unlink()
    reduced = feed.read(rewritten[0])
    assert reduced and reduced[1] == "snapshot" and len(reduced[2].events) == 2
    active.write_bytes(b"")
    cleared = feed.read(reduced[0])
    assert cleared and cleared[1] == "snapshot" and cleared[2].source == "empty"


def test_recent_window_and_incremental_updates_are_bounded(tmp_path: Path) -> None:
    active = tmp_path / "llm.jsonl"
    active.write_bytes(b"".join(_line(request_id=str(i)) for i in range(4001)))
    feed = EventFeed(tmp_path)
    window = feed.read()
    assert window and window[2].truncated and len(window[2].events) == 4000
    assert window[2].events[0].request_id == "1"
    with active.open("ab") as file:
        file.write(_line(request_id="4001"))
    delta = feed.read(window[0])
    assert delta and delta[1] == "append" and len(delta[2].events) == 1
    with active.open("ab") as file:
        file.write(b"invalid\n")
    reset = feed.read(delta[0])
    assert reset and reset[1] == "snapshot" and reset[2].skipped == 1
    assert len(reset[2].events) == 3999 and reset[2].events[-1].request_id == "4001"


@pytest.mark.parametrize("stop_server", [False, True])
def test_sse_snapshot_append_and_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_server: bool
) -> None:
    # 直接驱动 ASGI，避免普通测试客户端等到无限事件流结束才交付数据。
    monkeypatch.setattr("workbench.monitor.backend.monitor_api._POLL_SECONDS", 0.01)
    shutting_down = asyncio.Event()
    app = create_app(tmp_path, tmp_path / "dist", should_stop=shutting_down.is_set)
    active = tmp_path / "llm.jsonl"
    active.write_bytes(
        _line(request_summary="展示脱敏后的需求摘要，不留存原文", message="PRIVATE")
        + _workflow_line("task-1", "running")
    )
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "scheme": "http",
        "method": "GET",
        "path": "/api/stream",
        "query_string": b"",
        "headers": [(b"host", b"localhost")],
        "server": ("localhost", 80),
        "client": ("127.0.0.1", 9000),
    }
    frames: list[tuple[str, str]] = []
    stopped = asyncio.Event()

    async def receive() -> Message:
        await stopped.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            assert b"text/event-stream" in dict(message["headers"])[b"content-type"]
        elif body := message.get("body"):
            frame = dict(line.split(": ", 1) for line in body.decode().splitlines() if ": " in line)
            if "event" not in frame:
                return
            payload = json.loads(frame["data"])
            assert len(payload["events"]) == 2
            assert "progress" not in payload["events"][1]
            (workflow,) = payload["workflows"]
            assert workflow["request_id"] == "task-1"
            assert workflow["tasks"][0]["dependsOn"] == []
            assert "PRIVATE" not in frame["data"]
            frames.append((frame["event"], payload["events"][0]["event"]))
            if len(frames) == 1:
                assert workflow["tasks"][0]["status"] == "running"
                assert payload["events"][0]["request_summary"] == "展示脱敏后的需求摘要，不留存原文"
                with active.open("ab") as file:
                    file.write(
                        _line(
                            "tool.failed",
                            tool="command_execution",
                            tool_name="rg",
                            tool_action="rg、git status",
                            failure_reason="权限不足",
                            command="PRIVATE",
                        )
                        + _workflow_line("task-1", "failed")
                    )
            else:
                assert workflow["tasks"][0]["status"] == "failed"
                assert payload["events"][0]["tool_name"] == "rg"
                assert payload["events"][0]["tool_action"] == "rg、git status"
                assert payload["events"][0]["failure_reason"] == "权限不足"
                if stop_server:
                    shutting_down.set()
                else:
                    stopped.set()

    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=5))
    assert frames == [("snapshot", "request.started"), ("append", "tool.failed")]
    reconnect = EventFeed(tmp_path).read()
    assert reconnect and reconnect[2].workflows
    assert reconnect[2].workflows[0].stages[0].status == "failed"
