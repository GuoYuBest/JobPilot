"""模拟可信入口的单次开发、暂停取消和非开发来源隔离。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
import test_development
from test_development import (
    _AUDIT,
    _BACKEND_TASK,
    _DOCUMENT,
    _PASSED,
    _completed,
    _decision,
    _defects,
    _development_plan,
    _set_replies,
)

from backend import config
from backend.config.settings import GemmaStages
from workbench.agents import Role
from workbench.agents.role_agents import invoke_role
from workbench.capture import decisions, sample_store
from workbench.capture.reads import observe_batch
from workbench.capture.session import development_cli
from workbench.evaluation.evaluation_store import evaluate_history
from workbench.logger import shutdown_llm_logging
from workbench.tools.agent_tools import _result
from workbench.tools.read_metrics import current_read_requests
from workbench.workflow.confirm_delivery import confirm_delivery
from workbench.workflow.delivery import DeliveryReceipt
from workbench.workflow.entry import ChatRequest, get_development_task, run_development
from workbench.workflow.intent import role_dispatch
from workbench.workflow.task_decisions import TaskDecision, apply_task_decision

cli_fixture = test_development.cli


@pytest.fixture
def samples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli_fixture: Mock) -> Path:
    path = tmp_path / "samples.db"
    settings = config.get_development_settings()
    assert settings.capture.enabled and settings.capture.stages == GemmaStages.all_enabled()
    monkeypatch.setattr(sample_store, "_get_sample_path", lambda: path)
    monkeypatch.setattr("workbench.capture.session._revision", lambda: None)
    return path


def test_review_repair_and_role_read_coverage(samples: Path, cli_fixture: Mock) -> None:
    _set_replies(
        cli_fixture,
        _decision("execution", Role.BACKEND_DEVELOPER),
        json.dumps(_DOCUMENT),
        _development_plan(_BACKEND_TASK),
        _completed("私有初版"),
        _PASSED,
        _defects(1, review=True),
        _completed("私有修复"),
        _PASSED,
        _AUDIT,
    )

    def simulate(*args: Any, **kwargs: Any) -> str:
        if kwargs.get("phase") in ("task", "repair"):
            role = Role.BACKEND_DEVELOPER
            with decisions.decision("g", ["private-source"], kind="read") as item:
                decisions.invoking()
                item.choose([1])
            sample = current_read_requests()
            assert sample
            target = "workbench/tools/invoice.py:Invoice"
            sample.start_context(role, [(target, 1, 9, "partial")])
            observe_batch(
                samples.parent,
                role,
                [("read_batch", {"items": [target, "README.md"]})],
                [_result("private-source")],
            )
        return invoke_role(*args, **kwargs)

    with development_cli(), patch.object(role_dispatch, "invoke_role", side_effect=simulate):
        result = run_development(ChatRequest(text="私有需求"), execute=True)
    assert result.status == "routed" and result.request_id and cli_fixture.call_count == 9
    assert current_read_requests() is None
    with closing(sqlite3.connect(samples)) as db:
        metadata = json.loads(db.execute("SELECT metadata FROM runs").fetchone()[0])
        outcome = json.loads(db.execute("SELECT outcome FROM runs").fetchone()[0])
        rows = [json.loads(r[0]) for r in db.execute("SELECT record FROM records ORDER BY id")]
    assert outcome["label"] == "unverified" and outcome["status"] == "routed"
    feedback = outcome["feedback"]
    assert feedback["delivery_gap"] is None and feedback["receipts_matched"]
    (correction,) = feedback["corrections"]
    assert correction["round"] == 1 and correction["finding_phase"] == "review"
    calls = [r["call"] for r in rows if r["event"] == "candidate" and r["stage"] == "g"]
    assert calls == [correction["original_call"], correction["repair_call"]]
    roles = [r for r in rows if r.get("call") in calls and r["event"] == "role"]
    assert [r["round"] for r in roles] == [0, 1]
    for row in roles:
        assert row["coverage"]["requests"] == {"partial": 1, "outside": 1}
        assert row["requests"]["tools"] == {"read_batch": 1}
    assert metadata["request_id"] == result.request_id and metadata["task"] == "私有需求"
    assert [r["candidates"] for r in rows if r.get("stage") == "g"] == [["private-source"]] * 2
    assert [r["message"] for r in feedback["receipts"] if r["call"] in calls] == [
        "私有初版",
        "私有修复",
    ]
    assert "invoice.py" not in str(rows)
    log = (samples.parent / "llm.jsonl").read_text(encoding="utf8")
    for value in ("私有初版", "私有修复", "private-source", "invoice.py"):
        assert value not in log
    task = get_development_task(result.request_id)
    assert task and not task.delivery and not outcome["delivery"]
    receipt = DeliveryReceipt(revision=task.revision, commit_id="b" * 40, checked_ids=(1, 2))
    with patch("workbench.workflow.confirm_delivery._check_commit", side_effect=ValueError):
        with pytest.raises(ValueError):
            confirm_delivery(result.request_id, receipt)
    with patch("workbench.workflow.confirm_delivery._check_commit"):
        confirm_delivery(result.request_id, receipt)
    with closing(sqlite3.connect(samples)) as db:
        confirmed = [
            json.loads(row[0]) for row in db.execute("SELECT outcome FROM runs WHERE resume=1")
        ]
    assert len(confirmed) == 1 and confirmed[0]["status"] == "delivery_confirmed"
    assert confirmed[0]["delivery"]["commit_id"] == receipt.commit_id
    assert confirmed[0]["label"] == "unverified" and not confirmed[0]["feedback"]["receipts"]


@pytest.mark.parametrize("damaged_history", [False, True])
def test_delivery_ignores_report_storage_but_not_current_receipts(
    samples: Path, cli_fixture: Mock, damaged_history: bool
) -> None:
    _set_replies(
        cli_fixture,
        _decision("execution", Role.BACKEND_DEVELOPER),
        json.dumps(_DOCUMENT),
        _development_plan(_BACKEND_TASK),
        _completed("模拟开发"),
        _PASSED,
        _AUDIT,
    )
    result = run_development("模拟开发接口", execute=True)
    assert result.status == "routed" and result.request_id
    task = get_development_task(result.request_id)
    assert task is not None
    receipt = DeliveryReceipt(revision=task.revision, commit_id="b" * 40, checked_ids=(1, 2))
    directory = samples.parent
    audit_file = directory / "llm.jsonl"
    audit = audit_file.read_bytes()
    report_file = directory / "evaluation.sqlite3"
    if damaged_history:
        # 已有通过统计也不能补齐当前审批所缺监测凭据。
        report = evaluate_history(directory, include_tasks=True)
        assert report.requests[0].delivery and report.requests[0].delivery.status == "pending"
        rows = [json.loads(line) for line in audit.splitlines()]
        final = rows[-1]
        resumed = final | {"event": "request.resumed", "authorized": True, "message": "继续开发"}
        audit_file.write_bytes(audit + json.dumps(resumed).encode() + b"\n")
        with patch("workbench.workflow.confirm_delivery._check_commit") as commit:
            with pytest.raises(ValueError, match="监测依据"):
                confirm_delivery(result.request_id, receipt)
            # 即使首尾完整，也不借其他调用的审查完成事件补证。
            (review,) = [
                row
                for row in rows
                if row["event"] == "execution.report" and row.get("role") == "code_reviewer"
            ]
            review["agent_call_id"] = "f" * 32
            audit_file.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
            with pytest.raises(ValueError, match="监测依据"):
                confirm_delivery(result.request_id, receipt)
            commit.assert_not_called()
        audit_file.write_bytes(audit)
        report_file.write_bytes(b"damaged")
    with patch("workbench.workflow.confirm_delivery._check_commit"):
        confirm_delivery(result.request_id, receipt)
    saved = get_development_task(result.request_id)
    assert saved and saved.delivery == receipt
    if damaged_history:
        assert report_file.read_bytes() == b"damaged"
    else:
        assert not report_file.exists()
        evaluate_history(directory, include_tasks=True)
        shutdown_llm_logging()
        audit_file.unlink()
        (row,) = evaluate_history(directory, include_tasks=True).requests
        assert row.delivery and row.delivery.status == "confirmed"


def test_only_previously_captured_request_can_record_cancel(
    samples: Path, cli_fixture: Mock
) -> None:
    _set_replies(cli_fixture, _decision("clarify"))
    with development_cli():
        result = run_development(ChatRequest(text="调整接口"))
    assert result.request_id and result.status == "clarify"
    task = get_development_task(result.request_id)
    assert task
    apply_task_decision(task, TaskDecision(action="cancel", expected_revision=task.revision))
    with closing(sqlite3.connect(samples)) as db:
        rows = db.execute("SELECT alias,outcome FROM runs ORDER BY rowid").fetchall()
    assert rows[0][0] == rows[1][0]
    assert [json.loads(r[1])["status"] for r in rows] == ["clarify", "cancelled"]
    assert cli_fixture.call_count == 1


@pytest.mark.parametrize("source", ["unknown", "evaluation", "broken"])
def test_excluded_and_broken_capture_do_not_change_dispatch(
    samples: Path, cli_fixture: Mock, source: str
) -> None:
    _set_replies(cli_fixture, _decision("discussion", Role.BACKEND_DEVELOPER), "仅供讨论")
    with patch.object(sample_store, "open_samples", side_effect=OSError("private")) as op:
        if source == "unknown":
            result = run_development("讨论接口参数")
        else:
            with (
                development_cli(),
                patch(
                    "workbench.workflow.entry.in_evaluation", return_value=source == "evaluation"
                ),
            ):
                result = run_development("讨论接口参数")
        assert op.call_count == int(source == "broken")
    assert result.message == "仅供讨论" and result.status == "routed"
    assert cli_fixture.call_count == 2 and not samples.exists()
