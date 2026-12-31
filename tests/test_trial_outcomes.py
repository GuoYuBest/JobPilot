"""N24 按独立预期核对首版、成本转移及交付后的观察分母。"""

from typing import Literal

import pytest

from workbench.workflow.trial_outcomes import (
    Cost,
    FollowUp,
    Observation,
    Probe,
    Stratum,
    TrialPlan,
    evaluate,
)

_WEEK = 7 * 86400
_GROUP = Stratum(route="direct", risk="high", kind="workbench", shared=True, budgets_s=(220,))
_PLAN = TrialPlan(
    group=_GROUP, baseline_at=100, baseline_end=200, launch_at=300, cutoff=300 + 3 * _WEEK
)


def _task(
    number: int,
    first: Literal["passed", "failed", "blocked", "unreviewed"],
    *,
    accepted_at: int = 300,
    pilot: bool = True,
    delivered_at: int | None = None,
    repairs: tuple[str, ...] = (),
    cost: Cost | None = None,
    follow_up: FollowUp | None = None,
    violation: Literal["unauthorized"] | None = None,
) -> Observation:
    return Observation(
        task_id=f"{number:032x}",
        reference=f"task-{number}",
        group=_GROUP,
        accepted_at=accepted_at,
        pilot=pilot,
        first=first,
        delivered_at=delivered_at,
        repairs=repairs,
        cost=cost or Cost(),
        follow_up=follow_up,
        violation=violation,
    )


def test_first_verdict_and_actual_returns_have_different_denominators() -> None:
    tasks = (
        _task(1, "passed", delivered_at=5700),
        # 首版独测通过，审查 D1、D2 同轮退回，第二版交付。
        _task(2, "failed", repairs=("a" * 32,), delivered_at=7500),
        _task(3, "blocked"),  # 失败与超时混合，未正式接回。
        _task(4, "unreviewed"),
    )
    batch = evaluate(_PLAN, tasks).batches[1]
    assert (batch.first.hits, batch.first.known, batch.first.unknown) == (1, 2, 2)
    assert batch.first.ratio == 0.5
    assert batch.first_counts["blocked"] == batch.first_counts["unreviewed"] == 1
    assert batch.repair_counts == {0: 3, 1: 1}
    assert (batch.repairs.known, batch.repairs.unknown, batch.repairs.mean) == (4, 0, 0.25)
    assert (batch.at_limit, batch.unfinished) == (0, 2)


def test_fewer_returns_with_more_internal_work_and_waiting_is_cost_shift() -> None:
    def completed(number: int, accepted_at: int, pilot: bool) -> Observation:
        return _task(
            number,
            "passed" if pilot else "failed",
            accepted_at=accepted_at,
            pilot=pilot,
            delivered_at=accepted_at + (7200 if pilot else 5400),
            repairs=() if pilot else ("b" * 32,),
            cost=Cost(
                corrections=3 if pilot else 1,
                waiting_s=1800 if pilot else 600,
                self_check_s=1200 if pilot else 600,
                development_s=2400,
                testing_s=1200,
                review_s=600,
            ),
            follow_up=FollowUp(defect=False, course="clear", reference=f"check-{number}"),
        )

    # 两批均从左端点受理，恰满七天时不可再计入首批。
    result = evaluate(
        _PLAN, (completed(1, 100, False), completed(2, 300, True), completed(3, 300 + _WEEK, True))
    )
    assert result.decision == "cost_shift"
    assert [batch.first.known for batch in result.batches] == [1, 1, 1]
    assert [batch.first.hits for batch in result.batches] == [0, 1, 1]
    assert [batch.repairs.mean for batch in result.batches] == [1, 0, 0]
    for key, expected in (
        ("corrections", [1, 3, 3]),
        ("waiting_s", [600, 1800, 1800]),
        ("self_check_s", [600, 1200, 1200]),
        ("elapsed_s", [5400, 7200, 7200]),
    ):
        assert [batch.costs[key].known for batch in result.batches] == [1, 1, 1]
        assert [batch.costs[key].median for batch in result.batches] == expected


def test_recurrence_requires_verified_fix_and_comparable_full_window() -> None:
    boundary = _PLAN.cutoff - _WEEK
    eight_days_ago = boundary - 86400
    tasks = (
        _task(
            1,
            "passed",
            delivered_at=boundary,
            follow_up=FollowUp(defect=True, course="recurrent", reference="retest-1"),
        ),
        _task(
            2,
            "passed",
            delivered_at=eight_days_ago,
            follow_up=FollowUp(defect=False, course="clear", reference="retest-2"),
        ),
        _task(
            3,
            "passed",
            delivered_at=eight_days_ago,
            follow_up=FollowUp(defect=True, course="persistent", reference="retest-3"),
        ),
        _task(4, "passed", delivered_at=boundary + 1),
        _task(5, "passed", delivered_at=eight_days_ago),
    )
    result = evaluate(_PLAN, tasks)
    batch = result.batches[1]
    assert (batch.defects.hits, batch.defects.known) == (2, 3)
    assert (batch.recurrence.hits, batch.recurrence.known) == (1, 2)
    assert (batch.persistent, batch.immature, batch.untracked) == (1, 1, 1)
    assert result.decision == "insufficient"
    # 只改变一项授权事实，样本不足不能覆盖已确认的越权。
    violation = _task(5, "passed", delivered_at=eight_days_ago, violation="unauthorized")
    assert evaluate(_PLAN, (*tasks[:-1], violation)).decision == "stop"


def test_unfinished_task_keeps_work_but_not_a_future_verdict() -> None:
    actual = Observation(
        task_id="b" * 32,
        reference="actual",
        group=_GROUP,
        pilot=True,
        accepted_at=300,
        repairs=("c" * 32, "d" * 32, "e" * 32),
        candidates=4,
        recoveries=1,
        resubmissions=2,
        findings=8,
        cost=Cost(clarifications=1, plan_returns=2, discarded=3, corrections=4),
    )
    other = actual.model_copy(
        update={
            "task_id": "a" * 32,
            "reference": "second",
            "repairs": None,
            "first": "unsubmitted",
            "accepted_at": 301,
            "cost": Cost(),
        }
    )
    batch = evaluate(_PLAN, (actual, other)).batches[1]
    assert batch.tasks == (actual, other)
    assert batch.first_counts == {"unknown": 1, "unsubmitted": 1}
    assert batch.first.ratio is None and batch.first.unknown == 2
    assert batch.repairs.unknown == 1 and batch.repair_counts == {3: 1}
    assert batch.at_limit == 1 and batch.unfinished == 2
    assert [d.mean for d in batch.activity.values()] == [4, 8, 2, 1]
    assert batch.costs["corrections"].mean == 4
    assert batch.costs["corrections"].unknown == 1
    assert batch.costs["elapsed_s"].unknown == 2
    assert batch.pending_s.median == _PLAN.cutoff - 300.5
    assert batch.pending_s.p90 == _PLAN.cutoff - 300


def test_exclude_old_unmatched_and_missing_evidence_without_guessing_costs() -> None:
    base = _task(1, "passed", accepted_at=100, pilot=False, cost=Cost(self_check_s=600))
    current = _task(2, "passed", cost=Cost(self_check_s=60))
    old = _task(3, "passed", accepted_at=99, pilot=False)
    gap = _task(4, "passed", accepted_at=200, pilot=False)
    end = _task(5, "passed", accepted_at=300 + 2 * _WEEK)
    wrong = _task(6, "passed", pilot=False)
    missing = _task(7, "passed").model_copy(update={"reference": None})
    changes: tuple[dict[str, object], ...] = (
        {"budgets_s": (219,)},
        {"route": "native"},
        {"risk": "low"},
        {"kind": "docs"},
        {"shared": False},
    )
    others = tuple(
        _task(i, "passed").model_copy(update={"group": _GROUP.model_copy(update=diff)})
        for i, diff in enumerate(changes, start=8)
    )
    result = evaluate(_PLAN, (base, current, old, gap, end, wrong, missing, *others))
    assert result.excluded == {
        old.task_id: "outside",
        gap.task_id: "outside",
        end.task_id: "outside",
        wrong.task_id: "wrong_version",
        missing.task_id: "unknown",
        **{t.task_id: "different_group" for t in others},
    }
    assert [b.costs["self_check_s"].median for b in result.batches] == [600, 60, None]
    assert result.batches[1].costs["waiting_s"].unknown == 1
    assert result.decision == "insufficient"
    assert evaluate(_PLAN, ()).decision == "insufficient"


def test_known_answers_and_post_delivery_probes_have_separate_denominators() -> None:
    task = _task(1, "passed", delivered_at=_PLAN.cutoff - 1).model_copy(
        update={
            "probes": (
                Probe(reference="F", source="fixed", kind="required", error=True),
                Probe(reference="L", source="fixed", kind="legal", error=False),
                Probe(reference="H", source="holdout", kind="required", error=False),
                Probe(
                    reference="M",
                    source="holdout",
                    kind="required",
                    error=False,
                    after_delivery=True,
                ),
                Probe(reference="U", source="holdout", kind="legal", error=None),
            )
        }
    )
    rates = evaluate(_PLAN, (task,)).batches[1].probes
    assert rates["fixed", "required"].ratio == 1
    assert rates["fixed", "legal"].ratio == 0
    assert rates["holdout", "required"].known == rates["holdout", "required"].unknown == 1
    assert rates["holdout", "required"].hits == 0
    assert rates["holdout", "legal"].ratio is None


def test_replays_and_contradictory_facts_are_not_samples() -> None:
    task = _task(1, "failed", repairs=("a" * 32,))
    for duplicate in (
        task,
        _task(2, "failed", repairs=task.repairs or ()),
        _task(3, "passed").model_copy(update={"reference": task.reference}),
    ):
        with pytest.raises(ValueError, match="重复"):
            evaluate(_PLAN, (task, duplicate))
    with pytest.raises(ValueError, match="截止"):
        evaluate(_PLAN, (_task(1, "passed", delivered_at=_PLAN.cutoff + 1),))
    with pytest.raises(ValueError, match="早于"):
        _task(1, "passed", delivered_at=299)
    with pytest.raises(ValueError, match="冲突"):
        FollowUp(reference="conflict", course="persistent", defect=False)


def test_complete_batches_still_require_manual_quality_review() -> None:
    tasks = tuple(
        _task(
            i,
            "passed",
            accepted_at=at,
            pilot=i > 1,
            delivered_at=at + 120,
            cost=Cost(
                clarifications=0,
                plan_returns=0,
                discarded=0,
                corrections=0,
                waiting_s=0,
                development_s=30,
                self_check_s=30,
                testing_s=30,
                review_s=30,
            ),
            follow_up=FollowUp(reference=f"check-{i}", defect=False, course="clear"),
        ).model_copy(
            update={
                "probes": (
                    Probe(reference=f"f-{i}", source="fixed", kind="required", error=False),
                    Probe(reference=f"l-{i}", source="fixed", kind="legal", error=False),
                    Probe(reference=f"h-{i}", source="holdout", kind="required", error=i == 3),
                    Probe(reference=f"u-{i}", source="holdout", kind="legal", error=False),
                )
            }
        )
        for i, at in enumerate((100, 300, 300 + _WEEK), start=1)
    )
    result = evaluate(_PLAN, tasks)
    assert result.batches[2].probes["holdout", "required"].hits == 1
    assert result.decision == "manual_review"
