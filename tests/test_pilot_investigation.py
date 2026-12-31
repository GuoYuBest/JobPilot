"""原生和直连返修共用每轮逐项排查，沿用隔离的任务库、Git 和模拟角色。"""

import json
from collections.abc import Callable, Mapping
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_pilot_developer as dev
import test_pilot_lifecycle as lifecycle
from test_pilot_developer import developer_project as developer_project
from test_pilot_graph import _call
from test_pilot_graph import roles as roles
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developing as developing
from test_pilot_lifecycle import pilot as pilot
from test_pilot_repair import _REPAIR, _audit_report, _encode_batch
from test_pilot_workflow import _SCOPE, _TARGET, _fake_tester

from workbench.agents.pilot_investigation import PilotInvestigation, PilotInvestigationItem
from workbench.agents.pilot_tester import PilotTestResult
from workbench.workflow import entry, pilot_quality, pilot_test_checks, pilot_workflow
from workbench.workflow import pilot_quality_bridge as bridge
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_investigation import (
    PilotInvestigationReceipt,
    find_pilot_investigations,
    matches_pilot_investigation,
)
from workbench.workflow.pilot_lifecycle import Development, Repair, Submit, Verify
from workbench.workflow.pilot_quality import PilotDefect
from workbench.workflow.pilot_review import (
    PilotReviewRun,
    claim_pilot_review,
    record_pilot_review_returned,
    record_pilot_review_started,
)
from workbench.workflow.pilot_test_checks import PilotApprovedCheck
from workbench.workflow.pilot_tester import PilotTesterRun
from workbench.workflow.task_store import TaskConflictError, read_task_store

_ITEM = PilotInvestigationItem(
    defect_id="fixed",
    scope="文档更新入口、卸载和安装示例",
    evidence="模拟比对所有配置示例与默认值",
    outcome="none_found",
    action="其余示例均提供默认值，未发现同类问题",
    verification="重跑原断言和相邻示例检查，均通过",
)
_EARLY_CHECKS = (
    lifecycle._behavior_check(_TARGET + "::test_first", before_tester_claim=True),
    PilotApprovedCheck("other", "pytest", (_TARGET + "::test_second",), before_tester_claim=True),
)
_FRONTEND_CHECKS = (
    lifecycle._behavior_check(
        "workbench/monitor/frontend/src/example.test.ts", operation="frontend_tests"
    ),
    PilotApprovedCheck("types", "frontend_types"),
    PilotApprovedCheck("build", "frontend_build"),
)


def _report(previous: str, *ids: str) -> PilotInvestigation:
    return PilotInvestigation(
        developer_call_id=previous,
        items=tuple(_ITEM.model_copy(update={"defect_id": key}) for key in ids),
    )


def test_investigation_rejects_empty_duplicate_and_forged_items() -> None:
    invalid_items: tuple[Mapping[str, object], ...] = (
        *({field: "  "} for field in _ITEM.model_fields_set),
        {"defect_id": "bad id"},
        {"evidence": "两行\n说明"},
        {"scope": "字" * 257},
        {"action": False},
        {"outcome": "skipped"},
        {"extra": "无授权字段"},
    )
    for invalid in invalid_items:
        with pytest.raises(ValueError):
            PilotInvestigation.model_validate(
                {"developer_call_id": dev._OTHER, "items": ({**_ITEM.model_dump(), **invalid},)}
            )
    for ids in ((), ("a", "a"), tuple(f"check{i}" for i in range(33))):
        with pytest.raises(ValueError):
            _report(dev._OTHER, *ids)
    assert len(_report(dev._OTHER, *(f"check{i}" for i in range(32))).items) == 32


def test_direct_investigations_bind_each_round_and_exclude_text(
    developing: Development, developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = lifecycle._submit(developing)
    assert find_pilot_investigations(task_id=first.task_id) == ()
    current = first
    tester = _fake_tester(monkeypatch, developer_project, fails=True)
    receipts: list[tuple[str, str, PilotInvestigation]] = []
    for number in (1, 2):
        failure = lifecycle._advance(event=Verify(current, lifecycle._CHECKS, _SCOPE))
        assert failure.failed_checks == ("fixed",)
        returned = lifecycle._advance(event=Repair(current, True))
        (developer_project / dev._PATH).write_text(f"revision {number}", encoding="utf-8")
        event = Submit(developing, True, current)
        receipt = _report(current.call_id, "fixed")
        forged = receipt.model_copy(update={"items": (_ITEM.model_copy(update={"scope": " "}),)})
        stale = _report(first.call_id if receipts else dev._TASK_ID, "fixed")
        for bad in (None, _report(current.call_id, "other"), forged, stale):
            with pytest.raises((ValueError, TaskConflictError)):
                lifecycle._advance(event=replace(event, investigation=bad))
            assert lifecycle._query() == returned
        updated = lifecycle._advance(event=replace(event, investigation=receipt))
        assert updated.run and updated.state and updated.state.candidate_tree
        assert updated.state.repair_round == number
        current = updated.run
        receipts.append((current.call_id, updated.state.candidate_tree, receipt))
    assert tester.call_count == 2
    history = find_pilot_investigations(task_id=first.task_id)
    assert [item.call_id for item in history] == [row[0] for row in receipts]
    assert find_pilot_investigations(task_id=first.task_id, tree="0" * 40) == ()
    for call_id, tree, receipt in receipts:
        assert matches_pilot_investigation(
            task_id=first.task_id, call_id=call_id, tree=tree, investigation=receipt
        )
        altered = _ITEM.model_copy(update={"action": "另一项处置"})
        assert not matches_pilot_investigation(
            task_id=first.task_id,
            call_id=call_id,
            tree=tree,
            investigation=receipt.model_copy(update={"items": (altered,)}),
        )
        assert not matches_pilot_investigation(
            task_id=first.task_id, call_id=call_id, tree="0" * 40, investigation=receipt
        )
    call_id, tree, receipt = receipts[0]
    with monkeypatch.context() as other:
        other.setenv("CODEX_THREAD_ID", dev._TASK_ID)
        with pytest.raises(PermissionError):
            find_pilot_investigations(task_id=first.task_id)
        with pytest.raises(PermissionError):
            matches_pilot_investigation(
                task_id=first.task_id, call_id=call_id, tree=tree, investigation=receipt
            )
    with read_task_store() as db:
        assert db is not None
        assert db.execute("SELECT count(*) FROM pilot_investigations").fetchone() == (2,)
        assert _ITEM.evidence not in "\n".join(db.iterdump())
    assert _ITEM.evidence not in (developer_project.parent / "llm.jsonl").read_text("utf-8")


@pytest.mark.parametrize("approved", [_EARLY_CHECKS], indirect=True)
def test_direct_preflight_requires_all_failed_ids_without_consuming_round(
    developing: Development, developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = lifecycle._submit(developing)
    monkeypatch.setattr(
        pilot_quality,
        "_execute_check",
        lambda root, check: PilotTestResult(check_id=check.check_id, outcome="failed"),
    )
    failure = lifecycle._advance(event=Verify(current, _EARLY_CHECKS, _SCOPE))
    assert failure.failed_checks == ("fixed", "other")
    (developer_project / dev._PATH).write_text("both revised", encoding="utf-8")
    for ids in (("fixed",), ("fixed", "wrong"), ("fixed", "other", "extra")):
        with pytest.raises(ValueError, match="同类排查"):
            lifecycle._advance(event=lifecycle._revision(developing, current, *ids))
        assert lifecycle._query().failed_checks == failure.failed_checks
    accepted = lifecycle._advance(event=lifecycle._revision(developing, current, "other", "fixed"))
    assert accepted.state and accepted.state.repair_round == 0


def _mailbox_report(mailbox: str, test: PilotTesterRun) -> str:
    results = []
    for key in test.check_ids:
        with redirect_stdout(StringIO()) as output:
            assert pilot_test_checks.main((mailbox, key)) == 0
        outcome = output.getvalue().strip()
        assert outcome in ("passed", "failed")
        results.append({"check_id": key, "outcome": outcome})
    status = "failed" if any(r["outcome"] == "failed" for r in results) else "passed"
    return dev._test_report(test, status=status, results=results)


def _test_native(run: PilotDeveloperRun, *, fails: bool) -> PilotTesterRun:
    checks = _FRONTEND_CHECKS
    test = entry.claim_pilot_tester(
        developer_run=run,
        check_ids=tuple(c.check_id for c in checks),
        checks=checks,
        authorized=True,
        role_available=True,
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            pilot_test_checks,
            "_check_outcome",
            lambda root, check: "failed" if fails and check.check_id != "build" else "passed",
        )
        with pilot_test_checks.open_pilot_test_checks(
            test, checks, sandbox_mailbox=True
        ) as session:
            entry.record_pilot_tester_stage(run=test, status="started")
            session.activate()
            report = _mailbox_report(session.name, test)
    assert entry.find_pilot_test_progress(task_id=run.task_id, run=test) == session.verified_results
    entry.record_pilot_tester_stage(
        run=test,
        status="failed" if fails else "passed",
        execution_stopped=True,
        report_origin_verified=True,
        verified_results=session.verified_results,
        report=report,
    )
    return test


def _ready(run: PilotDeveloperRun, investigation: PilotInvestigation | None) -> None:
    entry.record_pilot_developer_stage(
        run=run,
        status="ready",
        execution_stopped=True,
        report=dev._receipt(
            run, investigation=investigation.model_dump() if investigation else None
        ),
    )


@pytest.fixture
def native_ready(
    approved: Development, developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> PilotDeveloperRun:
    first = entry.claim_pilot_developer(
        decision=approved.decision,
        manager_report=approved.manager_report,
        authorized=True,
        role_available=True,
        allowed_paths=approved.handoff.allowed_paths,
        handoff=approved.handoff,
    )
    entry.record_pilot_developer_stage(run=first, status="started")
    path = developer_project / dev._PATH
    path.write_text("first", encoding="utf-8")
    decision = _REPAIR.model_copy(update={"task_id": first.task_id})
    monkeypatch.setattr(entry, "_invoke_pilot", Mock(return_value=decision))
    with pytest.raises(ValueError, match="首次开发"):
        _ready(first, _report(first.call_id, "fixed"))
    _ready(first, None)
    return first


@pytest.mark.parametrize("approved", [_FRONTEND_CHECKS], indirect=True)
def test_native_bridges_require_all_checks_then_same_file_audit_batch(
    native_ready: PilotDeveloperRun, developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = native_ready
    path = developer_project / dev._PATH
    test = _test_native(first, fails=True)
    entry.review_pilot_test_failure(
        test_run=test, diagnosis="示例及类型遗漏", authorized=True, execution_stopped=True
    )
    repair = entry.claim_pilot_repair(test_run=test, authorized=True, role_available=True)
    output = StringIO()
    host = bridge._Host(StringIO(), output)
    monkeypatch.setattr(host, "receipt", Mock(return_value="模拟元数据"))
    host.repair(repair, PilotDefect("fixed", dev._PATH, "示例遗漏"), lambda: None)
    request = json.loads(output.getvalue())["investigation_required"]
    assert request["developer_call_id"] == first.call_id
    assert request["defect_ids"] == ["fixed", "types"]
    entry.record_pilot_developer_stage(run=repair, status="started")
    path.write_text("second", encoding="utf-8")
    for invalid in (
        None,
        _report(first.call_id, "fixed"),
        _report(first.call_id, "fixed", "build"),
    ):
        with pytest.raises(ValueError, match="同类排查"):
            _ready(repair, invalid)
    checks = _report(first.call_id, "fixed", "types")
    unsafe = _ITEM.model_copy(update={"evidence": "api_key=fictional_test_only"})
    with pytest.raises(ValueError, match="脱敏"):
        _ready(repair, checks.model_copy(update={"items": (unsafe, checks.items[1])}))
    _ready(repair, checks)
    passed = _test_native(repair, fails=False)
    review, _ = claim_pilot_review(passed)
    record_pilot_review_started(review.run)
    summary = _encode_batch((dev._PATH, "开头示例有误"), (dev._PATH, "结尾说明缺失"))
    report = _audit_report(review.run, status="defects", summary=summary)
    defects = record_pilot_review_returned(review.run, report).defect
    assert defects
    entry.review_pilot_audit_defect(
        test_run=passed, review_run=review.run, authorized=True, execution_stopped=True
    )
    last = entry.claim_pilot_repair(test_run=passed, authorized=True, role_available=True)
    native = Mock(return_value="模拟元数据")
    monkeypatch.setattr(bridge, "run_pilot_native_role", native)
    bridge._run_native_repair(last, defects, lambda: None)
    message = json.loads(native.call_args.kwargs["message"].splitlines()[-1])
    assert message["defects"] == json.loads(summary)
    assert message["investigation_required"]["defect_ids"] == ["D1", "D2"]
    assert message["investigation_required"]["developer_call_id"] == repair.call_id
    entry.record_pilot_developer_stage(run=last, status="started")
    path.write_text("third", encoding="utf-8")
    with pytest.raises(TaskConflictError, match="原失败"):
        _ready(last, checks)
    with pytest.raises(ValueError, match="同类排查"):
        _ready(last, _report(repair.call_id, "D1"))
    findings = PilotInvestigation(
        developer_call_id=repair.call_id,
        items=(
            _ITEM.model_copy(
                update={"defect_id": "D1", "outcome": "fixed", "action": "同步修复安装示例"}
            ),
            _ITEM.model_copy(
                update={
                    "defect_id": "D2",
                    "outcome": "reported",
                    "action": "已报告未授权模块的同类问题",
                }
            ),
        ),
    )
    _ready(last, findings)
    retest = _test_native(last, fails=False)
    assert len(entry.find_pilot_repair_history(task_id=first.task_id)) == 2
    history = find_pilot_investigations(task_id=first.task_id)
    assert [(item.defect_id, item.outcome) for item in history] == [
        ("fixed", "none_found"),
        ("types", "none_found"),
        ("D1", "fixed"),
        ("D2", "reported"),
    ]
    assert _ITEM.evidence not in repr(history)
    assert (
        find_pilot_investigations(
            task_id=first.task_id, call_id=last.call_id, tree=retest.candidate_tree
        )
        == history[2:]
    )
    assert (
        find_pilot_investigations(
            task_id=first.task_id, call_id=last.call_id, tree=passed.candidate_tree
        )
        == ()
    )
    for run, accepted, receipt in ((repair, passed, checks), (last, retest, findings)):
        assert matches_pilot_investigation(
            task_id=first.task_id,
            call_id=run.call_id,
            tree=accepted.candidate_tree,
            investigation=receipt,
        )


@pytest.mark.parametrize("cli", [False, True])
def test_native_workflow_hands_only_signed_investigations_to_original_host(
    native_ready: PilotDeveloperRun,
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    cli: bool,
) -> None:
    task = native_ready.task_id
    outcomes = iter(("failed", "passed", "passed"))
    tests: list[PilotTesterRun] = []
    repairs: list[PilotDeveloperRun] = []
    findings: list[PilotInvestigation] = []

    def execute(
        task_id: str,
        *,
        run: PilotDeveloperRun | PilotTesterRun,
        message: str,
        on_started: Callable[[], None],
        **_: object,
    ) -> str:
        assert task_id == task
        on_started()
        if isinstance(run, PilotTesterRun):
            tests.append(run)
            (mailbox,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
            assert mailbox.name in message
            return _mailbox_report(mailbox.name, run)
        repairs.append(run)
        request = json.loads(message.splitlines()[-1])["investigation_required"]
        assert request["developer_call_id"] == tests[-1].developer_call_id
        report = _report(request["developer_call_id"], *request["defect_ids"])
        if len(repairs) == 3:
            # 即使受阻角色回了结构完整的排查原件，也不能作为已签收材料交还。
            return dev._receipt(run, status="blocked", investigation=report.model_dump())
        findings.append(report)
        (developer_project / dev._PATH).write_text(f"repair {len(repairs)}", encoding="utf-8")
        return dev._receipt(run, investigation=report.model_dump())

    def review(
        task_id: str, *, run: PilotReviewRun, on_started: Callable[[], None], **_: object
    ) -> str:
        assert task_id == task and run.test_call_id == tests[-1].call_id
        on_started()
        if len(tests) == 3 and not cli:
            return _audit_report(run, status="passed", summary="核对通过")
        issues = _encode_batch((dev._PATH, "开头示例有误"), (dev._PATH, "结尾说明缺失"))
        return _audit_report(run, status="defects", summary=issues)

    monkeypatch.setattr(pilot_test_checks, "_check_outcome", lambda *_: next(outcomes))
    monkeypatch.setattr(bridge, "run_pilot_native_role", execute)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", review)
    diagnose = Mock(return_value=PilotDefect("fixed", dev._PATH, "示例遗漏"))
    request = bridge._WorkflowStart(
        developer_run=native_ready,
        checks=lifecycle._CHECKS,
        review_scope=_SCOPE,
        authorized=True,
        tester_available=True,
        developer_available=True,
    )
    if cli:
        monkeypatch.setattr(bridge._Host, "diagnose", diagnose)
        checks = request.model_dump(mode="json")["checks"]
        event = _call(native_ready, checks=checks)
        assert event["status"] == "blocked"
        assert "模拟回执原文" not in str(event)
        originals = tuple(
            PilotInvestigationReceipt.model_validate_json(json.dumps(item))
            for item in event["investigations"]
        )
        assert "investigations" not in _call(native_ready, checks=checks)
    else:
        result = bridge.run_native_workflow(request, diagnose)
        assert result.status == "review_passed" and _ITEM.evidence not in repr(result)
        originals = result.investigations
        assert not bridge.run_native_workflow(request, diagnose).investigations
    diagnose.assert_called_once()
    assert len(tests) == 3 and len(repairs) == (3 if cli else 2)
    assert len(originals) == 2
    for item, repair, retest, original in zip(
        originals, repairs[:2], tests[1:], findings, strict=True
    ):
        assert item.task_id == task and item.call_id == repair.call_id
        assert item.candidate_tree == retest.candidate_tree and item.investigation == original
        assert matches_pilot_investigation(
            task_id=task,
            call_id=item.call_id,
            tree=item.candidate_tree,
            investigation=item.investigation,
        )
    assert not matches_pilot_investigation(
        task_id=task,
        call_id=originals[0].call_id,
        tree=originals[0].candidate_tree,
        investigation=originals[1].investigation,
    )
    with read_task_store() as db:
        assert db is not None and _ITEM.evidence not in "\n".join(db.iterdump())
    assert _ITEM.evidence not in (developer_project.parent / "llm.jsonl").read_text("utf-8")
