"""在同一独测候选上核对桌面原件、暂停送审、恢复和提交前后的交付核验。"""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import sleep
from unittest.mock import Mock

import pytest
import test_pilot_developer as dev
from pydantic import ValidationError
from test_pilot_lifecycle import (
    _ACCEPTANCE,
    _APPROVAL,
    _CASES,
    _CHECKS,
    _PLAN,
    _REPORT,
    _TASK,
    _advance,
    _designed_handoff,
    _query,
    _submit,
)
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developer_project as developer_project
from test_pilot_lifecycle import pilot as pilot
from test_pilot_lifecycle import roles as roles
from test_pilot_targets import _with_targets
from test_pilot_workflow import _SCOPE

from workbench.agents.pilot_scenarios import PageReading, PilotPage
from workbench.monitor.backend.pilot_status import read_pilot_status
from workbench.workflow.pilot_acceptance import acceptance_evidence
from workbench.workflow.pilot_lifecycle import Deliver, Development, ManagerReturn, Verify
from workbench.workflow.pilot_pages import (
    PageEvidence,
    PageVisit,
    record_page_evidence,
    review_page_context,
)
from workbench.workflow.pilot_review import claim_pilot_review, find_pilot_review
from workbench.workflow.pilot_scenarios import verify_targets
from workbench.workflow.pilot_tester import PilotTesterRun
from workbench.workflow.task_store import TaskConflictError, lock_task_store

_ENTRY = "/#deliveries"
_ARTIFACT = "e" * 64
_READING = PageReading(
    title=hashlib.sha256("任务验收中心".encode()).hexdigest(), rows=1, controls=0, gap_px=0
)
_PAGE = PilotPage(
    layer="build", entry=_ENTRY, artifact=_ARTIFACT, expected=_READING, phase="before_review"
)


def _wait_for_pages(
    approved: Development, root: Path, *pages: PilotPage
) -> tuple[Verify, PilotTesterRun]:
    matrix = approved.handoff.matrix
    assert matrix
    target = matrix.targets[0].model_copy(update={"pages": pages})
    plan = _with_targets(approved, target)
    assert _advance(event=plan).phase == "developing"
    (root / dev._PATH).write_text("candidate", encoding="utf-8")
    verify = Verify(_submit(plan), _CHECKS, _SCOPE)
    result = _advance(event=verify)
    assert result.phase == "review" and result.state and result.state.test
    assert result.state.test.state == "passed" and result.state.review is None
    assert result.verification and result.verification.status == "passed_waiting_review"
    return verify, result.state.test.run


def _observations() -> dict[str, tuple[PageVisit, PageVisit]]:
    samples = {
        "good": _READING,
        "plan": _READING.model_copy(
            update={"title": hashlib.sha256("交付记录".encode()).hexdigest(), "rows": 0}
        ),
        "gap": _READING.model_copy(update={"gap_px": 48}),
        "empty": _READING.model_copy(update={"rows": 0}),
    }
    direct = datetime.now(UTC)
    sleep(0.02)
    refresh = datetime.now(UTC)
    return {
        key: (
            PageVisit(artifact=_ARTIFACT, observed_at=direct, reading=reading),
            PageVisit(artifact=_ARTIFACT, observed_at=refresh, reading=reading),
        )
        for key, reading in samples.items()
    }


def _evidence(test: PilotTesterRun, visits: tuple[PageVisit, PageVisit]) -> PageEvidence:
    return PageEvidence(
        test=test,
        criterion="A1",
        layer="build",
        entry=_ENTRY,
        version="v1",
        executor=dev._OWNER,
        artifact_tree=test.candidate_tree,
        artifact=_ARTIFACT,
        build_reference="c" * 64,
        direct=visits[0],
        refresh=visits[1],
        reference="d" * 64,
    )


def test_page_gate_and_delivery(
    approved: Development,
    developer_project: Path,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    post = _PAGE.model_copy(update={"phase": "after_release", "layer": "service"})
    verify, test = _wait_for_pages(approved, developer_project, _PAGE, post)
    (_, tester, reviewer) = roles
    reviewer.assert_not_called()
    with pytest.raises(TaskConflictError, match="A1"):
        claim_pilot_review(test)
    assert find_pilot_review(_TASK) is None
    status = next(r for r in read_pilot_status() if r.request_id == _TASK)
    assert status.state == "blocked" and status.recovery and "A1" in status.recovery
    assert "桌面宿主" in status.recovery and "刷新" in status.recovery
    assert _advance(event=verify).phase == "review"
    tester.assert_called_once()
    reviewer.assert_not_called()
    samples = _observations()
    proof = _evidence(test, samples["good"])
    for key in ("gap", "empty", "plan"):
        with pytest.raises(TaskConflictError, match="直达或刷新"):
            record_page_evidence(_evidence(test, samples[key]), authorized=True)
        # 单独改变一个观察值，避免不同页面的直达时间晚于对照页的刷新时间。
        for index, (step, original) in enumerate(
            (("direct", proof.direct), ("refresh", proof.refresh))
        ):
            visit = original.model_copy(update={"reading": samples[key][index].reading})
            with pytest.raises(TaskConflictError, match="直达或刷新"):
                record_page_evidence(proof.model_copy(update={step: visit}), authorized=True)
    for missing in (
        "artifact",
        "artifact_tree",
        "build_reference",
        "reference",
        "refresh",
        "executor",
    ):
        with pytest.raises(ValidationError):
            PageEvidence.model_validate(proof.model_dump(exclude={missing}))
    for replacement in (True, {"screenshot": "fixture"}, {"passed": True}):
        with pytest.raises(ValidationError):
            PageEvidence.model_validate(proof.model_dump() | {"refresh": replacement})
    with pytest.raises(PermissionError):
        record_page_evidence(proof, authorized=False)
    with monkeypatch.context() as other:
        other.setenv("CODEX_THREAD_ID", "2" * 32)
        with pytest.raises(PermissionError):
            record_page_evidence(proof, authorized=True)
    for change in (
        {"test": test.model_copy(update={"task_id": dev._TASK_ID})},
        {"test": test.model_copy(update={"call_id": "1" * 32})},
        {"test": test.model_copy(update={"candidate_tree": "a" * 40})},
        {"artifact_tree": "f" * 40},
        {"layer": "preview"},
        {"layer": "service"},
        {"entry": "/#tasks"},
        {"criterion": "A2"},
        {"version": "v2"},
        {"executor": "2" * 32},
        {"artifact": "a" * 64},
        {"refresh": proof.refresh.model_copy(update={"artifact": "b" * 64})},
        {"refresh": proof.direct},
        {
            "direct": proof.direct.model_copy(
                update={"observed_at": datetime.now(UTC) - timedelta(days=1)}
            )
        },
    ):
        with pytest.raises(TaskConflictError):
            record_page_evidence(proof.model_copy(update=change), authorized=True)
    assert _advance(event=verify).phase == "review"
    reviewer.assert_not_called()
    record_page_evidence(proof, authorized=True)
    with pytest.raises(TaskConflictError, match="重用"):
        record_page_evidence(proof, authorized=True)
    result = _advance(event=verify)
    assert result.phase == "delivery" and result.state and result.state.review
    context = review_page_context(result.state.review.run)
    material = json.dumps(context, ensure_ascii=False)
    assert _ARTIFACT in material and _ENTRY in material and proof.reference in material
    assert "refresh" in material and "发布后另验" in material
    with lock_task_store() as db:
        evidence = acceptance_evidence(db, test, delivery=True)
        data = json.dumps(evidence)
        assert "not_verified" in data and "verified" in data and proof.reference not in data
        old = db.execute("SELECT payload FROM pilot_page_checks").fetchone()[0]
        db.execute(
            "UPDATE pilot_page_checks SET payload=replace(payload,?,?)", (_ARTIFACT, "5" * 64)
        )
        with pytest.raises(TaskConflictError, match="已变更"):
            acceptance_evidence(db, test, delivery=True)
    commit = dev._commit_file(developer_project, dev._PATH, "candidate")
    with pytest.raises(TaskConflictError, match="已变更"):
        _advance(event=Deliver(verify.run, commit, True))
    assert _query().phase == "delivery"
    with lock_task_store() as db:
        db.execute("UPDATE pilot_page_checks SET payload=?", (old,))
    assert _advance(event=Deliver(verify.run, commit, True)).phase == "completed"
    for role in roles:
        role.assert_called_once()


def test_preview_is_not_build_or_service(
    approved: Development, developer_project: Path, roles: tuple[Mock, Mock, Mock]
) -> None:
    preview = _PAGE.model_copy(update={"layer": "preview", "artifact": "candidate"})
    service = _PAGE.model_copy(update={"layer": "service", "artifact": "candidate"})
    matrix = approved.handoff.matrix
    assert matrix
    conflict = service.model_copy(update={"artifact": "0" * 64})
    invalid = matrix.targets[0].model_copy(update={"pages": (_PAGE, conflict)})
    with pytest.raises(ValueError, match="服务版本冲突"):
        _advance(event=_with_targets(approved, invalid))
    assert _query().phase == "approved"
    verify, test = _wait_for_pages(approved, developer_project, preview, _PAGE, service)
    proof = _evidence(test, _observations()["good"])
    record_page_evidence(proof.model_copy(update={"layer": "preview"}), authorized=True)
    with pytest.raises(TaskConflictError, match="重用"):
        record_page_evidence(proof, authorized=True)
    record_page_evidence(proof.model_copy(update={"reference": "b" * 64}), authorized=True)
    assert _advance(event=verify).phase == "review"
    roles[2].assert_not_called()
    actual = proof.model_copy(update={"layer": "service", "reference": "a" * 64})
    with pytest.raises(TaskConflictError, match="服务产物不一致"):
        record_page_evidence(_other_artifact(actual), authorized=True)
    record_page_evidence(actual, authorized=True)
    assert _advance(event=verify).phase == "delivery"
    for role in roles:
        role.assert_called_once()


def _other_artifact(proof: PageEvidence) -> PageEvidence:
    other = {"artifact": "0" * 64}
    return proof.model_copy(
        update={
            **other,
            "direct": proof.direct.model_copy(update=other),
            "refresh": proof.refresh.model_copy(update=other),
        }
    )


@pytest.fixture
def two_items(pilot: Mock) -> Development:
    items = (_ACCEPTANCE, "核对同版本运行服务")
    report = json.dumps(json.loads(_REPORT) | {"acceptance": items})
    dispatch = _advance(event=_PLAN).decision
    assert dispatch
    assert _advance(event=ManagerReturn(_PLAN.text, dispatch, report)).decision == _APPROVAL
    second = tuple(
        c.model_copy(update={"criterion": "A2", "when": "服务" + c.when}) for c in _CASES
    )
    handoff = _designed_handoff(report, failures=(_CASES[-1], second[-1]))
    matrix = handoff.matrix
    assert matrix
    first = matrix.targets[0].model_copy(
        update={"pages": (_PAGE.model_copy(update={"artifact": "candidate"}),)}
    )
    service = _PAGE.model_copy(update={"layer": "service", "artifact": "candidate"})
    other = first.model_copy(
        update={
            "criterion": "A2",
            "acceptance": items[1],
            "checks": (first.checks[0].model_copy(update={"criterion": "A2"}),),
            "pages": (service,),
        }
    )
    both = matrix.model_copy(
        update={
            "cases": (*matrix.cases, *second[:2]),
            "selected": (1, 2),
            "targets": (first, other),
            "check_ids": ("fixed",) * 6,
        }
    )
    return Development(
        _APPROVAL, report, handoff.model_copy(update={"acceptance": items, "matrix": both})
    )


def test_same_version_requires_same_artifact_across_items(
    two_items: Development, developer_project: Path, roles: tuple[Mock, Mock, Mock]
) -> None:
    matrix = two_items.handoff.matrix
    assert matrix
    first, second = matrix.targets
    pinned = first.model_copy(update={"pages": (_PAGE,)})
    other = second.model_copy(
        update={"pages": (_PAGE.model_copy(update={"layer": "service", "artifact": "a" * 64}),)}
    )
    with pytest.raises(ValueError, match="服务版本冲突"):
        _advance(event=_with_targets(two_items, pinned, other))
    assert _query().phase == "approved"
    different = other.model_copy(
        update={
            "version": "v2",
            "checks": (other.checks[0].model_copy(update={"version": "v2", "line": 2}),),
        }
    )
    verify_targets(
        matrix.model_copy(update={"targets": (pinned, different)}), two_items.handoff.acceptance, ()
    )
    assert _advance(event=two_items).phase == "developing"
    (developer_project / dev._PATH).write_text("candidate", encoding="utf-8")
    checks = (
        replace(
            _CHECKS[0],
            acceptance=two_items.handoff.acceptance,
            scenarios=matrix.rows(),
            assertions=(*first.checks, *second.checks),
        ),
    )
    verify = Verify(_submit(two_items), checks, _SCOPE)
    result = _advance(event=verify)
    assert result.state and result.state.test
    test = result.state.test.run
    proof = _evidence(test, _observations()["good"])
    record_page_evidence(proof, authorized=True)
    service = proof.model_copy(
        update={"layer": "service", "criterion": "A2", "reference": "b" * 64}
    )
    with pytest.raises(TaskConflictError, match="服务产物不一致"):
        record_page_evidence(_other_artifact(service), authorized=True)
    assert _advance(event=verify).phase == "review"
    roles[2].assert_not_called()
    record_page_evidence(service, authorized=True)
    original = roles[2].side_effect

    def review(*args: object, **kwargs: object) -> str:
        report = json.loads(original(*args, **kwargs))
        return json.dumps(report | {"summary": "A1,A2 | 核对同一候选"})

    roles[2].side_effect = review
    assert _advance(event=verify).phase == "delivery"
    commit = dev._commit_file(developer_project, dev._PATH, "candidate")
    with lock_task_store() as db:
        db.execute("UPDATE pilot_page_checks SET reference=? WHERE criterion='A2'", ("a" * 64,))
    with pytest.raises(TaskConflictError, match="A2"):
        _advance(event=Deliver(verify.run, commit, True))
    with lock_task_store() as db:
        db.execute(
            "UPDATE pilot_page_checks SET reference=? WHERE criterion='A2'", (service.reference,)
        )
    assert _advance(event=Deliver(verify.run, commit, True)).phase == "completed"
