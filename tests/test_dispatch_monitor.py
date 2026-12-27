"""用虚构快照核对原任务详情，无需启动工作台或连接真实任务库。"""

import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from workbench.agents import Role
from workbench.monitor.backend import task_api
from workbench.tools import tool_cache
from workbench.tools.continuation import ReadFollowup
from workbench.tools.tool_cache import ReadQuality, ReadRecovery, ReadStats, ToolTimings
from workbench.workflow.entry import ChatRequest, DevelopmentTask
from workbench.workflow.intent import RequirementDocument, TaskBreakdown, WorkTask, role_dispatch
from workbench.workflow.intent.dispatch import Assignment, DispatchPlan, DispatchRun
from workbench.workflow.intent.intent_recognition import IntentDecision, Target
from workbench.workflow.intent.task_state import TaskState
from workbench.workflow.task_store import TaskSession, open_task_store

_RECOVERY = ReadRecovery(
    file=1,
    batch=1,
    search=0,
    line=0,
    original_chars=14400,
    returned_chars=7980,
    body_chars=12000,
    repeated_chars=100,
    continuations=2,
    continued=1,
    retruncated=0,
    continuation_chars=3900,
    estimated_tokens=975,
    opened=2,
    closed=1,
)


def test_read_recovery_counts_actual_gaps_and_same_body_only() -> None:
    with tool_cache.tool_session():
        cache = tool_cache.current_cache()
        assert cache is not None
        with cache.lock:
            cache.record_quality(b"read", 2, empty=False, truncated=True, text="头尾")
            cache.record_recovery(
                2,
                reasons=("file", "batch", "search", "line"),
                original_chars=30000,
                returned_chars=2,
                truncated=True,
                opened=2,
            )
            cache.record_quality(b"read", 1, empty=False, truncated=False, text="新版本")
            cache.record_quality(b"other", 1, empty=False, truncated=False, text="头尾")
            cache.record_quality(
                b"page", 1, empty=False, truncated=True, text="a" * 400, continuation=True
            )
            cache.record_recovery(
                1,
                reasons=("file",),
                original_chars=9000,
                returned_chars=400,
                continuation=True,
                truncated=True,
                continuation_chars=400,
                opened=1,
                closed=1,
            )
            cache.record_recovery(1, continuation=True, success=False)
        recovery = tool_cache.read_recovery()
        assert recovery is not None
        assert recovery.model_dump(exclude={"estimated_tokens"}) == dict(
            file=3,
            batch=2,
            search=2,
            line=2,
            original_chars=69000,
            returned_chars=404,
            body_chars=409,
            repeated_chars=2,
            continuations=2,
            continued=1,
            retruncated=1,
            continuation_chars=400,
            opened=3,
            closed=1,
        )
        assert recovery.estimated_tokens > 0
        assert b"read" in cache.seen_queries
        with cache.lock:
            cache.remember(b"read", {}, {})
            cache.pages[b"read"] = [{}]
            cache.remember(b"read", {}, {})
            assert not cache.pages
            cache.pages[b"read"] = [{}]
            for i in range(64):
                cache.remember(bytes([i]), {}, {})
            assert not cache.pages
            cache.pages[b"last"] = [{}]
    assert not cache.pages and not cache.seen_bodies
    assert tool_cache.read_recovery() is None


def test_call_ids_are_optional_but_strict_and_unique_in_snapshots() -> None:
    run = DispatchRun.from_metrics(
        Role.PROJECT_MANAGER, "document", None, {"agent_call_id": "a" * 32}, None, None, None
    )
    legacy = TaskState(dispatch_runs=(run, run))
    assert "agent_call_id" not in legacy.model_dump_json() and not legacy.receipt_runs()
    assert TaskState.model_validate_json(legacy.model_dump_json()) == legacy
    for invalid in ("", "A" * 32, "b" * 31, "c" * 33, " " + "d" * 32, 1):
        with pytest.raises(ValueError):
            DispatchRun.model_validate({**dict(run), "agent_call_id": invalid})
    current = DispatchRun.model_validate({**dict(run), "agent_call_id": "b" * 32})
    with pytest.raises(ValueError, match="角色调用编号重复"):
        TaskState(dispatch_runs=(run, current, current))


def test_role_read_stats_are_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    pm = Role.PROJECT_MANAGER
    dispatch = role_dispatch.RoleDispatch(
        decision=IntentDecision(
            intent="execution",
            summary="字段测试",
            targets=[Target(role=Role.TEST_ENGINEER, capability="test", optional=False)],
        ),
        roles=(Role.TEST_ENGINEER,),
        request_id="a" * 32,
        models={},
        text="验证字段",
        history=(),
        context=None,
        recorder=None,
        prepare_only=True,
    )
    dispatch._agents[pm] = Mock()
    monkeypatch.setattr(role_dispatch, "is_request_tracked", lambda _: True)
    monkeypatch.setattr(role_dispatch, "invoke_role", Mock(return_value="模拟答复"))
    before = ReadStats(full=2, cold=1, file_reuses=1, ast_reuses=1)
    after = ReadStats(
        full=3,
        partial=1,
        cold=2,
        changed=1,
        uncovered=1,
        failed=1,
        file_reuses=4,
        section_reuses=2,
        search_reuses=1,
        ast_reuses=3,
        manifest_changes=1,
    )
    monkeypatch.setattr(
        role_dispatch, "read_stats", Mock(side_effect=[before, after, after, after, None, None])
    )
    monkeypatch.setattr(
        role_dispatch, "read_counts", Mock(side_effect=[(2, 3), (3, 9), (3, 9), (3, 9), None, None])
    )
    prior = ReadQuality(observed=2, repeated=1, complete=1, truncated=0)
    final = ReadQuality(observed=6, repeated=2, complete=3, truncated=1)
    monkeypatch.setattr(
        role_dispatch, "read_quality", Mock(side_effect=[prior, final, final, final, None, None])
    )
    extra = ReadRecovery.model_validate({k: 2 * v for k, v in _RECOVERY.model_dump().items()})
    monkeypatch.setattr(
        role_dispatch,
        "read_recovery",
        Mock(side_effect=[_RECOVERY, extra, extra, extra, None, None]),
    )
    initial = ToolTimings(read_batches=1, read_ms=42)
    measured = ToolTimings(read_batches=3, read_ms=58, lint_calls=1, lint_ms=100)
    monkeypatch.setattr(
        role_dispatch,
        "tool_timings",
        Mock(side_effect=[initial, measured, measured, measured, None, None]),
    )
    for _ in range(3):
        dispatch.invoke(pm, "document")
        dispatch.save()
    run, idle, unmeasured = dispatch.state.dispatch_runs
    call_ids = {r.agent_call_id for r in dispatch.state.dispatch_runs}
    assert len(call_ids) == 3 and None not in call_ids
    assert (run.reused_reads, run.eligible_reads) == (1, 6)
    assert run.read_quality == ReadQuality(observed=4, repeated=1, complete=2, truncated=1)
    assert run.read_recovery == _RECOVERY
    followup = dict(
        confirmed=2, resumed=1, overlap=0, same_file=0, search=0, other=1, failed=0, no_read=0
    )
    counted = DispatchRun.model_validate({**dict(run), "read_followup": followup})
    assert counted.read_followup and counted.read_followup.resumed == 1
    for changes in (
        {"confirmed": 3},
        {"other": True},
        {"other": -1, "search": 2},
        {"resumed": 2, "other": 0},
        {"no_read": 1},
        {"query": "private-argument"},
    ):
        with pytest.raises(ValueError):
            DispatchRun.model_validate({**dict(run), "read_followup": {**followup, **changes}})
    with pytest.raises(ValueError):
        DispatchRun.model_validate({**dict(idle), "read_followup": followup})
    with pytest.raises(ValueError):
        DispatchRun.model_validate({**dict(run), "read_followup": {"resumed": 1, "other": 1}})
    assert run.tool_timings == ToolTimings(read_batches=2, read_ms=16, lint_calls=1, lint_ms=100)
    assert run.read_stats == ReadStats(
        full=1,
        partial=1,
        cold=1,
        changed=1,
        uncovered=1,
        failed=1,
        file_reuses=3,
        section_reuses=2,
        search_reuses=1,
        ast_reuses=2,
        manifest_changes=1,
    )
    assert (idle.reused_reads, idle.eligible_reads) == (0, 0)
    assert (unmeasured.reused_reads, unmeasured.eligible_reads) == (None, None)
    for item in (idle, unmeasured):
        assert "read_stats" not in item.model_dump()
        assert "read_quality" not in item.model_dump()
        assert "read_recovery" not in item.model_dump()
        assert "tool_timings" not in item.model_dump()
    for missing in (
        {"read_recovery"},
        {"read_quality", "read_recovery"},
        {"read_stats", "read_quality", "read_recovery", "tool_timings"},
    ):
        legacy = run.model_dump_json(exclude=missing)
        assert DispatchRun.model_validate_json(legacy).model_dump_json() == legacy
    for quality in (
        {"observed": 0, "repeated": 0, "complete": 0, "truncated": 0},
        {**dict(final), "observed": 6},
        {**dict(final), "observed": 5, "truncated": 3},
        {**dict(final), "observed": 5, "repeated": 6},
        {**dict(final), "observed": 5, "raw": "private"},
        {**dict(final), "observed": 5, "truncated": True},
        {"observed": 5},
    ):
        with pytest.raises(ValueError):
            DispatchRun.model_validate({**dict(run), "read_quality": quality})
    for change in ({"reused_reads": 2}, {"eligible_reads": 5}, {"eligible_reads": None}):
        with pytest.raises(ValueError, match="缓存明细"):
            DispatchRun.model_validate({**dict(run), **change})
    with pytest.raises(ValueError, match="缓存明细"):
        DispatchRun.model_validate({**dict(idle), "read_stats": ReadStats()})
    for changes in (
        {"closed": 2},
        {"continuations": 3},
        {"continued": 0},
        {"retruncated": 2},
        {"repeated_chars": 12001},
        {"continuation_chars": 12001},
        {"original_chars": 7979},
        {"line": 7},
        {"search": -1},
        {"line": True},
        {"raw": "private"},
    ):
        with pytest.raises(ValueError):
            DispatchRun.model_validate(
                {**dict(run), "read_recovery": {**dict(_RECOVERY), **changes}}
            )
    with pytest.raises(ValueError):
        DispatchRun.model_validate({**dict(run), "read_quality": None})
    failed = ReadRecovery.model_validate(
        dict.fromkeys(ReadRecovery.model_fields, 0) | {"continuations": 1}
    )
    assert (
        DispatchRun.model_validate(
            {**dict(run), "read_quality": None, "read_recovery": failed}
        ).read_recovery
        == failed
    )


def test_dispatch_snapshot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "workbench.workflow.task_store._get_task_path", lambda: tmp_path / "test.db"
    )
    session = TaskSession(
        DevelopmentTask(request_id="b" * 32, request=ChatRequest(text="private-original"))
    )
    session.save()
    app = FastAPI()
    app.include_router(task_api.create_task_router())
    path = f"/api/tasks/{session.request_id}"
    dispatch = DispatchPlan(
        difficulty="L1",
        risk="low",
        strategy="single",
        reason="验证单个字段",
        assignments=(Assignment(task_id=1, effort="low", locations=(2,)),),
    )
    run = DispatchRun.from_metrics(
        Role.PROJECT_MANAGER,
        "document",
        None,
        {"model": "fixture"},
        (0, 0),
        (0, 1),
        None,
        read_stats=ReadStats(cold=1),
        read_quality=ReadQuality(observed=1, repeated=0, complete=0, truncated=1),
        read_recovery=_RECOVERY.model_copy(
            update={
                "body_chars": 8000,
                "repeated_chars": 0,
                "continuations": 0,
                "continued": 0,
                "continuation_chars": 0,
                "estimated_tokens": 0,
                "closed": 0,
            }
        ),
        read_followup=ReadFollowup(
            confirmed=1, resumed=0, overlap=1, same_file=0, search=0, other=0, failed=0, no_read=1
        ),
        tool_timings=ToolTimings(read_batches=1, read_ms=37),
    )
    with TestClient(app) as client:
        unplanned = client.get(path).json()
        assert unplanned["dispatch"] is None and unplanned["dispatch_runs"] == []
        state = TaskState(
            decision=IntentDecision(
                intent="execution",
                summary="字段测试",
                targets=[Target(role=Role.TEST_ENGINEER, capability="test", optional=False)],
            ),
            document=RequirementDocument(
                verdict="ready",
                goal="演示",
                scope="单字段",
                acceptance="校验非空",
                questions="",
                reverse="private-reverse",
                counterexample="空值",
                conflict="仅本地",
                feasibility="模拟",
            ),
            breakdown=TaskBreakdown(
                tasks=(
                    WorkTask(
                        title="验证字段",
                        role=Role.TEST_ENGINEER,
                        priority="P1",
                        dependsOn=(),
                        acceptance="校验非空",
                    ),
                ),
                dispatch=dispatch,
            ),
            dispatch_runs=(run,),
        )
        session.save(**dict(state))
        with open_task_store() as db:
            snapshot = db.execute("SELECT snapshot FROM tasks").fetchone()[0]
            assert DevelopmentTask.model_validate_json(snapshot).state.dispatch_runs == (run,)
        response = client.get(path)
        assert response.status_code == 200 and "private-" not in response.text
        view = response.json()
        assert view["dispatch"] == dispatch.model_dump(mode="json")
        assert view["dispatch_runs"] == [
            run.model_dump(mode="json", exclude={"standard_tools", "proof"})
        ]
        assert view["dispatch_runs"][0]["context_chars"] is None
        assert view["dispatch_runs"][0]["reused_reads"] == 0
        assert view["completed_ids"] == [] and view["actions"] == []
        assert not view["requires_execution_authorization"] and view["decision_token"] is None

        def invalid_run(phase: str, number: int | None) -> str:
            data = session.task.model_dump(mode="json", by_alias=True)
            data["state"]["dispatch_runs"][0].update(phase=phase, task_id=number)
            return json.dumps(data)

        # 即使校验和正确，缺项或调用编号与阶段、计划不符也不能恢复或补写任务。
        for snapshot in (
            invalid_run("review", 0),
            invalid_run("breakdown", 1),
            invalid_run("task", None),
            invalid_run("test", 0),
            invalid_run("repair", 2),
            session.task.model_dump_json(by_alias=True, exclude={"state"}),
            session.task.model_dump_json(by_alias=True, exclude={"state": {"reports"}}),
            session.task.model_dump_json(
                by_alias=True, exclude={"state": {"breakdown": {"dispatch"}}}
            ),
            session.task.model_dump_json(by_alias=True, exclude={"state": {"dispatch_runs"}}),
        ):
            digest = hashlib.sha256(snapshot.encode()).digest()
            with open_task_store() as db:
                db.execute("UPDATE tasks SET snapshot = ?, digest = ?", (snapshot, digest))
                result = client.get(path)
                assert result.status_code == 503 and "快照格式" in result.json()["detail"]
                assert "private-" not in result.text
                retired = client.post(
                    path + "/decisions",
                    json={"action": "cancel", "expected_revision": view["revision"]},
                )
                assert retired.status_code == 410 and "private-" not in retired.text
                assert db.execute("SELECT revision, snapshot, digest FROM tasks").fetchall() == [
                    (view["revision"], snapshot, digest)
                ]
