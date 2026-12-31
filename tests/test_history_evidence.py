"""F05-05、06。保留宿主原始材料，历史目标供人工核对，不实现质量报表。"""

import json
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call

import pytest
import test_pilot_developer as dev
import test_pilot_lifecycle as lifecycle
import test_pilot_test_retry as retry
from test_pilot_developer import developer_project as developer_project
from test_pilot_graph import roles as roles
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developing as developing
from test_pilot_lifecycle import pilot as pilot
from test_pilot_workflow import _SCOPE
from test_recovery_evidence import _FAILED, _FIRST, _PASSED, _SECOND, _reply
from test_recovery_evidence import isolated_evidence as isolated_evidence

from workbench.agents.pilot_tester import PilotTestResult
from workbench.tools.tool_scope import ToolError
from workbench.workflow import entry
from workbench.workflow import pilot_test_checks as mailbox
from workbench.workflow.pilot_lifecycle import Development, Repair, Verify
from workbench.workflow.pilot_tester import (
    PilotTesterSnapshot,
    PilotTestRetry,
    read_pilot_test_retry,
)
from workbench.workflow.task_store import TaskConflictError, read_task_store


def test_host_call_ownership_and_history(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F05-05。四版独测，第一、三版分别保留退回后的当前与归档镜像。"""
    probe, tester, reviewer = roles
    candidate = lifecycle._submit(developing)
    check = Mock(side_effect=ToolError("check_failed", "1 failed", 1))
    monkeypatch.setitem(mailbox._PYTHON, "pytest", check)
    answer = _reply(developer_project, "failed", ("fixed",))
    snapshots: list[PilotTesterSnapshot] = []

    def reuse_first_id(*args: Any, **kwargs: Any) -> str:
        report = answer(*args, **kwargs)
        run = kwargs["run"]
        old = snapshots[0].run
        assert run.call_id != old.call_id
        # 只借上版的独测号，开发调用、树、结果全部维持本版。
        with pytest.raises(ValueError, match="测试回执编号"):
            entry.record_pilot_tester_stage(
                run=run,
                status="failed",
                report_origin_verified=True,
                execution_stopped=True,
                report=json.dumps(json.loads(report) | {"call_id": old.call_id}),
                verified_results=(_FAILED,),
            )
        saved = entry.find_pilot_tester_run(task_id=run.task_id)
        assert saved and saved.run == run and saved.state == "started" and saved.results is None
        return report

    mirrors: dict[int, PilotTesterSnapshot] = {}
    for version in range(1, 5):
        tester.side_effect = reuse_first_id if version == 2 else answer
        saved = lifecycle._advance(event=Verify(candidate, (_FIRST,), _SCOPE))
        assert saved.state and saved.state.test and saved.state.repair_round == version - 1
        test = saved.state.test
        assert test.run.developer_call_id == candidate.call_id
        assert test.state == "failed" and test.results == (_FAILED,)
        snapshots.append(test)
        if version == 4:
            break
        returned = lifecycle._advance(event=Repair(candidate, True))
        assert returned.phase == "revising" and returned.state and returned.state.test == test
        if version in (1, 3):
            mirrors[version] = returned.state.test
        (developer_project / dev._PATH).write_text(f"revision {version}", encoding="utf-8")
        submitted = lifecycle._advance(event=lifecycle._revision(developing, candidate, "fixed"))
        assert submitted.run and submitted.run != candidate
        candidate = submitted.run
    assert probe.call_count == tester.call_count == check.call_count == 4
    reviewer.assert_not_called()
    assert len({test.run.call_id for test in snapshots}) == 4
    assert len({test.run.candidate_tree for test in snapshots}) == 4
    with read_task_store() as db:
        assert db is not None
        rows = db.execute(
            "SELECT call_id,tree,returned FROM pilot_codex_candidates "
            "WHERE task_id=? ORDER BY rowid",
            (candidate.task_id,),
        ).fetchall()
        assert [(row[0], row[1]) for row in rows] == [
            (test.run.developer_call_id, test.run.candidate_tree) for test in snapshots
        ]
        assert rows[-1][2] is None
        archived = [PilotTesterSnapshot.model_validate_json(row[2]) for row in rows[:-1]]
        assert archived == snapshots[:3]
        assert db.execute(
            "SELECT count(*) FROM pilot_test_progress WHERE task_id=?", (candidate.task_id,)
        ).fetchone() == (4,)

    # 只改隔离副本的第二版独测号。先用五份材料，再加入冲突版的镜像。
    first, second, third = archived
    assert mirrors == {1: first, 3: third}
    fourth = snapshots[-1]
    conflict = second.model_copy(
        update={"run": second.run.model_copy(update={"call_id": first.run.call_id})}
    )
    for copies in (1, 2):
        materials = [first, conflict, third, mirrors[3], fourth]
        if copies == 2:
            materials.insert(0, mirrors[1])
        by_call: dict[str, set[str]] = defaultdict(set)
        for source in materials:
            by_call[source.run.call_id].add(source.run.developer_call_id)
        assert by_call == {
            first.run.call_id: {first.run.developer_call_id, second.run.developer_call_id},
            third.run.call_id: {third.run.developer_call_id},
            fourth.run.call_id: {fourth.run.developer_call_id},
        }
        # 先核对跨版归属，再对剩余全等材料去重。保留冲突原件及其每份镜像。
        pending = [item for item in materials if len(by_call[item.run.call_id]) > 1]
        assert Counter(pending) == {first: copies, conflict: 1}
        remaining = Counter(materials) - Counter(pending)
        assert remaining == {third: 2, fourth: 1}
        assert Counter(item.state for item in remaining) == {"failed": 2}
        assert len(materials) == copies + 4 and len(set(materials)) == 4
    assert entry.find_pilot_tester_run(task_id=candidate.task_id) == fourth


def test_host_bound_budget_and_incomplete_history(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F05-06。原始独测与提额续测各一次。90、180 均比 60 大，仍非批准值。"""
    candidate = lifecycle._submit(developing)
    probe, tester, reviewer = roles
    check = Mock(
        side_effect=[
            ToolError("timeout"),
            f"{_SECOND.targets[0]}: 1 passed",
            f"{_FIRST.targets[0]}: 1 passed",
        ]
    )
    monkeypatch.setitem(mailbox._PYTHON, "pytest", check)
    original = (replace(_FIRST, timeout_seconds=60), replace(_SECOND, timeout_seconds=90))
    approved_plan = (replace(_FIRST, timeout_seconds=120), original[1])
    keys = ("fixed", "second")
    tester.side_effect = _reply(developer_project, "blocked", keys)
    blocked = lifecycle._advance(event=Verify(candidate, original, _SCOPE))
    assert blocked.state and blocked.state.test and blocked.state.reason == "timeout"
    previous = blocked.state.test
    timed_out = PilotTestResult(
        check_id="fixed", outcome="unverified", reason="timeout", timeout_seconds=60
    )
    assert previous.state == "blocked" and previous.results == (timed_out, _PASSED)
    permission = PilotTestRetry(
        blocked_call_id=previous.run.call_id, execution_stopped=True, recovery_verified=True
    )
    # 留在已执行、尚未签收的同一调用上，逐次只改时限输入，最后提交真实值。
    tester.side_effect = _reply(developer_project, None, keys)
    pending = lifecycle._advance(event=Verify(candidate, approved_plan, _SCOPE, permission))
    assert pending.state and pending.state.test and pending.state.test.state == "started"
    active = pending.state.test
    run = active.run
    assert run.call_id != previous.run.call_id and pending.state.retry_of == previous.run.call_id
    passed = PilotTestResult(check_id="fixed", outcome="passed", timeout_seconds=120)
    assert pending.state.progress == (passed, _PASSED) and active.results is None
    archive = read_pilot_test_retry(run)
    assert archive and archive[0] == previous
    with read_task_store() as db:
        assert db is not None
        budgets = dict(
            db.execute(
                "SELECT call_id,budget FROM pilot_test_progress WHERE task_id=?", (run.task_id,)
            )
        )
        assert budgets == {
            previous.run.call_id: mailbox._retry_budget_digest(original),
            run.call_id: mailbox._retry_budget_digest(approved_plan),
        }
        assert budgets[run.call_id] == archive[1] != budgets[previous.run.call_id]
        # 用真实绑定分别核对各项。让对照材料中进度和回执一致，隔离预算检查本身。
        for first_seconds, second_seconds in ((90, 90), (180, 90), (120, 120), (120, None)):
            altered = (
                passed.model_copy(update={"timeout_seconds": first_seconds}),
                _PASSED.model_copy(update={"timeout_seconds": second_seconds}),
            )
            with pytest.raises(TaskConflictError, match="逐项时限与绑定的检查预算不符"):
                mailbox.verify_result_budget(db, run, altered, (archive[1], altered))
            with pytest.raises(ValueError, match="持久化逐项证据不符"):
                retry._record(run, altered, "passed")
            assert entry.find_pilot_tester_run(task_id=run.task_id) == active
        # 历史目标另列待查。两份材料均删去乙时限，不能从甲的 120 秒推出整份合规。
        missing = _PASSED.model_copy(update={"timeout_seconds": None})
        for source, first in ((previous.run, timed_out), (run, passed)):
            incomplete = (first, missing)
            with pytest.raises(TaskConflictError, match="逐项时限与绑定的检查预算不符"):
                mailbox.verify_result_budget(
                    db, source, incomplete, (budgets[source.call_id], incomplete)
                )

    retry._record(run, (passed, _PASSED), "passed")
    saved = lifecycle._query()
    assert saved.state and saved.state.test and saved.phase == "review"
    assert saved.state.test.run == run and saved.state.test.state == "passed"
    assert saved.state.test.results == saved.state.progress == (passed, _PASSED)
    mailbox.verify_pilot_check_plan(run, approved_plan)
    for seconds in (90, 180):
        with pytest.raises(TaskConflictError, match="须保留原检查预算"):
            mailbox.verify_pilot_check_plan(
                run, (replace(_FIRST, timeout_seconds=seconds), original[1])
            )
    assert read_pilot_test_retry(run) == archive and lifecycle._query() == saved
    assert check.call_args_list == [
        call(developer_project, list(item.targets)) for item in (_FIRST, _SECOND, _FIRST)
    ]
    assert probe.call_count == tester.call_count == 2
    reviewer.assert_not_called()
