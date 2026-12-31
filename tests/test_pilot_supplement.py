"""V2 隔离任务、候选和角色，在原图核对分流、认领、签收及交付。"""

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_pilot_developer as dev
import test_pilot_lifecycle as flow
from pydantic import TypeAdapter, ValidationError
from test_delivery_check import _executions
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developer_project as developer_project
from test_pilot_lifecycle import developing as developing
from test_pilot_lifecycle import pilot as pilot
from test_pilot_lifecycle import roles as roles
from test_pilot_pages import _evidence, _observations
from test_pilot_pages import two_items as two_items
from test_pilot_review_detail import _reply
from test_pilot_workflow import _SCOPE, _TARGET, _call

from workbench.monitor.backend.pilot_status import read_pilot_status
from workbench.tools.tool_scope import ToolError
from workbench.workflow import pilot_test_checks as mailbox
from workbench.workflow.delivery_check import verify_delivery
from workbench.workflow.pilot_acceptance import (
    AcceptanceCoverageError,
    acceptance_evidence,
    verify_review_coverage,
)
from workbench.workflow.pilot_lifecycle import Deliver, Development, Repair, Verify
from workbench.workflow.pilot_pages import record_page_evidence, review_page_context
from workbench.workflow.pilot_review import (
    PilotReviewRetry,
    PilotReviewRun,
    claim_pilot_review,
    find_pilot_review,
    record_pilot_review_returned,
    verify_review_before_delivery,
)
from workbench.workflow.pilot_state import PilotState
from workbench.workflow.pilot_supplement import (
    CheckSupplement,
    CoverageGap,
    CoverageReview,
    DeferredSuggestion,
    PageSupplement,
    PilotReviewSupplement,
    find_review_notes,
    record_review_note,
)
from workbench.workflow.pilot_tester import PilotTesterRun
from workbench.workflow.task_store import TaskConflictError, lock_task_store

_CHECK = CheckSupplement(
    source="check", criterion="A1", check_id="fixed", version="v1", reference="8" * 64
)


def _supplement(
    state: PilotState, *items: CheckSupplement | PageSupplement
) -> PilotReviewSupplement:
    assert state.review and state.test and state.check_manifest and state.budget_digest
    run = state.review.run
    return PilotReviewSupplement(
        task_id=run.task_id,
        developer_call_id=run.developer_call_id,
        test_call_id=run.test_call_id,
        candidate_tree=run.candidate_tree,
        blocked_call_id=run.call_id,
        reason="missing_runtime" if items else "missing_evidence",
        check_manifest=state.check_manifest,
        budget_digest=state.budget_digest,
        execution_stopped=True,
        originals_verified=True,
        authorized=True,
        verification_completed=True,
        items=items or (_CHECK,),
    )


def _blocked(verify: Verify, reviewer: Mock, summary: str) -> PilotState:
    reviewer.side_effect = _reply(summary)
    result = flow._advance(event=verify)
    assert result.phase == "review" and result.state and result.state.review
    assert result.state.review.state == "blocked"
    return result.state


def test_coverage_followup_cannot_repair_or_reuse_changed_tests(
    developing: Development, roles: tuple[Mock, Mock, Mock], developer_project: Path
) -> None:
    verify = Verify(flow._submit(developing), flow._CHECKS, _SCOPE)
    state = _blocked(verify, roles[2], "missing_test | A1")
    assert state.review and state.test
    audit = state.review.run
    gap = CoverageGap(criterion="A1", scenario="T1", action="change_both")
    note = CoverageReview(reference="1" * 64, gaps=(gap,))
    with pytest.raises(TaskConflictError):
        record_review_note(
            audit,
            note.model_copy(update={"gaps": (gap.model_copy(update={"scenario": "T2"}),)}),
            authorized=True,
        )
    record_review_note(audit, note, authorized=True)
    record_review_note(audit, note, authorized=True)
    assert find_review_notes(audit) == (note,) and state.repair_round == 0
    assert "按场景" in str(
        next(s.recovery for s in read_pilot_status() if s.request_id == flow._TASK)
    )
    with pytest.raises(TaskConflictError):
        flow._advance(event=Repair(verify.run, True))
    with pytest.raises(TaskConflictError):
        claim_pilot_review(state.test.run, retry=_supplement(state))
    changed = replace(flow._CHECKS[0], targets=(_TARGET, _TARGET + "::test_other"))
    with pytest.raises(TaskConflictError):
        flow._advance(event=replace(verify, checks=(changed,)))
    path = developer_project / _TARGET
    path.parent.mkdir(exist_ok=True)
    path.write_text("def test_other(): assert False", encoding="utf-8")
    with pytest.raises((TaskConflictError, ValueError)):
        flow._advance(event=verify)
    assert flow._query().state == state
    roles[1].assert_called_once()
    roles[2].assert_called_once()


def test_mixed_failure_and_missing_item_need_manual_check(
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def partial_report(
        task_id: str, *, run: PilotTesterRun, on_started: Callable[[], None], **_: object
    ) -> str:
        on_started()
        (box,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
        with redirect_stdout(StringIO()) as output:
            assert mailbox.main((box.name, "fixed")) == 0
        return dev._test_report(
            run,
            status="failed",
            results=[{"check_id": "fixed", "outcome": output.getvalue().strip()}],
        )

    roles[1].side_effect = partial_report
    monkeypatch.setitem(
        mailbox._PYTHON, "pytest", Mock(side_effect=ToolError("check_failed", "1 failed", 1))
    )
    extra = mailbox.PilotApprovedCheck("extra", "pytest", (_TARGET + "::test_extra",))
    verify = Verify(flow._submit(developing), (*flow._CHECKS, extra), _SCOPE)
    result = flow._advance(event=verify)
    assert result.state and result.state.test and result.state.test.results
    assert result.failed_checks == ("fixed",) and result.state.recovery == "manual_check"
    test = result.state.test
    assert test.state == "blocked" and test.run.check_ids == ("fixed", "extra")
    assert [r.check_id for r in test.results or ()] == ["fixed"]
    assert flow._advance(event=verify).state == result.state
    with pytest.raises(TaskConflictError):
        flow._advance(event=Repair(verify.run, True))
    roles[1].assert_called_once()
    roles[2].assert_not_called()


def test_defer_only_verified_suggestions(
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
) -> None:
    verify = Verify(flow._submit(developing), flow._CHECKS, _SCOPE)
    result = flow._advance(event=verify)
    assert result.state and result.state.review and result.phase == "delivery"
    audit = result.state.review.run
    suggestion = DeferredSuggestion(
        reference="3" * 64, impact="presentation", benefit="clarity", no_loss_confirmed=True
    )
    for missing in suggestion.model_dump():
        with pytest.raises(ValidationError):
            DeferredSuggestion.model_validate(suggestion.model_dump(exclude={missing}))
    for invalid in (False, 1):
        with pytest.raises(ValidationError):
            record_review_note(
                audit, suggestion.model_copy(update={"no_loss_confirmed": invalid}), authorized=True
            )
    with pytest.raises(PermissionError):
        record_review_note(audit, suggestion, authorized=False)
    assert not find_review_notes(audit)
    record_review_note(audit, suggestion, authorized=True)
    assert find_review_notes(audit) == (suggestion,) and flow._query().state == result.state
    roles[2].assert_called_once()


def test_two_pages_need_complete_proof_and_itemized_recheck(
    two_items: Development, developer_project: Path, roles: tuple[Mock, Mock, Mock]
) -> None:
    matrix = two_items.handoff.matrix
    assert matrix and flow._advance(event=two_items).phase == "developing"
    (developer_project / dev._PATH).write_text("candidate", encoding="utf-8")
    checks = (
        replace(
            flow._CHECKS[0],
            acceptance=two_items.handoff.acceptance,
            scenarios=matrix.rows(),
            assertions=tuple(t.checks[0] for t in matrix.targets),
        ),
    )
    verify = Verify(flow._submit(two_items), checks, _SCOPE)
    waiting = flow._advance(event=verify).state
    assert waiting and waiting.test and not waiting.review
    test = waiting.test.run
    first = _evidence(test, _observations()["good"])
    items = []
    for label, layer, key, extra in (("A1", "build", "d", "1"), ("A2", "service", "b", "2")):
        proof = first.model_copy(update={"criterion": label, "layer": layer, "reference": key * 64})
        record_page_evidence(proof, authorized=True)
        items.append(
            PageSupplement(
                source="page",
                criterion=label,
                version=proof.version,
                layer=proof.layer,
                entry=proof.entry,
                artifact=proof.artifact,
                observation_reference=proof.reference,
                reference=extra * 64,
            )
        )
    reviewer = roles[2]
    state = _blocked(verify, reviewer, "missing_runtime | A1,A2")
    request = _supplement(state, *items)
    a, b = items
    # 另一次独测的实测原件也不能冒充本次新补证。
    historical_ref = "e" * 64
    with lock_task_store() as db, db:
        db.execute(
            "INSERT INTO pilot_page_checks "
            "SELECT ?,criterion,layer,entry,opened,payload,?,seal FROM pilot_page_checks "
            "WHERE test_call=? AND criterion='A1'",
            ("c" * 32, historical_ref, test.call_id),
        )
    for invalid in (
        (a,),
        (_CHECK, b),
        (a, b.model_copy(update={"layer": "preview"})),
        (a, b.model_copy(update={"observation_reference": a.observation_reference})),
        (a, b.model_copy(update={"reference": first.reference})),
        (a, b.model_copy(update={"reference": historical_ref})),
        (a, b.model_copy(update={"artifact": "f" * 64})),
    ):
        with pytest.raises(TaskConflictError):
            claim_pilot_review(test, retry=request.model_copy(update={"items": invalid}))
    with pytest.raises(TaskConflictError):
        flow._advance(event=Deliver(verify.run, "0" * 40, True))

    def page_verdict(
        task_id: str, *, run: PilotReviewRun, on_started: Callable[[], None], **_: object
    ) -> str:
        on_started()
        context = review_page_context(run)
        for item in items:
            assert item.reference in str(context["review_supplements"])
            assert item.observation_reference in str(context["page_evidence"])
        passed = "A1=passed" if reviewer.call_count == 2 else "A1=passed,A2=passed"
        summary = f"A1,A2 | {passed} | {context['supplement_digest']} | 已核对相应目标的直达与刷新"
        return json.dumps(run.model_dump() | {"status": "passed", "summary": summary})

    reviewer.side_effect = page_verdict
    partial = flow._advance(event=replace(verify, review_retry=request))
    assert partial.state and partial.state.review and partial.state.review.state == "blocked"
    assert partial.phase == "review" and partial.state.review.retry_of == request.blocked_call_id
    with lock_task_store() as db:
        with pytest.raises(TaskConflictError):
            acceptance_evidence(db, test, delivery=True)
    assert partial.state.review.block_reason == "evidence_unavailable"
    recovered = PilotReviewRetry(
        blocked_call_id=partial.state.review.run.call_id,
        test_call_id=test.call_id,
        candidate_tree=test.candidate_tree,
        reason="evidence_unavailable",
        recovery_step="evidence_restored",
        execution_stopped=True,
        recovery_verified=True,
    )
    final = flow._advance(event=replace(verify, review_retry=recovered))
    assert final.phase == "delivery" and final.state and final.state.review
    with lock_task_store() as db:
        evidence = acceptance_evidence(db, test, delivery=True)
        assert set(evidence) == {"A1", "A2"} and a.reference not in str(evidence)
    replay = flow._advance(event=replace(verify, review_retry=request))
    assert replay.verification and replay.verification.review == partial.state.review
    assert replay.state == final.state and final.state.review.state == "passed"
    historical = _call(
        verify.run,
        checks=TypeAdapter(tuple[mailbox.PilotApprovedCheck, ...]).dump_python(
            verify.checks, mode="json"
        ),
        review_retry=request.model_dump(mode="json"),
    )
    assert historical["status"] == "review_blocked"
    assert historical["review"]["run"]["call_id"] == partial.state.review.run.call_id
    assert set(historical["acceptance"]) == {"A1", "A2"}
    assert all(not row["review_passed"] for row in historical["acceptance"].values())
    with lock_task_store() as db:
        assert acceptance_evidence(db, test, delivery=True) == evidence
    assert find_pilot_review(flow._TASK, call_id=request.blocked_call_id) == state.review
    roles[1].assert_called_once()
    assert reviewer.call_count == 3


def test_one_claim_replay_late_and_unknown(
    developing: Development, roles: tuple[Mock, Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    verify = Verify(flow._submit(developing), flow._CHECKS, _SCOPE)
    state = _blocked(verify, roles[2], "missing_evidence | A1")
    assert state.test and state.review
    original, test, request = state.review.run, state.test.run, _supplement(state)
    for flag in ("authorized", "tester_available"):
        with pytest.raises(ValidationError):
            _call(verify.run, review_retry=request.model_dump(mode="json"), **{flag: 1})
    for key in ("authorized", "execution_stopped", "verification_completed", "originals_verified"):
        for bad in (1, False):
            with pytest.raises(ValidationError):
                claim_pilot_review(test, retry=request.model_copy(update={key: bad}))
    for key, size in (
        ("task_id", 32),
        ("developer_call_id", 32),
        ("blocked_call_id", 32),
        ("test_call_id", 32),
        ("candidate_tree", 40),
        ("check_manifest", 64),
        ("budget_digest", 64),
    ):
        with pytest.raises(TaskConflictError):
            claim_pilot_review(test, retry=request.model_copy(update={key: "f" * size}))
    with pytest.raises(TaskConflictError):
        claim_pilot_review(test.model_copy(update={"check_ids": ("other",)}), retry=request)
    with pytest.raises(ValueError):
        claim_pilot_review(test, retry=request, is_automatic=True)
    with monkeypatch.context() as foreign, pytest.raises(PermissionError):
        foreign.setenv("CODEX_THREAD_ID", "2" * 32)
        claim_pilot_review(test, retry=request)
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = [pool.submit(claim_pilot_review, test, retry=request) for _ in range(2)]
        (first, created), (second, concurrent) = [claim.result() for claim in claims]
    assert first == second and created != concurrent and first.retry_of == original.call_id
    changed = _CHECK.model_copy(update={"reference": "a" * 64})
    with pytest.raises(TaskConflictError):
        claim_pilot_review(test, retry=request.model_copy(update={"items": (changed,)}))
    with pytest.raises(TaskConflictError):
        record_pilot_review_returned(
            original, json.dumps(original.model_dump() | {"status": "passed", "summary": "迟到"})
        )
    saved = flow._advance(event=replace(verify, review_retry=request))
    assert saved.verification and saved.verification.status == "review_unknown"
    assert saved.state and saved.state.review == first and find_pilot_review(flow._TASK) == first
    replay = _call(
        verify.run,
        checks=TypeAdapter(tuple[mailbox.PilotApprovedCheck, ...]).dump_python(
            verify.checks, mode="json"
        ),
        review_retry=request.model_dump(mode="json"),
    )
    assert (
        replay["status"] == "review_unknown" and replay["review"]["run"] == first.run.model_dump()
    )
    assert flow._advance(event=verify).state == saved.state
    roles[1].assert_called_once()
    roles[2].assert_called_once()


def test_supplement_then_tool_recovery_rechecks_original_at_delivery(
    developing: Development, roles: tuple[Mock, Mock, Mock], developer_project: Path
) -> None:
    verify = Verify(flow._submit(developing), flow._CHECKS, _SCOPE)
    reviewer = roles[2]
    initial = _blocked(verify, reviewer, "missing_evidence | A1")
    request = _supplement(initial)
    reviewer.side_effect = _reply("tool_unavailable")
    result = flow._advance(event=replace(verify, review_retry=request))
    assert result.state and result.state.review and result.state.test
    technical = result.state.review
    assert (
        technical.retry_of == request.blocked_call_id
        and technical.block_reason == "tool_unavailable"
    )
    assert result.state.repair_round == 0 and result.state.test == initial.test
    test = result.state.test.run
    recovery = PilotReviewRetry(
        blocked_call_id=technical.run.call_id,
        test_call_id=test.call_id,
        candidate_tree=test.candidate_tree,
        reason="tool_unavailable",
        recovery_step="tool_restored",
        execution_stopped=True,
        recovery_verified=True,
    )
    for change in (
        {"execution_stopped": 1},
        {"recovery_verified": False},
        {"recovery_step": "evidence_restored"},
    ):
        with pytest.raises(ValidationError):
            claim_pilot_review(test, retry=recovery.model_copy(update=change))
    with pytest.raises(TaskConflictError):
        claim_pilot_review(test, retry=recovery, is_automatic=True)

    def review(
        task_id: str, *, run: PilotReviewRun, on_started: Callable[[], None], **_: object
    ) -> str:
        on_started()
        context = review_page_context(run)
        assert _CHECK.reference in str(context["review_supplements"])
        digest = context["supplement_digest"]
        assert digest != review_page_context(technical.run)["supplement_digest"]
        summary = f"A1 | A1=passed | {digest} | 同一断言和补充原件均已核对"
        with lock_task_store() as db:
            for bad in (
                "A1=passed",
                f"A1 | A1=passed | {digest} | ",
                summary.replace(str(digest), "f" * 64),
            ):
                with pytest.raises(AcceptanceCoverageError):
                    verify_review_coverage(db, run, "passed", bad)
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE pilot_audit_history SET retry_request=NULL WHERE call_id=?",
                (technical.run.call_id,),
            )
            with pytest.raises(TaskConflictError):
                verify_review_coverage(db, run, "passed", summary)
            db.rollback()
        return json.dumps(run.model_dump() | {"status": "passed", "summary": summary})

    reviewer.side_effect = review
    restored = flow._advance(event=replace(verify, review_retry=recovery))
    state = restored.state
    assert state and state.review and state.review.retry_of == technical.run.call_id
    assert restored.phase == "delivery" and state.repair_round == 0 and state.test == initial.test
    assert state.review.state == "passed" and reviewer.call_count == 3
    roles[1].assert_called_once()
    developer, tester, audit = _executions(state)
    verify_delivery(
        verify.run,
        direct=True,
        checks=flow._CHECKS,
        developer=developer,
        tester=tester,
        reviewer=audit,
    )
    with lock_task_store() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE pilot_audit_history SET retry_request=replace(retry_request,?,?) "
            "WHERE call_id=?",
            (_CHECK.reference, "b" * 64, technical.run.call_id),
        )
        with pytest.raises(TaskConflictError):
            verify_review_before_delivery(db, verify.run)
        with pytest.raises(TaskConflictError):
            acceptance_evidence(db, test, delivery=True)
        db.rollback()
    commit = dev._commit_file(developer_project, dev._PATH, "candidate")
    assert flow._advance(event=Deliver(verify.run, commit, True)).phase == "completed"
    assert find_pilot_review(flow._TASK, call_id=request.blocked_call_id) == initial.review
    with pytest.raises(TaskConflictError):
        flow._advance(event=Deliver(verify.run, commit, True))
