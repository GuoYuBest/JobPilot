"""以隔离的日志事件、采集批次和检索回执核对日常辅助记录。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from test_development import _BACKEND_TASK, _DOCUMENT, _decision, _development_plan

from backend.config.settings import GemmaStages
from workbench.agents import Role
from workbench.capture import sample_store, session
from workbench.knowledge import sources, usage
from workbench.monitor.backend.daily_assist import read_assistance
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.intent.dispatch import DispatchRun
from workbench.workflow.intent.task_state import TaskState
from workbench.workflow.intent.work_plan import RequirementAnalysis
from workbench.workflow.task_store import DevelopmentTask


@pytest.fixture
def sample_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "samples.db"
    monkeypatch.setattr(sample_store, "_get_sample_path", lambda: path)
    return path


@pytest.fixture
def daily_task() -> DevelopmentTask:
    run = DispatchRun(
        agent_call_id=uuid4().hex,
        role=Role.BACKEND_DEVELOPER,
        phase="task",
        task_id=1,
        model=None,
        effort=None,
        escalated=False,
        context_chars=None,
        reused_reads=None,
        eligible_reads=None,
    )
    return DevelopmentTask(
        request_id=uuid4().hex,
        revision=4,
        request=ChatRequest(text="private-original-request"),
        state=TaskState.model_validate_json(
            json.dumps(
                {
                    "status": "unconfirmed",
                    "decision": json.loads(_decision("execution", Role.BACKEND_DEVELOPER)),
                    "document": RequirementAnalysis.model_validate_json(json.dumps(_DOCUMENT))
                    .to_document()
                    .model_dump(),
                    "breakdown": json.loads(_development_plan(_BACKEND_TASK)),
                    "dispatch_runs": [run.model_dump(mode="json")],
                }
            )
        ),
    )


def _event(task: DevelopmentTask, event: str, **fields: object) -> MonitorEvent:
    return MonitorEvent.model_validate_json(
        json.dumps(
            {
                "request_id": task.request_id,
                "event": event,
                "timestamp": datetime.now(UTC).isoformat(),
                "level": "INFO",
                **fields,
            }
        )
    )


def _capture(task: DevelopmentTask, *, bad_call: bool = False) -> None:
    run = uuid4().hex
    decision = uuid4().hex
    call_id = uuid4().hex if bad_call else task.state.dispatch_runs[0].agent_call_id
    assert call_id
    with sample_store.open_samples() as store:
        metadata = json.dumps(
            {
                "version": 2,
                "request_id": task.request_id,
                "task": "private-task",
                "source": "chat",
                "build": None,
                "revision": None,
                "stages": GemmaStages.all_enabled().model_dump(),
            }
        )
        assert store.begin(
            session.alias(task.request_id), run, resume=False, retention_days=30, metadata=metadata
        )
        store.append(
            run,
            json.dumps(
                {
                    "event": "candidate",
                    "agent_call_id": call_id,
                    "role": Role.BACKEND_DEVELOPER,
                    "call": session.alias(call_id),
                    "decision": decision,
                    "stage": "g",
                    "kind": "read",
                    "model": "gemma4:fixture",
                    "candidates": ["private"],
                    "lengths": [7],
                    "label": "unverified",
                }
            ),
        )
        store.append(
            run,
            json.dumps(
                {
                    "event": "result",
                    "decision": decision,
                    "status": "success",
                    "called": True,
                    "lookup": "miss",
                    "tokens": 9,
                    "elapsed_ms": 3,
                    "messages": [
                        {"role": "system", "content": "private-system"},
                        {"role": "user", "content": "private-user"},
                        {"role": "assistant", "content": "private-answer"},
                    ],
                }
            ),
        )
        store.append(run, json.dumps({"event": "skip", "stage": "h", "reason": "no_history"}))
        store.finish(run, json.dumps({"status": "routed", "label": "unverified"}))


def test_gemma_projection_keeps_lookup_separate(
    sample_path: Path, daily_task: DevelopmentTask
) -> None:
    _capture(daily_task)
    other = daily_task.model_copy(update={"request_id": uuid4().hex})
    _capture(other, bad_call=True)
    before = sample_path.read_bytes()
    events = [
        _event(daily_task, "material.read", status="completed", gemma_tokens=9, elapsed_ms=3),
        _event(daily_task, "material.read", before_tokens=13, after_tokens=9),
        _event(daily_task, "material.reread", after_tokens=13),
        _event(daily_task, "material.handoff", before_tokens=6, after_tokens=5),
        _event(daily_task, "retrieval.skip_search_scope"),
        _event(other, "material.read", status="failed", gemma_tokens=99, elapsed_ms=9),
    ]
    data = read_assistance(daily_task, events)
    assert [r.status for r in data.gemma] == [
        "completed",
        "delivered",
        "reread",
        "prepared",
        "skipped",
        "lookup",
        "skipped",
    ]
    assert not data.gemma_incomplete and data.rag_incomplete
    assert data.gemma[0].tokens == 9 and data.gemma[1].before_tokens == 13
    assert data.gemma[-2].lookup == "miss" and data.gemma[-2].tokens is None
    assert data.gemma[-2].role == Role.BACKEND_DEVELOPER
    assert data.gemma[-1].stage == "capture.h.no_history" and data.gemma[-1].lookup is None
    assert "private" not in data.model_dump_json()
    assert sample_path.read_bytes() == before


def test_rag_scopes_and_marks_incomplete(sample_path: Path, daily_task: DevelopmentTask) -> None:
    rid, run = daily_task.request_id, daily_task.state.dispatch_runs[0]
    owner = session.alias(rid + "/" + str(run.agent_call_id))
    start = _event(daily_task, "request.started")
    guide = sources._guides()[0][0]
    usage.record(owner, [], provided=False, trigger="start", result="completed", latency_ms=0)
    usage.record(owner, [guide], provided=True, trigger="failure", result="failed", latency_ms=8)
    usage.record(
        session.alias("other-request" + "/" + str(run.agent_call_id)),
        [guide],
        provided=True,
        trigger="start",
        result="completed",
    )
    usage.record(owner, [guide], provided=True, trigger="manual")
    as_of = datetime.now(UTC)
    usage.record(owner, [], provided=False, trigger="failure", result="completed")
    with closing(sqlite3.connect(usage.home() / "usage.sqlite3")) as db, db:
        db.execute("UPDATE usage SET created=created+60 WHERE created>?", (as_of.timestamp(),))
    end = _event(
        daily_task, "request.finished", timestamp=(as_of + timedelta(seconds=1)).isoformat()
    )
    data = read_assistance(daily_task, [start, end])
    assert data.gemma_incomplete and data.rag_incomplete
    assert [(r.trigger, r.provided, r.result) for r in data.rag] == [
        ("start", False, "completed"),
        ("failure", True, "failed"),
    ]
    assert data.rag[0].latency_ms == 0 and data.rag[0].entries == []
    assert data.rag[1].entries[0].version == guide.version
    assert all(r.adopted is None for r in data.rag)
    assert owner not in data.model_dump_json()
    assert not sample_path.exists()


def test_missing_and_malformed_storage(sample_path: Path, daily_task: DevelopmentTask) -> None:
    data = read_assistance(daily_task, [])
    assert data.gemma_incomplete and data.rag_incomplete
    assert not data.gemma and not data.rag
    assert not sample_path.exists() and not usage.home(create=False).exists()
    sample_path.write_bytes(b"private-archive-error")
    (usage.home() / "usage.sqlite3").write_bytes(b"private-receipt-error")
    measured = _event(daily_task, "material.diff", status="completed", gemma_tokens=3, elapsed_ms=0)
    data = read_assistance(daily_task, [measured])
    assert data.gemma[0].tokens == 3 and data.gemma[0].elapsed_ms == 0
    assert data.gemma_incomplete and data.rag_incomplete
    assert "private" not in data.model_dump_json()
    with pytest.raises(ValueError, match="评测"):
        read_assistance(daily_task.model_copy(update={"is_evaluation": True}), [])
