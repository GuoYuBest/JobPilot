"""真实源码的消费位置、隔离 Git 差异与模拟经理意见。不会派发或签收真实任务。"""

import json
from collections.abc import Callable
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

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
from test_pilot_workflow import _TARGET as _TEST_FILE
from test_review_impact import observe_reimport

from workbench.agents.technical_review import Checklist, Comparison, Condition, Opinion
from workbench.retrieval.impact import ImpactIndex, Observation, Site
from workbench.tools.tool_scope import ToolError
from workbench.workflow import pilot_graph, pilot_tester
from workbench.workflow import pilot_test_checks as mailbox
from workbench.workflow.pilot_developer import PilotDevelopmentHandoff
from workbench.workflow.pilot_lifecycle import Development, Verify
from workbench.workflow.pilot_state import read_pilot_state
from workbench.workflow.proposal_review import (
    Decision,
    Evidence,
    Focus,
    Proposal,
    ProposalReview,
    Resolution,
    ReviewBasis,
    Treatment,
)
from workbench.workflow.task_store import lock_task_store, read_store_snapshot

_GRAPH = "workbench/workflow/pilot_graph.py"
_TESTER = "workbench/workflow/pilot_tester.py"
_TARGET = _TESTER + ":resolve_test_state"
_ROOT = Path(__file__).resolve().parents[1]


def _basis(index: ImpactIndex, points: tuple[Focus, ...]) -> ReviewBasis:
    handoff = PilotDevelopmentHandoff(
        task_id="a" * 32,
        baseline_commit="b" * 40,
        goal="核实结果是否完整",
        acceptance=("不以进度替代正式结果，不直接返修混合回执",),
        scope="本轮只读分析",
        allowed_paths=("README.md",),
        entry_paths=(_GRAPH,),
        caller_paths=(_TESTER,),
    )
    return ReviewBasis(
        handoff=handoff,
        configuration="settings-v1",
        source_revision=index.revision,
        required=points,
        allowed_effects=(),
    )


@pytest.fixture
def example() -> tuple[ImpactIndex, ReviewBasis]:
    sources = {p: (_ROOT / p).read_text("utf-8") for p in (_GRAPH, _TESTER)}
    index = ImpactIndex(sources)
    # 通过导入对象、实际调用代码及独立签收回归核实，不从静态索引的排名推断目标。
    assert vars(pilot_graph)["resolve_test_state"] is pilot_tester.resolve_test_state
    locations = (
        (
            "即时",
            _GRAPH,
            "run_quality_graph.execute_claimed_test",
            "expected = resolve_test_state(",
        ),
        ("正式写入", _TESTER, "record_pilot_tester_stage", "effective = resolve_test_state("),
        ("回读", _TESTER, "_read_run", "state=resolve_test_state("),
    )
    points = []
    for n, (branch, path, consumer, expression) in enumerate(locations, 1):
        [line] = [i for i, text in enumerate(sources[path].splitlines(), 1) if expression in text]
        source = sources[path].splitlines()[line - 1]
        column = len(source.split("resolve_test_state(", 1)[0].encode("utf-8"))
        site = Site(
            consumer=f"{path}:{consumer}", line=line, column=column, target=_TARGET, branch=branch
        )
        points.append(
            Focus(key=f"K{n}", criterion="A1", location=f"{branch} {path}:{line}", site=site)
        )
    for key, location in (
        ("K4", "恢复 record_pilot_tester_stage 原失败"),
        ("K5", "路由 after_test 已签收状态"),
    ):
        points.append(Focus(key=key, criterion="A1", location=location, site=None))
    return index, _basis(index, tuple(points))


class Trial:
    def __init__(self, index: ImpactIndex, basis: ReviewBasis) -> None:
        self.basis = basis
        self.session = ProposalReview(basis, index, author="developer")
        self.first = self.session.initial_message()
        self.plan = Proposal(
            reuse="复用正式规则，标记 PROPOSAL_ONLY",
            paths=("README.md",),
            effects=(),
            treatments=tuple(
                Treatment(key=p.key, change=p.location, check="完整和缺项分别复验")
                for p in basis.required
            ),
        )
        self.list = Checklist(
            task_id=basis.handoff.task_id,
            review_id=self.session.review_id,
            conditions=tuple(
                Condition(
                    key=p.key,
                    criterion=p.criterion,
                    trigger="两项只返回一项失败",
                    consequence="可能误派返修",
                    remedy="按原批准总数核实" + p.location,
                )
                for p in basis.required
            ),
            gap=None,
        )
        self.facts = tuple(
            Evidence(
                review_id=self.session.review_id,
                key=p.key,
                reference=p.location,
                observation=Observation(
                    revision=index.revision,
                    site=p.site,
                    actual=_TESTER + ":" + pilot_tester.resolve_test_state.__qualname__,
                    reference=p.location,
                )
                if p.site
                else None,
            )
            for p in basis.required
        ) + (
            Evidence(
                review_id=self.session.review_id, key="global", reference="调用方与恢复入口双向核实"
            ),
        )

    def start(self) -> None:
        self.session.freeze(self.list.model_dump_json(), manager="manager", independent=True)

    def report(self, version: int = 1, /, **results: str) -> Comparison:
        opinions = tuple(
            Opinion.model_validate(
                {"key": key, "verdict": results.get(key, "pass"), "reason": "按独立清单对照"}
            )
            for key in [*(p.key for p in self.basis.required), "global"]
        )
        return Comparison(
            task_id=self.list.task_id,
            review_id=self.session.review_id,
            version=version,
            opinions=opinions,
        )

    def record(self, report: Comparison) -> Decision:
        return self.session.record(report.model_dump_json(), manager="manager", basis=self.basis)


@pytest.fixture
def trial(example: tuple[ImpactIndex, ReviewBasis]) -> Trial:
    return Trial(*example)


def test_blind_first_step_and_receipt_identity(trial: Trial) -> None:
    s = trial.session
    assert "PROPOSAL_ONLY" not in trial.first
    with pytest.raises(ValueError):
        s.propose(trial.plan, basis=trial.basis, evidence=trial.facts)
    raw = trial.list.model_dump_json()
    for manager, independent in (("developer", True), ("manager", False)):
        with pytest.raises(ValueError):
            s.freeze(raw, manager=manager, independent=independent)
    trial.start()
    assert (
        s.freeze(json.dumps(json.loads(raw), indent=2), manager="manager", independent=True)
        == trial.list
    )
    text = s.propose(trial.plan, basis=trial.basis, evidence=trial.facts)
    assert "PROPOSAL_ONLY" in text
    with pytest.raises(ValueError):
        s.propose(trial.plan, basis=trial.basis, evidence=trial.facts)
    report = trial.report()
    for bad in (
        report.model_copy(update={"task_id": "3" * 32}),
        trial.report(2),
        report.model_copy(update={"opinions": report.opinions[1:]}),
    ):
        with pytest.raises(ValueError):
            trial.record(bad)
    with pytest.raises(ValueError):
        s.record(report.model_dump_json(), manager="developer", basis=trial.basis)
    result = trial.record(report)
    assert result.verdict == "pass" and not result.findings
    assert trial.record(report) is result
    assert len(s.history) == 1
    s.verify_current(trial.basis, result, evidence=trial.facts, proposal=trial.plan)
    with pytest.raises(ValueError):
        s.verify_current(trial.basis, replace(result), evidence=trial.facts, proposal=trial.plan)
    with pytest.raises(ValueError, match="不能替换"):
        trial.record(trial.report(K1="revise"))
    with pytest.raises(ValueError, match="失效"):
        s.verify_current(trial.basis, result, evidence=trial.facts, proposal=trial.plan)


@pytest.mark.parametrize("missing", ["K1", "K2", "K3", "K4", "K5"])
def test_single_omission_overrides_optimistic_manager(trial: Trial, missing: str) -> None:
    trial.start()
    s = trial.session
    remaining = tuple(t for t in trial.plan.treatments if t.key != missing)
    partial = trial.plan.model_copy(update={"treatments": remaining})
    s.propose(partial, basis=trial.basis, evidence=trial.facts)
    old = trial.record(trial.report())
    assert old.verdict == "revise"
    [issue] = old.findings
    assert (
        issue.key == missing and trial.basis.required[int(missing[1:]) - 1].location in issue.reason
    )
    assert "两项只返回一项失败" in issue.reason and "原批准总数" in issue.reason
    with pytest.raises(ValueError):
        s.verify_current(trial.basis, old, evidence=trial.facts, proposal=trial.plan)
    s.propose(trial.plan, basis=trial.basis, evidence=trial.facts, parent=old)
    assert trial.record(trial.report(2)).verdict == "pass"
    assert trial.record(trial.report()) is old
    with pytest.raises(ValueError):
        s.verify_current(trial.basis, old, evidence=trial.facts, proposal=trial.plan)


def test_missing_global_fact_cannot_be_cleared_by_plans_or_simulated_pass(trial: Trial) -> None:
    trial.start()
    s = trial.session
    local = trial.facts[:-1]
    s.propose(trial.plan, basis=trial.basis, evidence=local)
    result = trial.record(trial.report())
    assert result.verdict == "blocked" and result.findings[0].key == "global"
    for words in ("改写措辞", "以后会再测", "模拟经理已通过"):
        with pytest.raises(ValueError, match="缺口"):
            s.propose(
                trial.plan.model_copy(update={"reuse": words}),
                basis=trial.basis,
                evidence=local,
                parent=result,
            )
    assert len(s.history) == 1
    s.propose(trial.plan, basis=trial.basis, evidence=trial.facts, parent=result)
    assert trial.record(trial.report(2)).verdict == "pass"


@pytest.mark.parametrize(
    "verdict,kind", [("clarify", "user"), ("blocked", "evidence"), ("revise", "change")]
)
def test_manager_issues_require_matching_resolution(trial: Trial, verdict: str, kind: str) -> None:
    trial.start()
    s = trial.session
    s.propose(trial.plan, basis=trial.basis, evidence=trial.facts)
    first = trial.record(trial.report(**{"global": verdict}))
    assert first.verdict == verdict
    proof = Resolution.model_validate(
        dict(review_id=s.review_id, version=1, key="global", kind=kind, reference="已核实的新原件")
    )
    revised = trial.plan.model_copy(update={"reuse": "已核对恢复分支"})
    evidence = (
        *trial.facts[:-1],
        trial.facts[-1].model_copy(update={"reference": proof.reference}),
    )
    if kind != "evidence":
        with pytest.raises(ValueError, match="不能当作事实"):
            s.propose(
                revised, basis=trial.basis, evidence=evidence, parent=first, resolutions=(proof,)
            )
        evidence = trial.facts
    for change in (
        {"review_id": "wrong"},
        {"version": 2},
        {"key": "K3"},
        {"kind": "change" if kind != "change" else "user"},
        {"reference": trial.facts[0].reference},
    ):
        with pytest.raises(ValueError):
            s.propose(
                revised,
                basis=trial.basis,
                evidence=evidence,
                parent=first,
                resolutions=(proof.model_copy(update=change),),
            )
    with pytest.raises(ValueError):
        s.propose(revised, basis=trial.basis, evidence=evidence, parent=first)
    s.propose(revised, basis=trial.basis, evidence=evidence, parent=first, resolutions=(proof,))
    assert trial.record(trial.report(2)).verdict == "pass"


def test_revision_reopens_only_after_addressing_the_original_issue(trial: Trial) -> None:
    trial.start()
    s = trial.session
    s.propose(trial.plan, basis=trial.basis, evidence=trial.facts)
    first = trial.record(trial.report(K2="revise"))
    fix = Resolution(
        review_id=s.review_id, version=1, key="K2", kind="change", reference="写入修订记录"
    )
    with pytest.raises(ValueError, match="位置"):
        s.propose(
            trial.plan.model_copy(update={"reuse": "换个表述"}),
            basis=trial.basis,
            evidence=trial.facts,
            parent=first,
            resolutions=(fix,),
        )
    rows = list(trial.plan.treatments)
    rows[1] = rows[1].model_copy(update={"check": "核对原记录与回读的受阻结果"})
    revised = trial.plan.model_copy(update={"treatments": tuple(rows)})
    message = s.propose(
        revised, basis=trial.basis, evidence=trial.facts, parent=first, resolutions=(fix,)
    )
    assert "写入修订记录" in message and "核对原记录与回读" in message and "previous" in message
    second = trial.record(trial.report(2))
    s.verify_current(trial.basis, second, evidence=trial.facts, proposal=revised)
    with pytest.raises(ValueError, match="提案已改变"):
        s.verify_current(trial.basis, second, evidence=trial.facts, proposal=trial.plan)
    with pytest.raises(ValueError, match="失效"):
        s.verify_current(trial.basis, second, evidence=trial.facts, proposal=revised)


def test_unresolved_first_step_excludes_proposal(trial: Trial) -> None:
    s = trial.session
    bad = trial.list.model_copy(update={"gap": "还没有找到正式写入的决定点"})
    with pytest.raises(ValueError, match="关键条件缺失"):
        s.freeze(bad.model_dump_json(), manager="manager", independent=True)
    with pytest.raises(ValueError):
        trial.start()
    with pytest.raises(ValueError):
        s.propose(trial.plan, basis=trial.basis, evidence=trial.facts)


def test_no_single_reference_proves_global_coverage(trial: Trial) -> None:
    trial.start()
    duplicate = trial.facts[-1].model_copy(update={"reference": trial.facts[0].reference})
    with pytest.raises(ValueError, match="全局核对"):
        trial.session.propose(
            trial.plan, basis=trial.basis, evidence=(*trial.facts[:-1], duplicate)
        )


@pytest.mark.parametrize(
    "start,end", [("K4", "global"), ("global", "K4"), ("K5", "K4"), ("K3", "K5")]
)
def test_prior_reference_cannot_move_between_conditions(trial: Trial, start: str, end: str) -> None:
    trial.start()
    s = trial.session
    original = tuple(row for row in trial.facts if row.key != end)
    s.propose(trial.plan, basis=trial.basis, evidence=original)
    first = trial.record(trial.report())
    assert first.verdict == "blocked"
    reference = next(row.reference for row in original if row.key == start)
    changed = []
    for row in trial.facts:
        if row.key == start:
            new = "新核实的原件"
            obs = row.observation.model_copy(update={"reference": new}) if row.observation else None
            row = row.model_copy(update={"reference": new, "observation": obs})
        changed.append(row)
    moved = tuple(
        row.model_copy(update={"reference": reference}) if row.key == end else row
        for row in changed
    )
    with pytest.raises(ValueError, match="历史引用"):
        s.propose(trial.plan, basis=trial.basis, evidence=moved, parent=first)
    assert s.history == (first,)
    s.propose(trial.plan, basis=trial.basis, evidence=tuple(changed), parent=first)
    assert trial.record(trial.report(2)).verdict == "pass"


def test_retired_or_altered_facts_cannot_reenter_after_a_revision(trial: Trial) -> None:
    trial.start()
    s = trial.session
    first_fact, *rest = trial.facts
    obs = first_fact.observation
    assert obs is not None
    stale = first_fact.model_copy(update={"observation": obs.model_copy(update={"actual": None})})
    s.propose(trial.plan, basis=trial.basis, evidence=(stale, *rest))
    first = trial.record(trial.report())
    assert first.verdict == "blocked"
    with pytest.raises(ValueError, match="历史引用"):
        s.propose(trial.plan, basis=trial.basis, evidence=trial.facts, parent=first)
    fresh = first_fact.model_copy(
        update={"reference": "fresh", "observation": obs.model_copy(update={"reference": "fresh"})}
    )
    s.propose(trial.plan, basis=trial.basis, evidence=(fresh, *rest[:-1]), parent=first)
    second = trial.record(trial.report(2))
    assert second.verdict == "blocked" and second.findings[0].key == "global"
    with pytest.raises(ValueError, match="历史引用"):
        s.propose(trial.plan, basis=trial.basis, evidence=(fresh, *rest), parent=second)
    new_global = rest[-1].model_copy(update={"reference": "new-global"})
    s.propose(
        trial.plan, basis=trial.basis, evidence=(fresh, *rest[:-1], new_global), parent=second
    )
    assert trial.record(trial.report(3)).verdict == "pass"


def test_actual_reimport_conflicts_with_proposed_target() -> None:
    index, site, actual = observe_reimport()
    basis = _basis(index, (Focus(key="K1", criterion="A1", location="分支重新导入", site=site),))
    t = Trial(index, basis)
    t.start()
    fact = Evidence(
        review_id=t.session.review_id, key="K1", reference=actual.reference, observation=actual
    )
    t.session.propose(t.plan, basis=basis, evidence=(fact, t.facts[-1]))
    result = t.record(t.report())
    assert result.verdict == "blocked" and result.findings[0].key == "K1"
    assert "override.py:resolve" in result.findings[0].reason


@pytest.mark.parametrize("error", ["missing", "unknown", "stale", "wrong_site", "wrong_branch"])
def test_only_original_consumption_evidence_counts(trial: Trial, error: str) -> None:
    trial.start()
    fact = trial.facts[0]
    obs = fact.observation
    assert obs is not None
    changes = {
        "missing": None,
        "unknown": obs.model_copy(update={"actual": None}),
        "stale": obs.model_copy(update={"revision": "old"}),
        "wrong_site": obs.model_copy(update={"site": trial.basis.required[1].site}),
        "wrong_branch": obs.model_copy(
            update={"site": obs.site.model_copy(update={"branch": "其他"})}
        ),
    }
    observation = changes[error]
    evidence = (
        Evidence(
            review_id=trial.session.review_id,
            key="K1",
            observation=observation,
            reference=observation.reference if observation else "仅模型推断",
        ),
        *trial.facts[1:],
    )
    trial.session.propose(trial.plan, basis=trial.basis, evidence=evidence)
    assert trial.record(trial.report()).verdict == "blocked"


@pytest.mark.parametrize("drift", ["baseline", "config", "source", "scope"])
def test_invalidated_approval_never_reactivates(trial: Trial, drift: str) -> None:
    trial.start()
    s = trial.session
    b = trial.basis
    s.propose(trial.plan, basis=b, evidence=trial.facts)
    first = trial.record(trial.report())
    s.verify_current(b, first, evidence=trial.facts, proposal=trial.plan)
    changes: dict[str, dict[str, object]] = {
        "baseline": {"handoff": b.handoff.model_copy(update={"baseline_commit": "e" * 40})},
        "scope": {"handoff": b.handoff.model_copy(update={"allowed_paths": ("AGENTS.md",)})},
        "config": {"configuration": "settings-v2"},
        "source": {"source_revision": "other"},
    }
    for basis in (b.model_copy(update=changes[drift]), b):
        with pytest.raises(ValueError, match="失效"):
            s.verify_current(basis, first, evidence=trial.facts, proposal=trial.plan)
    with pytest.raises(ValueError, match="失效"):
        trial.record(trial.report())
    assert s.history == (first,)


@pytest.mark.parametrize("via", ["resubmit", "no_parent", "verify", "stale", "candidate"])
@pytest.mark.parametrize("change", ["side_effect", "missing_global", "unknown_call"])
def test_changes_invalidate_before_receipt_checks(trial: Trial, via: str, change: str) -> None:
    trial.start()
    s = trial.session
    b = trial.basis
    s.propose(trial.plan, basis=b, evidence=trial.facts)
    saved = trial.record(trial.report())
    reordered = tuple(reversed(trial.facts))
    s.verify_current(b, saved, proposal=trial.plan, evidence=reordered)
    with pytest.raises(ValueError, match="原件已通过"):
        s.propose(trial.plan, basis=b, evidence=reordered, parent=saved)
    plan, facts = trial.plan, trial.facts
    if change == "side_effect":
        plan = plan.model_copy(update={"effects": ("write",)})
    elif change == "missing_global":
        facts = facts[:-1]
    else:
        facts = (facts[0].model_copy(update={"observation": None}), *facts[1:])
    with pytest.raises(ValueError, match="已改变"):
        if via == "candidate":
            s.verify_candidate(
                b, saved, proposal=plan, evidence=facts, reviewed_tree="", actual_effects=()
            )
        elif via in ("verify", "stale"):
            s.verify_current(
                b, saved if via == "verify" else replace(saved), proposal=plan, evidence=facts
            )
        else:
            s.propose(plan, basis=b, evidence=facts, parent=saved if via == "resubmit" else None)
    with pytest.raises(ValueError, match="失效"):
        s.verify_current(b, saved, proposal=trial.plan, evidence=trial.facts)
    assert s.history == (saved,)


@pytest.mark.parametrize("change", ["pending", "conditions"])
def test_late_receipt_cannot_reverse_a_known_conflict(trial: Trial, change: str) -> None:
    trial.start()
    s = trial.session
    s.propose(trial.plan, basis=trial.basis, evidence=trial.facts)
    with pytest.raises(ValueError):
        if change == "pending":
            s.propose(trial.plan, basis=trial.basis, evidence=trial.facts[:-1])
        else:
            revised = trial.list.model_copy(update={"gap": "实际写入尚未确定"})
            s.freeze(revised.model_dump_json(), manager="manager", independent=True)
    with pytest.raises(ValueError, match="失效"):
        trial.record(trial.report())
    assert not s.history


@pytest.mark.parametrize("complete", [False, True])
def test_immediate_route_uses_approved_count(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    complete: bool,
) -> None:
    """两项始终获批，区别仅在于第二项是否有正式结果。"""
    run = lifecycle._submit(developing)
    _, tester, reviewer = roles
    second = mailbox.PilotApprovedCheck("second", "pytest", (_TEST_FILE + "::test_second",))
    checks = (*lifecycle._CHECKS, second)
    check = Mock(
        side_effect=[ToolError("check_failed", "1 failed", 1), f"{second.targets[0]}: 1 passed"]
    )
    monkeypatch.setitem(mailbox._PYTHON, "pytest", check)
    immediate = Mock(wraps=vars(pilot_graph)["resolve_test_state"])
    monkeypatch.setattr(pilot_graph, "resolve_test_state", immediate)

    def report(
        task_id: str,
        *,
        run: pilot_tester.PilotTesterRun,
        on_started: Callable[[], None],
        message: str,
        **_: object,
    ) -> str:
        (box,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
        assert (
            task_id == run.task_id and box.name in message and run.check_ids == ("fixed", "second")
        )
        on_started()
        items = []
        for key in run.check_ids if complete else run.check_ids[:1]:
            with redirect_stdout(StringIO()) as output:
                assert mailbox.main((box.name, key)) == 0
            items.append({"check_id": key, "outcome": output.getvalue().strip()})
        return dev._test_report(run, status="failed", results=items)

    tester.side_effect = report
    result = lifecycle._advance(event=Verify(run, checks, _SCOPE))
    state = result.state
    assert result.verification and state and state.test and state.test.results
    expected = [("fixed", "failed")] + ([("second", "passed")] if complete else [])
    assert [(row.check_id, row.outcome) for row in state.test.results] == expected
    immediate.assert_called_once_with("failed", state.test.results, expected=2)
    outcome = "failed" if complete else "blocked"
    assert result.verification.quality.status == state.test.state == outcome
    assert result.failed_checks == ("fixed",)
    assert result.phase == ("repair" if complete else "tester")
    if not complete:
        assert state.recovery == "manual_check" and state.reason == "evidence.mixed"
    assert lifecycle._query().state == state
    assert check.call_count == len(expected)
    tester.assert_called_once()
    reviewer.assert_not_called()


@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("complete", [False, True])
def test_signed_row_before_recalculation(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch, recover: bool, complete: bool
) -> None:
    """先从隔离库取原始记录，再比对回读，避免回读纠正掩盖写入错误。"""
    checks = retry._CHECKS[:2]
    developer, run = retry._claimed_run(developer_project, checks)
    expected = (retry._FIRST_FAILURE, retry._PASSED[1]) if complete else (retry._FIRST_FAILURE,)
    results = {item.check_id: item for item in expected}
    monkeypatch.setattr(mailbox, "_execute_check", lambda root, check: results[check.check_id])
    if recover:
        with mailbox.open_pilot_test_checks(run, checks) as interrupted:
            pilot_tester.record_pilot_tester_stage(run=run, status="started")
            interrupted.activate()
            assert mailbox.main((interrupted.name, "case0")) == 0
        run = retry._retry(developer, run, checks, interrupted=True)
    with mailbox.open_pilot_test_checks(run, checks) as session:
        pilot_tester.record_pilot_tester_stage(run=run, status="started")
        session.activate()
        for key in results:
            assert mailbox.main((session.name, key)) == 0
    assert session.verified_results == expected
    retry._record(run, session.verified_results, "failed")
    with read_store_snapshot() as db:
        assert db is not None
        [(state, payload)] = db.execute(
            "SELECT state,results FROM pilot_tester_runs WHERE task_id=? AND call_id=?",
            (run.task_id, run.call_id),
        ).fetchall()
    assert state == ("failed" if complete else "blocked")
    assert json.loads(payload) == [item.model_dump(mode="json") for item in expected]
    saved = pilot_tester.find_pilot_tester_run(task_id=run.task_id)
    assert saved and saved.run == run and saved.state == state and saved.results == expected

    # 重放历史失败原值，排除写入已算好状态导致回读判断失去区分力。
    with lock_task_store() as db, db:
        assert (
            db.execute(
                "UPDATE pilot_tester_runs SET state='failed' WHERE task_id=? AND call_id=?",
                (run.task_id, run.call_id),
            ).rowcount
            == 1
        )
    restored = pilot_tester.find_pilot_tester_run(task_id=run.task_id)
    assert restored and restored.run == run and restored.results == expected
    assert restored.state == ("failed" if complete else "blocked")
    routed = read_pilot_state(developer)
    assert routed.test == restored and routed.phase == ("repair" if complete else "tester")
    if not complete:
        assert routed.recovery == "manual_check" and routed.reason == "evidence.mixed"
    with read_store_snapshot() as db:
        assert db is not None
        assert db.execute(
            "SELECT state,results FROM pilot_tester_runs WHERE task_id=? AND call_id=?",
            (run.task_id, run.call_id),
        ).fetchone() == ("failed", payload)


def test_paths_and_effects_checked_separately(trial: Trial) -> None:
    trial.start()
    extra = trial.plan.model_copy(update={"paths": ("AGENTS.md",), "effects": ("database-write",)})
    trial.session.propose(extra, basis=trial.basis, evidence=trial.facts)
    result = trial.record(trial.report())
    assert result.verdict == "blocked"
    assert len(result.findings) == 2
    assert trial.basis.handoff.allowed_paths == ("README.md",)


@pytest.mark.parametrize(
    "change",
    [
        "single",
        "multiple",
        "extra",
        "unplanned",
        "missing",
        "tree",
        "declared",
        "effect",
        "removed",
        "unknown",
        "stale_effect",
    ],
)
def test_review_matches_real_isolated_tree(
    developer_project: Path, example: tuple[ImpactIndex, ReviewBasis], change: str
) -> None:
    index, basis = example
    single = ("README.md",)
    multiple = (*single, "AGENTS.md")
    # extra 与 unplanned 的提案和实际改动完全相同，只切换宿主的许可范围。
    handoff = dev._handoff(single if change == "extra" else multiple)
    write = ("database-write",)
    current = basis.model_copy(update={"handoff": handoff, "allowed_effects": write})
    trial = Trial(index, current)
    trial.start()
    s = trial.session
    plan = trial.plan.model_copy(
        update={
            "paths": multiple if change in ("multiple", "missing") else single,
            "effects": write if change in ("declared", "removed") else (),
        }
    )
    s.propose(plan, basis=current, evidence=trial.facts)
    result = trial.record(trial.report())
    assert result.verdict == "pass"

    actual_paths = multiple if change in ("multiple", "extra", "unplanned") else single
    for name in actual_paths:
        (developer_project / name).write_text("candidate", encoding="utf-8")
    baseline = handoff.baseline_commit
    reviewed_tree, _ = pilot_tester._snapshot_candidate(baseline)
    # 只有换树对照传旧树。独立查看 Git 差异，避免由受测逻辑给出预期路径。
    tree = reviewed_tree
    if change == "tree":
        (developer_project / "README.md").write_text("other", encoding="utf-8")
        tree, _ = pilot_tester._snapshot_candidate(baseline)
        assert tree != reviewed_tree
    paths = dev._git(developer_project, "diff", "--name-only", baseline, tree, "--")
    assert set(paths.splitlines()) == set(actual_paths)
    effects: tuple[str, ...] | None = ()
    if change in ("declared", "effect", "stale_effect"):
        effects = write
    elif change == "unknown":
        effects = None

    def verify(decision: Decision) -> None:
        s.verify_candidate(
            current,
            decision,
            evidence=trial.facts,
            proposal=plan,
            reviewed_tree=reviewed_tree,
            actual_effects=effects,
        )

    if change in ("single", "multiple", "declared"):
        with pytest.raises(ValueError, match="原件"):
            verify(replace(result))
        verify(result)
        return
    reason = "核准范围外的文件" if change == "extra" else "实际候选、路径或副作用"
    with pytest.raises(ValueError, match=reason):
        verify(replace(result) if change == "stale_effect" else result)
    with pytest.raises(ValueError, match="失效"):
        s.verify_current(current, result, evidence=trial.facts, proposal=plan)
