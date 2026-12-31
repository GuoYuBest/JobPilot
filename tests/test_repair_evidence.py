"""S4.1 同一隔离任务以真实归档和虚构角色，核对失败、修订两端的证据。"""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import test_pilot_developer as dev
import test_pilot_investigation as investigation
import test_pilot_lifecycle as lifecycle
from test_pilot_developer import developer_project as developer_project
from test_pilot_graph import roles as roles
from test_pilot_investigation import native_ready as native_ready
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developing as developing
from test_pilot_lifecycle import pilot as pilot
from test_pilot_repair import _audit_report, _encode_batch
from test_pilot_workflow import _SCOPE, _TARGET

from workbench.agents.pilot_investigation import PilotInvestigation
from workbench.agents.pilot_tester import PilotTestResult
from workbench.workflow import entry, pilot_quality, pilot_test_checks, repair_evidence, task_store
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_investigation import confirmed_pilot_investigation
from workbench.workflow.pilot_lifecycle import Development, Repair, Submit, Verify
from workbench.workflow.pilot_review import (
    PilotReviewRun,
    PilotReviewSnapshot,
    claim_pilot_review,
    record_pilot_review_returned,
    record_pilot_review_started,
)
from workbench.workflow.pilot_submissions import has_recorded_submission
from workbench.workflow.pilot_tester import PilotTesterRun, PilotTesterSnapshot
from workbench.workflow.repair_evidence import (
    RepairContrast,
    RepairFinding,
    Retest,
    compare_repairs,
)
from workbench.workflow.task_store import lock_task_store

_CHECKS = (
    lifecycle._behavior_check(_TARGET + "::test_initial"),
    lifecycle._behavior_check(_TARGET + "::test_default", check_id="D1"),
)
_PREFLIGHT_CHECKS = (replace(_CHECKS[0], before_tester_claim=True), _CHECKS[1])


def _finding(
    test: PilotTesterSnapshot,
    review: PilotReviewSnapshot | None,
    revision: PilotDeveloperRun,
    original: PilotInvestigation,
    key: str,
) -> RepairFinding:
    return RepairFinding(
        test=test,
        review=review,
        receipt=confirmed_pilot_investigation(revision.task_id, revision.call_id, original),
        defect_id=key,
        trigger="乙无时限",
        consumer="恢复读取预算",
        commitment="缺时限待核实",
        decision="缺省采用甲的时限",
        correction="逐项核实预算",
        evidence=f"原记录 {test.run.call_id} 的 {key} 缺省值",
    )


def _contrast(first: RepairFinding, second: RepairFinding) -> RepairContrast:
    return RepairContrast(
        earlier=first,
        later=second,
        alternative="仅展示时补值",
        counterexample="不渲染，直接取存储及恢复结果",
        observation="修正共同默认值后，存储与恢复均保留乙待查，完整预算不变",
        coverage="common",
    )


def _check_comparisons(first: RepairFinding, second: RepairFinding, third: RepairFinding) -> None:
    proof = _contrast(first, third)
    assert compare_repairs(first, third).relation == "related"
    assert compare_repairs(first, third, contrast=proof).course == "unknown"
    assert compare_repairs(third, first, contrast=proof).relation == "insufficient"
    assert compare_repairs(first, first, contrast=proof).relation == "insufficient"
    assert compare_repairs(first, second, contrast=proof).relation == "insufficient"
    restored = Retest(
        original=first,
        test=second.test,
        check_id="D1",
        trigger=first.trigger,
        evidence="首个修订版本的乙缺省检查实际为待查",
    )
    result = compare_repairs(first, third, contrast=proof, retest=restored)
    assert result.relation == "same" and result.course == "recurrent"
    assert result.earlier == first and result.later == third
    assert result.retest == restored and result.contrast == proof
    for wrong in (
        {"check_id": "fixed"},
        {"trigger": "甲无时限"},
        {"test": third.test},
        {"original": third},
        {"evidence": first.evidence},
    ):
        assert (
            compare_repairs(
                first, third, contrast=proof, retest=restored.model_copy(update=wrong)
            ).course
            == "unknown"
        )
    # 两版均未修好的另一条反例，与已复验通过的 D1 分列。
    missing = first.model_copy(update={"defect_id": "fixed", "trigger": "甲无时限"})
    again = second.model_copy(update={"trigger": "甲无时限"})
    persistent = compare_repairs(
        missing,
        again,
        contrast=_contrast(missing, again),
        retest=restored.model_copy(
            update={
                "original": missing,
                "check_id": "fixed",
                "trigger": "甲无时限",
                "evidence": "复验仍误填默认值",
            }
        ),
    )
    assert persistent.course == "persistent"
    assert (
        compare_repairs(first, again, contrast=_contrast(first, again), retest=restored).course
        == "unknown"
    )

    # 异模块、共同的默认值修正。同文件中的版本选择错误则单独处理。
    other = third.model_copy(update={"consumer": "其他模块写入预算"})
    same = compare_repairs(first, other, contrast=_contrast(first, other), retest=restored)
    assert same.relation == "same" and same.course == "unknown"
    for field in ("trigger", "consumer", "decision", "correction", "commitment", "evidence"):
        changed = third.model_copy(update={field: "版本回查"})
        assert compare_repairs(first, changed, contrast=proof).relation == "insufficient"
        earlier = first.model_copy(update={field: "版本回查"})
        assert compare_repairs(earlier, third, contrast=proof).relation == "insufficient"
        if field in ("decision", "correction", "commitment"):
            assert (
                compare_repairs(first, changed, contrast=_contrast(first, changed)).relation
                == "related"
            )
    switched = first.model_copy(update={"consumer": other.consumer})
    assert (
        compare_repairs(
            switched, other, contrast=_contrast(switched, other), retest=restored
        ).course
        == "unknown"
    )
    different = third.model_copy(
        update={
            "trigger": "重开旧版",
            "decision": "只按最后一条记录查找",
            "correction": "绑定调用号和版本",
        }
    )
    separate = _contrast(first, different).model_copy(
        update={
            "alternative": "均由默认值引起",
            "counterexample": "同文件中使用完整预算，重开旧版",
            "observation": "修正默认值仍读错版本，绑定版本后恢复正确",
            "coverage": "separate",
        }
    )
    assert compare_repairs(first, different, contrast=separate).relation == "different"


def _check_rejections(first: RepairFinding, last: RepairFinding) -> None:
    receipt = last.receipt
    assert receipt and first.receipt
    replaced = receipt.investigation.items[0].model_copy(update={"action": "另一种措施"})
    edited = receipt.investigation.model_copy(update={"items": (replaced,)})
    for update in (
        {"receipt": None},
        {"receipt": first.receipt},
        {"test": first.test},
        {"receipt": receipt.model_copy(update={"candidate_tree": first.receipt.candidate_tree})},
        {"receipt": receipt.model_copy(update={"task_id": dev._TASK_ID})},
        {"receipt": receipt.model_copy(update={"investigation": edited})},
    ):
        changed = last.model_copy(update=update)
        assert (
            compare_repairs(first, changed, contrast=_contrast(first, changed)).relation
            == "insufficient"
        )
    # 即使同时出示与破坏后归档一致的凭据，也不能把等长错编号当完整结果。
    with lock_task_store() as db:
        original = last.test
        assert original.results
        for key in ("other", "D1"):
            broken = original.model_copy(
                update={
                    "results": (
                        original.results[0].model_copy(update={"check_id": key}),
                        original.results[1],
                    )
                }
            )
            db.execute("SAVEPOINT altered")
            assert (
                db.execute(
                    "UPDATE pilot_codex_candidates SET returned=? WHERE call_id=?",
                    (broken.model_dump_json(), original.run.developer_call_id),
                ).rowcount
                == 1
            )
            changed = last.model_copy(update={"test": broken})
            assert (
                compare_repairs(first, changed, contrast=_contrast(first, changed)).relation
                == "insufficient"
            )
            db.execute("ROLLBACK TO altered")
            db.execute("RELEASE altered")


def _check_concurrent_commit(first: RepairFinding, last: RepairFinding, sql: str) -> None:
    """外层读到归属后，另一连接提交变更。当前核对仍读原快照，下次必须读到变更。"""
    assert task_store._connection is None and last.receipt
    proof = _contrast(first, last)
    path = task_store._get_task_path()
    assert compare_repairs(first, last, contrast=proof).relation == "same"
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        revision = last.receipt.call_id

        def commit_after_read(db: sqlite3.Connection, task_id: str, owner: str) -> bool:
            assert has_recorded_submission(db, task_id, owner) and db.in_transaction
            assert writer.execute(sql, (revision,)).rowcount == 1
            assert not writer.in_transaction and not db.total_changes
            return True

        with patch.object(
            repair_evidence, "has_recorded_submission", side_effect=commit_after_read
        ) as observed:
            during = compare_repairs(first, last, contrast=proof)
            observed.assert_called_once()
        after = compare_repairs(first, last, contrast=proof)
        assert (during.relation, after.relation) == ("same", "insufficient")


@pytest.mark.parametrize("approved", [_PREFLIGHT_CHECKS], indirect=True)
def test_direct_repair_history(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, tester, reviewer = roles
    current = lifecycle._submit(developing)
    checks = _PREFLIGHT_CHECKS
    # 首版仅前置失败，下一版正式退回。被修订总次数不能作为正式返修轮数。
    initial = Mock(
        side_effect=[PilotTestResult(check_id="fixed", outcome="failed")]
        + [PilotTestResult(check_id="fixed", outcome="passed")] * 3
    )
    monkeypatch.setattr(pilot_quality, "_execute_check", initial)
    blocked = lifecycle._advance(event=Verify(current, checks, _SCOPE))
    assert blocked.failed_checks == ("fixed",) and blocked.state and not blocked.state.test
    tester.assert_not_called()
    (developer_project / dev._PATH).write_text("preflight revised", encoding="utf-8")
    ready = lifecycle._advance(event=lifecycle._revision(developing, current, "fixed"))
    assert ready.run and ready.state and ready.state.repair_round == 0
    current = ready.run
    outcomes = iter(("failed", "failed", "failed", "passed", "passed", "failed"))
    monkeypatch.setattr(pilot_test_checks, "_check_outcome", lambda *_: next(outcomes))

    def test(
        task_id: str, *, run: PilotTesterRun, on_started: Callable[[], None], **_: object
    ) -> str:
        assert task_id == current.task_id and run.check_ids == ("fixed", "D1")
        on_started()
        (box,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
        return investigation._mailbox_report(box.name, run)

    tester.side_effect = test
    findings = []
    for index, ids in enumerate((("D1", "fixed"), ("fixed",), ("D1",)), 1):
        failed = lifecycle._advance(event=Verify(current, checks, _SCOPE))
        assert failed.state and failed.state.test and set(failed.failed_checks) == set(ids)
        assert lifecycle._advance(event=Repair(current, True)).phase == "revising"
        (developer_project / dev._PATH).write_text(f"revision {index}", encoding="utf-8")
        # 倒序提交第一轮所有条目，按原缺陷编号而非位置匹配。
        report = investigation._report(current.call_id, *ids)
        updated = lifecycle._advance(event=Submit(developing, True, current, investigation=report))
        assert updated.run and updated.state and updated.state.repair_round == index
        current = updated.run
        findings.append(_finding(failed.state.test, None, current, report, ids[0]))
    before = lifecycle._query()
    with lock_task_store() as db:
        count = db.total_changes
        _check_comparisons(*findings)
        assert db.total_changes == count
    _check_rejections(findings[0], findings[2])
    with monkeypatch.context() as other:
        other.setenv("CODEX_THREAD_ID", dev._TASK_ID)
        with pytest.raises(PermissionError):
            compare_repairs(findings[0], findings[2])
    assert lifecycle._query() == before and tester.call_count == 3 and initial.call_count == 4
    reviewer.assert_not_called()
    _check_concurrent_commit(
        findings[0],
        findings[2],
        "UPDATE pilot_investigations SET digest=zeroblob(32) WHERE call_id=? AND defect_id='D1'",
    )


@pytest.mark.parametrize("approved", [investigation._FRONTEND_CHECKS], indirect=True)
def test_native_two_audits_remain_distinct(
    developer_project: Path,
    native_ready: PilotDeveloperRun,
) -> None:
    current = native_ready
    records: list[RepairFinding] = []
    for n in range(1, 4):
        passed = investigation._test_native(current, fails=False)
        test = entry.find_pilot_tester_run(task_id=current.task_id)
        assert test and test.run == passed
        review, _ = claim_pilot_review(passed)
        record_pilot_review_started(review.run)
        summary = _encode_batch((dev._PATH, f"第{n}版预算默认值"), (dev._PATH, "展示遗漏"))
        signed = record_pilot_review_returned(
            review.run, _audit_report(review.run, status="defects", summary=summary)
        )
        entry.review_pilot_audit_defect(
            test_run=passed, review_run=review.run, authorized=True, execution_stopped=True
        )
        revision = entry.claim_pilot_repair(test_run=passed, authorized=True, role_available=True)
        entry.record_pilot_developer_stage(run=revision, status="started")
        (developer_project / dev._PATH).write_text(f"review {n}", encoding="utf-8")
        original = investigation._report(current.call_id, "D2", "D1")
        investigation._ready(revision, original)
        current = revision
        records.append(_finding(test, signed, current, original, "D1"))
    first, middle, last = records
    proof = _contrast(first, last)
    # 首尾同名且原审查均未通过。中间其他检查成功不是该缺陷已修复的证据。
    unrelated = Retest(
        original=first,
        test=middle.test,
        check_id="fixed",
        trigger=first.trigger,
        evidence="非目标断言成功",
    )
    result = compare_repairs(first, last, contrast=proof, retest=unrelated)
    assert result.relation == "same" and result.course == "unknown"
    assert result.earlier.receipt and result.later.receipt
    assert (
        result.earlier.receipt.investigation.developer_call_id
        != result.later.receipt.investigation.developer_call_id
    )
    assert [item.defect_id for item in result.later.receipt.investigation.items] == ["D2", "D1"]
    for change in ({"review": None}, {"review": middle.review}, {"defect_id": "D3"}):
        changed = last.model_copy(update=change)
        assert (
            compare_repairs(first, changed, contrast=_contrast(first, changed)).relation
            == "insufficient"
        )
    with lock_task_store() as db:
        assert last.receipt
        db.execute("SAVEPOINT unresolved")
        assert (
            db.execute(
                "UPDATE pilot_repair_runs SET ready_candidate_tree=NULL WHERE repair_call_id=?",
                (last.receipt.call_id,),
            ).rowcount
            == 1
        )
        assert compare_repairs(first, last, contrast=proof).relation == "insufficient"
        db.execute("ROLLBACK TO unresolved")
        db.execute("RELEASE unresolved")
        assert compare_repairs(first, last, contrast=proof).relation == "same"
    _check_concurrent_commit(
        first, last, "UPDATE pilot_repair_runs SET audit_call_id=NULL WHERE repair_call_id=?"
    )


def _check_mixed_repair(
    first: RepairFinding, middle: RepairFinding, last: RepairFinding, *, native: bool
) -> None:
    assert not first.review and not last.review
    assert middle.review and middle.review.state == "defects" and middle.defect_id == "D1"
    assert middle.test.state == "passed" and middle.test.results
    assert all(item.outcome == "passed" for item in middle.test.results)
    proof = _contrast(first, last)
    restored = Retest(
        original=first,
        test=middle.test,
        check_id=first.defect_id,
        trigger=first.trigger,
        evidence="首轮修订后同一乙缺省断言通过，审查另报展示遗漏",
    )
    result = compare_repairs(first, last, contrast=proof, retest=restored)
    assert (result.relation, result.course) == ("same", "recurrent")
    assert result.retest == restored
    assert compare_repairs(first, last, contrast=proof).course == "unknown"
    wrong_tree = middle.test.run.model_copy(update={"candidate_tree": last.test.run.candidate_tree})
    for change in (
        {"trigger": "甲无时限"},
        {"check_id": "types" if native else "fixed"},
        {"test": middle.test.model_copy(update={"run": wrong_tree})},
        {"test": last.test},
        {"original": middle},
    ):
        assert (
            compare_repairs(
                first, last, contrast=proof, retest=restored.model_copy(update=change)
            ).course
            == "unknown"
        )
    # 直连的审查 D1 与同名独测 D1 均有原件。不能用下一版独测失败证明审查项持续未修。
    unrelated = restored.model_copy(update={"original": middle, "test": last.test})
    assert (
        compare_repairs(middle, last, contrast=_contrast(middle, last), retest=unrelated).course
        == "unknown"
    )
    assert middle.receipt and middle.receipt.call_id == last.test.run.developer_call_id
    assert middle.receipt.candidate_tree == last.test.run.candidate_tree
    alterations = [
        (
            "UPDATE pilot_audit_history SET developer_call_id=? WHERE call_id=?",
            (first.test.run.developer_call_id, middle.review.run.call_id),
        ),
    ]
    if native:
        alterations.extend(
            [
                (
                    "UPDATE pilot_repair_runs SET ready_candidate_tree=? WHERE repair_call_id=?",
                    (first.test.run.candidate_tree, middle.receipt.call_id),
                ),
                (
                    "UPDATE pilot_repair_runs SET repair_call_id=? WHERE repair_call_id=?",
                    (first.test.run.developer_call_id, middle.receipt.call_id),
                ),
            ]
        )
    with lock_task_store() as db:
        for sql, params in alterations:
            db.execute("SAVEPOINT mixed")
            assert db.execute(sql, params).rowcount == 1
            assert compare_repairs(first, last, contrast=proof, retest=restored).course == "unknown"
            db.execute("ROLLBACK TO mixed")
            db.execute("RELEASE mixed")
            assert (
                compare_repairs(first, last, contrast=proof, retest=restored).course == "recurrent"
            )


@pytest.mark.parametrize("approved", [_CHECKS], indirect=True)
def test_direct_mixed_repair(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, tester, reviewer = roles
    current = lifecycle._submit(developing)
    checks = _CHECKS
    outcomes = iter(("passed", "failed", "passed", "passed", "passed", "failed"))
    monkeypatch.setattr(pilot_test_checks, "_check_outcome", lambda *_: next(outcomes))

    def test(
        task_id: str, *, run: PilotTesterRun, on_started: Callable[[], None], **_: object
    ) -> str:
        assert task_id == current.task_id and run.check_ids == ("fixed", "D1")
        on_started()
        (box,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
        return investigation._mailbox_report(box.name, run)

    def review(
        task_id: str, *, run: PilotReviewRun, on_started: Callable[[], None], **_: object
    ) -> str:
        assert task_id == current.task_id
        on_started()
        return _audit_report(run, status="defects", summary=f"{dev._PATH} | 展示遗漏")

    tester.side_effect = test
    reviewer.side_effect = review
    records = []
    for n in range(1, 4):
        failed = lifecycle._advance(event=Verify(current, checks, _SCOPE))
        assert failed.phase == "repair" and failed.state and failed.state.test
        assert (failed.state.review is not None) == (n == 2)
        assert lifecycle._advance(event=Repair(current, True)).phase == "revising"
        (developer_project / dev._PATH).write_text(f"mixed {n}", encoding="utf-8")
        report = investigation._report(current.call_id, "D1")
        updated = lifecycle._advance(event=Submit(developing, True, current, investigation=report))
        assert updated.run and updated.state and updated.state.repair_round == n
        current = updated.run
        records.append(_finding(failed.state.test, failed.state.review, current, report, "D1"))
    assert tester.call_count == 3 and reviewer.call_count == 1
    _check_mixed_repair(*records, native=False)


@pytest.mark.parametrize("approved", [investigation._FRONTEND_CHECKS], indirect=True)
def test_native_mixed_repair(
    developer_project: Path,
    native_ready: PilotDeveloperRun,
) -> None:
    current = native_ready
    records = []
    for n in range(1, 4):
        run = investigation._test_native(current, fails=n != 2)
        test = entry.find_pilot_tester_run(task_id=current.task_id)
        assert test and test.run == run
        if n == 2:
            review, _ = claim_pilot_review(run)
            record_pilot_review_started(review.run)
            signed = record_pilot_review_returned(
                review.run,
                _audit_report(review.run, status="defects", summary=f"{dev._PATH} | 展示遗漏"),
            )
            entry.review_pilot_audit_defect(
                test_run=run, review_run=review.run, authorized=True, execution_stopped=True
            )
            original = investigation._report(current.call_id, "D1")
            key = "D1"
        else:
            signed = None
            entry.review_pilot_test_failure(
                test_run=run, diagnosis="预算及类型遗漏", authorized=True, execution_stopped=True
            )
            original = investigation._report(current.call_id, "types", "fixed")
            key = "fixed"
        revision = entry.claim_pilot_repair(test_run=run, authorized=True, role_available=True)
        entry.record_pilot_developer_stage(run=revision, status="started")
        (developer_project / dev._PATH).write_text(f"mixed {n}", encoding="utf-8")
        investigation._ready(revision, original)
        current = revision
        records.append(_finding(test, signed, current, original, key))
    _check_mixed_repair(*records, native=True)
