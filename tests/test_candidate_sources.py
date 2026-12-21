"""虚构的决策记录，独立核验来源、消息和多轮返修关联。"""

import json
from dataclasses import replace
from typing import Any

import pytest
from test_capture_feedback import _call
from test_capture_feedback import completed_state as completed_state

from backend.config.settings import GemmaStages
from workbench.agents import Role
from workbench.capture.candidate_records import SourceRun
from workbench.capture.candidate_sources import project_candidates
from workbench.capture.feedback import project_feedback
from workbench.capture.session import alias
from workbench.workflow.intent.task_state import TaskState

_REQUEST = "a" * 32
_KEY = "b" * 32


def _run(*rows: dict[str, Any], resume: bool = False, **outcome: object) -> SourceRun:
    meta = dict(
        version=2,
        request_id=_REQUEST,
        source="resume" if resume else "manual",
        task="虚构验收",
        stages=GemmaStages.all_enabled().model_dump(),
    )
    return SourceRun(
        "2" * 32 if resume else "1" * 32,
        alias(_REQUEST),
        resume,
        json.dumps(meta),
        json.dumps({"label": "unverified", "status": "routed", **outcome}),
        tuple(json.dumps(r) for r in rows),
    )


def _actor(number: int) -> dict[str, str]:
    return dict(
        call=alias(_call(number)), agent_call_id=_call(number), role=Role.BACKEND_DEVELOPER.value
    )


def _source(**changes: object) -> dict[str, Any]:
    return (
        dict(
            event="candidate",
            decision=_KEY,
            stage="g",
            model="gemma4:test",
            candidates=["片段"],
            lengths=[2],
            originals=["片段原文"],
            kind="read",
            label="unverified",
        )
        | changes
    )


def _result(**changes: object) -> dict[str, Any]:
    return (
        dict(
            event="result",
            decision=_KEY,
            called=True,
            status="success",
            schema={},
            messages=[
                dict(role="system", content="约束"),
                dict(role="user", content="  输入\n"),
                dict(role="assistant", content=" []\n"),
            ],
        )
        | changes
    )


def test_uses_do_not_change_original_or_cross_runs() -> None:
    use = dict(event="use", decision=_KEY, action="reread")
    first = _run(_source(), _result(), use, use)
    second = _run(_source(), _result(), resume=True)
    rows = project_candidates([first, second])
    assert rows[0].key != rows[1].key and rows[0].decision == rows[1].decision
    assert rows[0].original == " []\n" and rows[0].result["messages"][1]["content"] == "  输入\n"
    assert rows[0].candidate["originals"] == ["片段原文"]
    assert rows[0].uses == [use, use] and rows[0].signals == ["reread"]
    assert not rows[1].uses and not rows[1].signals


def test_missing_and_invalid_replies_are_distinct_from_skips_and_cache() -> None:
    result = _result(status="failed", reason="service")
    result["messages"].pop()
    [item] = project_candidates([_run(_source(), result, status="error")])
    assert item.original is None and item.signals == ["failed", "missing_output"]
    result["messages"].append(dict(role="assistant", content=" {bad json "))
    result["reason"] = "json"
    [bad] = project_candidates([_run(_source(), result)])
    assert bad.original == " {bad json " and bad.signals == ["failed"]
    assert not project_candidates([_run(_source(), _result(called=False))])
    assert not project_candidates([_run({"event": "skip", "stage": "a", "reason": "cache"})])


@pytest.mark.parametrize(
    "status", ["cancelled", "cancel_requested", "unknown", "incomplete", "interrupted"]
)
def test_uncertain_resume_hides_previous_decisions(status: str) -> None:
    first = _run(_source(), _result())
    second = _run(resume=True, status=status)
    assert project_candidates([first, second]) == []
    assert project_candidates([first, replace(second, outcome=None)]) == []
    assert not project_candidates([_run(_source(), _result(), task_status="unconfirmed")])
    assert not project_candidates([replace(first, metadata='{"version":1}')])


@pytest.mark.parametrize(
    "changed",
    [
        {"source": "evaluation"},
        {"source": "resume"},
        {"is_evaluation": True},
        {"request_id": "c" * 32},
        {"stages": GemmaStages.all_disabled().model_dump()},
        {"version": 2.0},
    ],
)
def test_untrusted_metadata_never_projects(changed: dict[str, Any]) -> None:
    first = _run(_source(), _result())
    with pytest.raises(ValueError):
        project_candidates(
            [replace(first, metadata=json.dumps(json.loads(first.metadata) | changed))]
        )


def test_reject_conflicting_sources_and_incomplete_pairs() -> None:
    first = _run(_source(), _result())
    for runs in [
        [first, first],
        [_run(resume=True)],
        [first, replace(_run(resume=True), alias="0" * 32)],
        [_run(_source(), _result(), _result())],
        [_run(_source(), _source(), _result())],
        [_run(_result(), _source())],
        [_run(_source()), _run(_result(), resume=True)],
        [_run(_source(stage="unknown"), _result())],
        [_run(_source(model="other"), _result())],
        [_run(_source(model="gemma4:cloud"), _result())],
        [_run(_source(is_evaluation=True), _result())],
        [_run(_source(), _result(is_evaluation=True))],
        [_run(_source(), _result(), is_evaluation=True)],
        [_run(_source(role="backend_developer"), _result())],
        [_run(_source(call="e" * 32), _result())],
        [_run(_source(), _result(messages=[{"role": "assistant", "content": "wrong"}]))],
        [replace(first, records=('{"event":"skip","event":"skip"}',))],
    ]:
        with pytest.raises(ValueError):
            project_candidates(runs)


def test_failure_of_a_different_role_is_not_a_model_failure() -> None:
    problem = dict(**_actor(3), status="failed", message="无法完成")
    feedback = dict(receipts=[problem], corrections=[])
    rows = project_candidates(
        [
            _run(
                _source(**_actor(3)),
                _result(),
                _source(decision="e" * 32, **_actor(4)),
                _result(decision="e" * 32),
                status="error",
                feedback=feedback,
            )
        ]
    )
    assert rows[0].signals == ["role_failure"] and rows[0].feedback["receipts"] == [problem]
    assert rows[1].signals == [] and rows[1].feedback["receipts"] == []


def test_trace_corresponding_roles_across_multiple_repair_rounds(
    completed_state: TaskState,
) -> None:
    feedback = project_feedback(completed_state, start=0)
    receipts = feedback["receipts"]
    assert isinstance(receipts, list)
    prior = dict(feedback, receipts=receipts[:3], corrections=[])
    read = dict(event="role", **_actor(4), requests={"tools": {"read_batch": 1}})
    first = _run(_source(**_actor(4)), _result(), read, feedback=prior)
    after = project_feedback(completed_state, start=5)
    second = _run(_source(**_actor(3)), _result(), resume=True, feedback=after)
    original, other = project_candidates([first, second])
    assert original.signals == ["repair"]
    assert [r["task_id"] for r in original.feedback["corrections"]] == [2, 2]
    assert [r["task_id"] for r in other.feedback["corrections"]] == [1]
    assert original.feedback["reads"] == [read] and not other.feedback["reads"]
    assert [r["agent_call_id"] for r in original.feedback["receipts"]] == [
        _call(i) for i in (4, 5, 6, 8, 10)
    ]
    assert original.feedback["receipts"][-1]["handoff"]["root_cause"] == "private-cause"
    fixes = after["corrections"]
    assert isinstance(fixes, list)
    fixes[0]["original_call"] = alias(_call(3))
    with pytest.raises(ValueError):
        project_candidates([first, _run(resume=True, feedback=after)])
