"""V3 隔离对照。在测试进程替换一次求值，不改候选源码或真实任务。"""

import json
import socket
import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import closing, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import test_pilot_developer as dev
import test_pilot_lifecycle as lifecycle
from test_pilot_developer import developer_project as developer_project
from test_pilot_graph import roles as roles
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developing as developing
from test_pilot_lifecycle import pilot as pilot
from test_pilot_workflow import _SCOPE, _TARGET

from workbench.agents.check_effectiveness import BusinessAssertion, Reading
from workbench.agents.pilot_tester import PilotTestResult
from workbench.tools.tool_scope import ToolError
from workbench.workflow import pilot_graph, pilot_tester, task_store
from workbench.workflow import pilot_test_checks as mailbox
from workbench.workflow.pilot_lifecycle import Development, Verify
from workbench.workflow.pilot_state import read_pilot_state
from workbench.workflow.task_store import TaskConflictError


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """在建库前限定连接范围，旁路统计即使上层捕获异常也会留下痕迹。"""
    connect = sqlite3.connect
    attempts: list[str] = []

    def checked(database: str | Path, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        path = str(database)
        if path.startswith("file:"):
            allowed = (
                path.startswith(tmp_path.as_uri() + "/")
                and path.endswith("?mode=ro")
                and "%" not in path[len(tmp_path.as_uri()) :]
                and ".." not in path
            )
        else:
            allowed = path == ":memory:" or Path(path).resolve().is_relative_to(tmp_path.resolve())
        if not allowed:
            attempts.append("database")
            raise AssertionError("禁止连接隔离目录之外的库")
        connection: sqlite3.Connection = connect(database, *args, **kwargs)
        return connection

    def forbidden(*args: object, **kwargs: object) -> None:
        attempts.append("network")
        raise AssertionError("禁止网络访问")

    monkeypatch.setattr(sqlite3, "connect", checked)
    for operation in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, operation, forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    yield
    assert attempts == []


@dataclass(frozen=True)
class _Observed:
    immediate: str
    stored: str
    reopened: str
    route: str
    conflict: bool


def test_isolated_state_consumers(
    tmp_path: Path, developer_project: Path, developing: Development, roles: tuple[Mock, Mock, Mock]
) -> None:
    # 独立预期先于执行。批准两项，只有第一项正式失败时不允许派发返修。
    points = ("immediate", "stored", "reopened")
    assertions = {
        key: BusinessAssertion(point=key, expected="blocked", fault="failed") for key in points
    }
    completeness = BusinessAssertion(point="complete", expected=True, fault=False)
    reported: dict[str, tuple[str, ...]] = {}
    run = lifecycle._submit(developing)
    baseline = developing.handoff.baseline_commit
    candidate = pilot_tester._snapshot_candidate(baseline)
    _, tester, reviewer = roles
    original = pilot_tester.resolve_test_state
    second = mailbox.PilotApprovedCheck("second", "pytest", (_TARGET + "::test_second",))
    checks = (*lifecycle._CHECKS, second)

    def exercise(change: str, *, complete: bool = False, reverse: bool = False) -> _Observed:
        # 只复制临时夹具中尚未开始验收的快照，每次由原图签收同一份虚构候选。
        path = tmp_path / (change + ".sqlite3")
        with task_store.read_store_snapshot() as db, closing(sqlite3.connect(path)) as target:
            assert db is not None
            db.backup(target)
        instant: list[str] = []
        injections: list[str] = []
        actual = Mock(
            side_effect=[ToolError("check_failed", "1 failed", 1), f"{second.targets[0]}: 1 passed"]
        )
        tester.reset_mock()

        def report(
            task_id: str,
            *,
            run: pilot_tester.PilotTesterRun,
            on_started: Callable[[], None],
            message: str,
            **_: object,
        ) -> str:
            (box,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
            assert task_id == run.task_id and box.name in message
            assert run.check_ids == ("fixed", "second")
            on_started()
            items = []
            for key in run.check_ids if complete else run.check_ids[:1]:
                with redirect_stdout(StringIO()) as output:
                    assert mailbox.main((box.name, key)) == 0
                items.append({"check_id": key, "outcome": output.getvalue().strip()})
            if reverse:
                items.reverse()
            reported[change] = tuple(row["check_id"] for row in items)
            return dev._test_report(run, status="failed", results=items)

        def resolve(
            status: pilot_tester.TesterState,
            results: tuple[PilotTestResult, ...] | None,
            *,
            expected: int,
        ) -> pilot_tester.TesterState:
            caller = sys._getframe(1).f_code
            if caller is pilot_tester.record_pilot_tester_stage.__code__:
                point = "stored"
            elif caller is pilot_tester._read_run.__code__:
                point = "reopened"
            else:
                assert (
                    caller.co_name == "execute_claimed_test"
                    and caller.co_filename == pilot_graph.__file__
                )
                point = "immediate"
            value = original(status, results, expected=expected)
            if results and point == change:
                assert expected == 2 and len(results) == 1 and results[0].outcome == "failed"
                injections.append(point)
                # 即时及写入错取已返回数量，回读只改变还原值。其他消费点保持原样。
                value = (
                    "failed"
                    if point == "reopened"
                    else original(status, results, expected=len(results))
                )
            if point == "immediate":
                instant.append(value)
            return value

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(task_store, "_get_task_path", lambda: path)
            patch.setattr(pilot_graph, "resolve_test_state", resolve)
            patch.setattr(pilot_tester, "resolve_test_state", resolve)
            patch.setitem(mailbox._PYTHON, "pytest", actual)
            tester.side_effect = report
            conflict = False
            try:
                delivered = lifecycle._advance(event=Verify(run, checks, _SCOPE))
            except TaskConflictError as exc:
                # 只有同一业务值冲突允许继续检查原件，异常本身不充当检出依据。
                assert str(exc) == "无法回查本次独测签收状态"
                conflict = True
            else:
                assert delivered.verification and delivered.state
                assert delivered.verification.quality.status == (
                    "failed" if complete else "blocked"
                )
                assert delivered.phase == ("repair" if complete else "tester")
            with task_store.read_store_snapshot() as saved:
                assert saved is not None
                [(raw, payload, tree)] = saved.execute(
                    "SELECT state,results,candidate_tree FROM pilot_tester_runs "
                    "WHERE task_id=? AND developer_call_id=?",
                    (run.task_id, run.call_id),
                ).fetchall()
            state = read_pilot_state(run)
            assert (
                state.test and state.test.results and state.candidate_tree == tree == candidate[0]
            )
            rows = [("fixed", "failed")] + ([("second", "passed")] if complete else [])
            assert [(i["check_id"], i["outcome"]) for i in json.loads(payload)] == rows
            assert [(r.check_id, r.outcome) for r in state.test.results] == rows
            assert len(instant) == 1 and actual.call_count == len(rows)
            assert set(injections) == ({change} if change in points else set())
            tester.assert_called_once()
            reviewer.assert_not_called()
            assert pilot_tester._snapshot_candidate(baseline) == candidate
            return _Observed(instant[0], raw, state.test.state, state.phase, conflict)

    control = exercise("control")
    assert control == _Observed("blocked", "blocked", "blocked", "tester", False)
    for key, expected in (
        ("immediate", _Observed("failed", "blocked", "blocked", "tester", True)),
        ("stored", _Observed("blocked", "failed", "blocked", "tester", False)),
        ("reopened", _Observed("blocked", "blocked", "failed", "repair", True)),
    ):
        changed = exercise(key)
        assert changed == expected
        result = assertions[key].compare(
            Reading(point=key, value=getattr(control, key)),
            Reading(point=key, value=getattr(changed, key)),
        )
        assert result.verdict == "detected" and result.variant == Reading(point=key, value="failed")
    complete = exercise("full", complete=True)
    reverse = exercise("reversed", complete=True, reverse=True)
    assert complete == reverse == _Observed("failed", "failed", "failed", "repair", False)
    assert reported["reversed"] == ("second", "fixed") and reported["control"] == ("fixed",)
    # 正式结果允许倒序。只按顺序比较会同时拒绝合法完整结果和缺项结果。
    missing = Reading(point="complete", value=control.route == "repair")
    for legal in (complete, reverse):
        accepted = Reading(point="complete", value=legal.route == "repair")
        assert completeness.compare(accepted, missing).verdict == "detected"
    ordered = tuple(check.check_id for check in checks)
    wrong = completeness.compare(
        Reading(point="complete", value=reported["reversed"] == ordered),
        Reading(point="complete", value=reported["control"] == ordered),
    )
    assert wrong.verdict == "false_rejection"


@pytest.mark.parametrize("point", ["writes", "dispatches"])
def test_response_only_misses_duplicate_effects(point: str) -> None:
    weak = BusinessAssertion(point="response", expected="ok", fault="rejected")
    strict = BusinessAssertion(point=point, expected=1, fault=2)

    def execute(extra: bool) -> dict[str, Reading]:
        dispatch = Mock()
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE receipts (id INTEGER)")
            for _ in range(2 if extra and point == "writes" else 1):
                db.execute("INSERT INTO receipts VALUES(1)")
            db.commit()
            for _ in range(2 if extra and point == "dispatches" else 1):
                dispatch("fixture")
            [(count,)] = db.execute("SELECT count(*) FROM receipts").fetchall()
            assert count == db.total_changes
            return {
                "response": Reading(point="response", value="ok"),
                "writes": Reading(point="writes", value=count),
                "dispatches": Reading(point="dispatches", value=dispatch.call_count),
            }

    control = execute(False)
    changed = execute(True)
    assert weak.compare(control["response"], changed["response"]).verdict == "missed"
    assert strict.compare(control[point], changed[point]).verdict == "detected"
    assert control[point].value == 1 and changed[point].value == 2
    for other in {"writes", "dispatches"} - {point}:
        assert control[other].value == changed[other].value == 1
