"""用临时库、模拟响应、同源 HTTP 请求验证采集、复盘、撤销及隔离。"""

import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
import test_candidate_review as cli
import test_capture_desktop as desk
from fastapi.testclient import TestClient
from test_candidate_api import _HEADERS, _ORIGIN
from test_candidate_api import client as client
from test_candidate_review import path as path
from test_capture_desktop import model as model
from test_capture_retrieval import _reply

from backend.config import DevelopmentLogSettings
from backend.config.settings import CaptureSettings
from workbench.agents import Role
from workbench.capture import case_events, cases, sample_store
from workbench.capture.session import alias, capture_request, development_cli
from workbench.evaluation import issue_store
from workbench.knowledge.sources import catalog
from workbench.logger import (
    agent_call_context,
    configure_llm_logging,
    log_event,
    request_context,
    shutdown_llm_logging,
)
from workbench.monitor.backend import monitor_api

_LIST = "/api/cases"


@pytest.fixture(autouse=True)
def _isolate_issues(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(issue_store, "issue_path", lambda: tmp_path / "issues.sqlite3")


_DETAIL = _LIST + "/detail"
_REVIEW = _LIST + "/review"
_DRAFT: dict[str, Any] = {
    "author": "Ａ",
    "symptom": "结果格式错误",
    "cause": "字段缺失",
    "fix": "补充字段",
    "limits": "仅适用同一格式",
    "evidence": "模拟检查通过",
    "rag": True,
    "real_task": True,
    "sample_id": None,
}
_APPROVE = {
    "action": "approve",
    "reviewer": "乙",
    "verification": "已核对证据",
    "real_task": True,
    "independent": True,
}


def _edit(
    browser: TestClient, row: dict[str, Any], data: dict[str, Any], code: int = 200
) -> dict[str, Any]:
    result = browser.post(_REVIEW, json={"id": row["id"], "version": row["version"], **data})
    assert result.status_code == code, result.text
    assert result.headers["cache-control"] == "no-store"
    value = result.json()
    assert isinstance(value, dict)
    return value


def test_dual_conversion_and_revoke(client: TestClient) -> None:
    client.headers.update(_HEADERS)
    cli._capture("private-broken")
    [item] = client.get(_LIST).json()["items"]
    key = {"id": item["id"]}
    detail = client.post(_DETAIL, json=key).json()
    assert "private" not in str(detail)
    [sample] = detail["samples"]
    draft = _DRAFT | {"sample_id": sample["id"]}
    save = {"action": "save", "draft": draft}
    _edit(client, item, save, 422)
    proposal = cli._propose()
    approved = cli._call("verify", sample["id"], body={**cli._PASS, "version": proposal["version"]})
    _edit(client, item, save, 409)
    [current] = client.get(_LIST).json()["items"]
    _edit(
        client,
        current,
        {"action": "save", "draft": draft | {"sample_id": "f" * 32 + "." + "e" * 32}},
        422,
    )
    review = _edit(client, current, save)
    assert (
        review["status"] == "review" and not review["training_json"] and not review["rag_document"]
    )
    _edit(client, current, save, 409)
    for bad in ({"reviewer": "a"}, {"independent": False}, {"real_task": False}):
        _edit(client, review, {**_APPROVE, **bad}, 422)
    ready = _edit(client, review, _APPROVE)
    assert ready["status"] == "ready"
    assert json.loads(ready["training_json"]) == cli._call("show", sample["id"], "--messages")
    assert "private-broken" not in ready["training_json"]
    assert "private" not in ready["rag_document"] and "补充字段" in ready["rag_document"]
    cli._call(
        "reject",
        sample["id"],
        body={"version": approved["version"], "reviewer": "丙", "reason": "修正有误"},
    )
    fresh = client.post(_DETAIL, json=key).json()
    assert fresh["status"] == "pending" and fresh["draft"] is None
    assert fresh["training_json"] is None and fresh["rag_document"] is None
    _edit(client, ready, save, 409)


def test_observe_and_rag(client: TestClient, path: Path) -> None:
    cli._capture(None, excluded=True)
    assert not path.exists()
    cli._capture(None)
    assert client.get(_LIST).status_code == 403
    client.headers.update(_HEADERS)
    assert client.get(_LIST + "?path=x").status_code == 400
    assert client.post(_DETAIL, json={"id": "a" * 32, "source": "other"}).status_code == 422
    assert (
        client.post(
            _REVIEW, content=" " * 32769, headers={"content-type": "application/json"}
        ).status_code
        == 413
    )
    [row] = client.get(_LIST).json()["items"]
    _edit(client, row, _APPROVE, 409)
    for invalid in (
        {"cause": ""},
        {"fix": "JP-005"},
        {"author": "a" * 81},
        {"evidence": "token=private"},
        {"real_task": False},
        {"rag": 1},
        {"fix": "a\nb"},
    ):
        _edit(client, row, {"action": "save", "draft": _DRAFT | invalid}, 422)
    watching = _edit(
        client,
        row,
        {"action": "save", "draft": _DRAFT | {"rag": False, "cause": "", "real_task": False}},
    )
    assert watching["status"] == "observing"
    _edit(client, watching, _APPROVE, 409)
    review = _edit(client, watching, {"action": "save", "draft": _DRAFT})
    ready = _edit(client, review, _APPROVE)
    assert ready["rag_document"] and ready["training_json"] is None
    dismissed = _edit(
        client, ready, {"action": "dismiss", "reviewer": "乙", "verification": "过期"}
    )
    assert dismissed["status"] == "dismissed" and dismissed["rag_document"] is None
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE runs SET updated_at=0")
    assert client.get(_LIST).json() == {"items": [], "invalid": 0}
    assert client.post(_DETAIL, json={"id": row["id"]}).status_code == 404
    with sample_store.open_samples() as store:
        store.prune(30)
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("SELECT * FROM case_files").fetchall()


def test_host_failure_draft_keeps_original_case_and_does_not_infer_fix(
    client: TestClient, path: Path
) -> None:
    client.headers.update(_HEADERS)
    cli._capture(None)
    [original] = client.get(_LIST).json()["items"]
    cli._capture(None, resume=True)
    with closing(sqlite3.connect(path)) as db, db:
        (raw,) = db.execute("SELECT outcome FROM runs WHERE resume=1").fetchone()
        outcome = json.loads(raw) | {
            "status": "unavailable",
            "task_status": "blocked",
            "stop_reason": "preflight_unverified",
            "feedback": {
                "receipts": [
                    {
                        "phase": "test",
                        "role": "test_engineer",
                        "status": "completed",
                        "passed": True,
                        "proof": {"is_confirmed": True, "tests_passed": 19},
                        "message": "private-unverified-conclusion",
                    }
                ],
                "corrections": [],
            },
        }
        db.execute("UPDATE runs SET outcome=? WHERE resume=1", (json.dumps(outcome),))
    [row] = client.get(_LIST).json()["items"]
    assert row["id"] == original["id"] and row["request_id"] == cli._RID
    detail = client.post(_DETAIL, json={"id": row["id"]}).json()
    assert client.post(_DETAIL, json={"id": row["id"]}).json() == detail
    assert "private" not in str(detail)
    auto = detail["auto_draft"]
    assert auto == {
        "symptom": "宿主未能核实开工测试与首处生产改动的先后",
        "evidence": {
            "event": "capture.preflight_unverified",
            "stage": "preflight",
            "time": None,
            "role": None,
        },
        "impact": "任务受阻",
        "root_cause": "待核实",
        "fix": "待核实",
        "retest": "待核实",
        "evidence_gap": True,
    }
    assert any(
        all(event[k] == v for k, v in auto["evidence"].items()) for event in detail["events"]
    )
    assert detail["status"] == "pending" and detail["draft"] is None
    assert detail["repair_assessment"] == "evidence_pending"
    assert detail["training_json"] is None and detail["rag_document"] is None
    _edit(client, row, _APPROVE, 409)
    assert not any(entry.origin in ("case", "repair") for entry in catalog()[0])
    assert cli._call("list", "--state", "approved")["count"] == 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM case_files").fetchone() == (0,)


def test_assessment_reports_confirmed_preflight_blocker_without_changing_case(
    client: TestClient, path: Path
) -> None:
    client.headers.update(_HEADERS)
    cli._capture(None)
    [original] = client.get(_LIST).json()["items"]
    cli._capture(None, resume=True)
    with closing(sqlite3.connect(path)) as db, db:
        (raw,) = db.execute("SELECT outcome FROM runs WHERE resume=1").fetchone()
        outcome = json.loads(raw) | {
            "status": "unavailable",
            "task_status": "blocked",
            "stop_reason": "preflight_unsupported",
        }
        db.execute("UPDATE runs SET outcome=? WHERE resume=1", (json.dumps(outcome),))
    [row] = client.get(_LIST).json()["items"]
    assert row["id"] == original["id"] and row["request_id"] == cli._RID
    detail = client.post(_DETAIL, json={"id": row["id"]}).json()
    assert client.post(_DETAIL, json={"id": row["id"]}).json() == detail
    assert detail["status"] == "pending" and detail["draft"] is None
    assert detail["repair_assessment"] == "workbench_blocker"
    assert detail["auto_draft"]["evidence"]["event"] == "capture.preflight_unsupported"
    assert detail["auto_draft"]["evidence"]["stage"] == "preflight_admission"
    assert detail["auto_draft"]["root_cause"] == "待核实"
    assert detail["training_json"] is None and detail["rag_document"] is None
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM case_files WHERE review IS NOT NULL"
        ).fetchone() == (0,)


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("test_failure_proof", "business_defect"),
        ("test_verified_proof", "business_defect"),
        ("review", "business_defect"),
        ("unsigned_test", "evidence_pending"),
        ("unconfirmed", "evidence_pending"),
        ("unmatched", "evidence_pending"),
        ("wrong_target", "evidence_pending"),
        ("missing_evidence", "evidence_pending"),
        ("later_failure", "evidence_pending"),
        ("unknown_result", "evidence_pending"),
        ("invalid_receipt", "evidence_pending"),
        ("monitor_interrupted", "evidence_pending"),
        ("completed", None),
    ],
)
def test_assessment_requires_current_paired_defect_finding(
    client: TestClient, path: Path, case: str, expected: str | None
) -> None:
    client.headers.update(_HEADERS)
    cli._capture(None)
    call = "d" * 32
    proof = {
        "is_confirmed": case != "unconfirmed",
        "diff_read": True,
        "review_complete": True,
        "has_test_failure": case not in ("review", "unsigned_test", "test_verified_proof"),
        "has_verified": case == "test_verified_proof",
    }
    finding: dict[str, Any] = {
        "call": alias(call),
        "agent_call_id": call,
        "task_id": None if case == "review" else 2,
        "role": "code_reviewer" if case == "review" else "test_engineer",
        "phase": "review" if case == "review" else "test",
        "status": "defects",
        "proof": proof,
        "review": "defects" if case == "review" else None,
        "passed": False,
        "defects": [
            {
                "task_id": 2 if case == "wrong_target" else 1,
                "problem": "模拟缺陷",
                "evidence": "" if case == "missing_evidence" else "定位到原开发项",
            }
        ],
    }
    outcome: dict[str, Any] = {
        "status": "clarify",
        "task_status": "waiting_confirmation",
        "stop_reason": "repair_limit",
        "feedback": {
            "receipts_matched": case != "unmatched",
            "receipts": [finding],
            "corrections": [],
        },
    }
    if case in ("unknown_result", "invalid_receipt", "monitor_interrupted"):
        outcome.update(status="error", task_status="unconfirmed", stop_reason=case)
    elif case == "later_failure":
        later_call = "e" * 32
        outcome["feedback"]["receipts"].append(
            finding
            | {
                "status": "failed",
                "agent_call_id": later_call,
                "call": alias(later_call),
            }
        )
    elif case == "completed":
        outcome.update(status="routed", task_status="completed", stop_reason=None)
    with closing(sqlite3.connect(path)) as db, db:
        (raw,) = db.execute("SELECT outcome FROM runs").fetchone()
        db.execute("UPDATE runs SET outcome=?", (json.dumps(json.loads(raw) | outcome),))
    [row] = client.get(_LIST).json()["items"]
    detail = client.post(_DETAIL, json={"id": row["id"]}).json()
    assert detail.get("repair_assessment") == expected
    if expected is None:
        assert "repair_assessment" not in detail
    assert detail["auto_draft"]["root_cause"] == "待核实"
    assert "定位到原开发项" not in str(detail) and "模拟缺陷" not in str(detail)


def test_proposed_gemma_correction_alone_does_not_create_failure_draft(client: TestClient) -> None:
    client.headers.update(_HEADERS)
    cli._capture("[]")
    assert client.get(_LIST).json() == {"items": [], "invalid": 0}
    cli._propose()
    [row] = client.get(_LIST).json()["items"]
    detail = client.post(_DETAIL, json={"id": row["id"]}).json()
    assert [event["event"] for event in detail["events"] if event["event"] != "capture.gap"] == [
        "gemma.correction"
    ]
    assert detail["auto_draft"] is None


@pytest.mark.parametrize("has_terminal_receipt", [True, False])
def test_draft_prefers_current_stop_over_earlier_tool_failure(
    client: TestClient, path: Path, has_terminal_receipt: bool
) -> None:
    client.headers.update(_HEADERS)
    cli._capture(None)
    cli._capture(None, resume=True)
    earlier = {
        "status": "routed",
        "incidents": {
            "events": [
                {
                    "timestamp": "2026-01-01T12:00:00Z",
                    "level": "WARNING",
                    "event": "retrieval.skip_search_failed",
                    "request_id": cli._RID,
                }
            ],
            "gap": False,
        },
        "feedback": {
            "corrections": [],
            "receipts": [{"phase": "task", "role": "backend_developer", "status": "failed"}],
        },
    }
    terminal = {
        "phase": "test",
        "role": "test_engineer",
        "status": "blocked",
        "message": "private-unverified-conclusion",
    }
    current = {
        "status": "unavailable",
        "task_status": "blocked",
        "incidents": {"events": [], "gap": False},
        "feedback": {
            "corrections": [],
            "receipts": [terminal] if has_terminal_receipt else [],
        },
    }
    with closing(sqlite3.connect(path)) as db, db:
        for resumed, fields in enumerate((earlier, current)):
            (raw,) = db.execute("SELECT outcome FROM runs WHERE resume=?", (resumed,)).fetchone()
            updated = json.dumps(json.loads(raw) | fields)
            db.execute("UPDATE runs SET outcome=? WHERE resume=?", (updated, resumed))
    [row] = client.get(_LIST).json()["items"]
    detail = client.post(_DETAIL, json={"id": row["id"]}).json()
    draft = detail["auto_draft"]
    assert detail["request_id"] == cli._RID and detail["status"] == "pending"
    assert detail["rag_document"] is None and detail["training_json"] is None
    assert any(event["event"] == "retrieval.skip_search_failed" for event in detail["events"])
    assert draft["evidence"]["event"] == (
        "receipt.failed" if has_terminal_receipt else "capture.failure"
    )
    assert draft["evidence"]["stage"] == ("test" if has_terminal_receipt else None)
    assert draft["impact"] == "任务受阻" and draft["root_cause"] == "待核实"
    assert "private" not in str(draft)


def test_old_unverified_source_does_not_create_case(client: TestClient, path: Path) -> None:
    client.headers.update(_HEADERS)
    cli._capture(None)
    [row] = client.get(_LIST).json()["items"]
    with closing(sqlite3.connect(path)) as db, db:
        (raw,) = db.execute("SELECT metadata FROM runs").fetchone()
        db.execute("UPDATE runs SET metadata=?", (json.dumps(json.loads(raw) | {"version": 1}),))
    assert client.get(_LIST).json() == {"items": [], "invalid": 0}
    assert client.post(_DETAIL, json={"id": row["id"]}).status_code == 404


def test_daily_workbench_procedure_from_structured_events(path: Path) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=path.parent))
    try:
        with (
            request_context(cli._RID),
            development_cli(),
            capture_request(CaptureSettings(), cli._RID, resume=False, excluded=False) as scope,
        ):
            assert scope
            scope.begin(resume=False, chat=False, build="a" * 16, task="private-task")
            log_event("request.started", "开始", entry="manual", build_id="a" * 16)
            with agent_call_context(cli._RID, Role.BACKEND_DEVELOPER):
                for _ in range(2):
                    log_event(
                        "tool.failed",
                        "private-message",
                        level=logging.ERROR,
                        role=Role.BACKEND_DEVELOPER,
                        tool="dynamic_tool_call",
                        tool_name="verify_python",
                        failure_reason="代码检查未通过",
                    )
            log_event("request.finished", "结束", status="error")
            scope.finalize("error", None, 0)
    finally:
        shutdown_llm_logging()
    (entry,) = [e for e in catalog()[0] if e.origin == "procedure"]
    assert "日常 1 个请求" in entry.source and "private" not in entry.model_dump_json()


@pytest.mark.parametrize("signal", ["timeout", "warning", "ordinary"])
def test_mid_task_failure_survives_log_rotation(path: Path, signal: str) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=path.parent))
    try:
        with (
            request_context(cli._RID),
            development_cli(),
            capture_request(CaptureSettings(), cli._RID, resume=False, excluded=False) as scope,
        ):
            assert scope
            scope.begin(resume=False, chat=False, build="a" * 16, task="private-task")
            log_event("request.started", "开始", entry="manual", build_id="a" * 16)
            for _ in range(129):
                log_event("codex.requested", "请求", stage="intent")
            if signal == "timeout":
                log_event(
                    "codex.timeout", "private-message", level=logging.WARNING, elapsed_ms=300000
                )
            elif signal == "warning":
                log_event("codex.warning", "private-message", level=logging.WARNING)
            else:
                log_event("retrieval.no_match", "private-message", level=logging.WARNING)
            log_event("request.finished", "结束", status="routed")
            scope.finalize("routed", None, 0)
    finally:
        shutdown_llm_logging()
    with patch.object(case_events, "get_llm_log_directory", return_value=path.parent):
        with closing(sqlite3.connect(path)) as db, db:
            raw = db.execute("SELECT outcome FROM runs").fetchone()[0]
            assert "private" not in raw
            outcome = json.loads(raw)
            del outcome["incidents"]
            new = cases.list_cases()
            if signal == "ordinary":
                assert new == {"items": [], "invalid": 0}
            else:
                [row] = new["items"]
                assert row["title"] == (
                    "Codex CLI 调用超时" if signal == "timeout" else "Codex 报告非致命错误"
                )
                assert row["stage"] == "intent"
            db.execute("UPDATE runs SET outcome=?", (json.dumps(outcome),))
        original_db = path.read_bytes()
        legacy = cases.list_cases()
        assert [r["title"] for r in legacy["items"]] == [r["title"] for r in new["items"]]
        if signal != "ordinary":
            detail = cases.process_case(cases.CaseDetail(id=legacy["items"][0]["id"]))
            draft = detail["auto_draft"]
            if signal == "timeout":
                assert draft["evidence"]["event"] == "codex.timeout" and draft["evidence_gap"]
                assert draft["impact"] == "待核实"
            else:
                assert draft is None
        assert path.read_bytes() == original_db
        if signal != "ordinary":
            saved = cases.process_case(
                cases.CaseAction.model_validate(
                    {
                        "id": detail["id"],
                        "action": "save",
                        "version": detail["version"],
                        "draft": _DRAFT,
                    }
                )
            )
            assert saved["events"] == detail["events"]
    if signal != "ordinary":
        with patch.object(case_events, "iter_history", side_effect=AssertionError):
            reread = cases.process_case(cases.CaseDetail(id=saved["id"]))
            assert reread == saved


def test_case_reads_never_initialize_or_migrate_sample_storage(path: Path) -> None:
    assert cases.list_cases() == {"items": [], "invalid": 0}
    assert not path.exists()
    cli._capture(None)
    [row] = cases.list_cases()["items"]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE case_files")
    original_db = path.read_bytes()
    assert cases.list_cases()["items"] == [row]
    assert cases.process_case(cases.CaseDetail(id=row["id"]))["version"] == row["version"]
    assert path.read_bytes() == original_db


def test_bad_source_does_not_hide_valid_case(client: TestClient, path: Path) -> None:
    cli._capture(None)
    with closing(sqlite3.connect(path)) as db, db:
        meta = json.loads(db.execute("SELECT metadata FROM runs").fetchone()[0])
        for i, invalid in enumerate(([], ["private"], {"task": "private"})):
            request = str(i) * 32
            db.execute(
                "INSERT INTO runs SELECT ?,?,0,?,started_at,updated_at,outcome "
                "FROM runs WHERE alias=?",
                (
                    request,
                    alias(request),
                    json.dumps(meta | {"request_id": request, "task": invalid}),
                    alias(cli._RID),
                ),
            )
        damaged = {
            "feedback": {"receipts": ["damaged"], "corrections": []},
            "status": "routed",
            "label": "unverified",
        }
        request = "d" * 32
        db.execute(
            "INSERT INTO runs SELECT ?,?,0,?,started_at,updated_at,? FROM runs WHERE alias=?",
            (
                request,
                alias(request),
                json.dumps(meta | {"request_id": request}),
                json.dumps(damaged),
                alias(cli._RID),
            ),
        )
    response = client.get(_LIST, headers=_HEADERS)
    assert response.status_code == 200 and response.json()["invalid"] == 4
    [row] = response.json()["items"]
    assert row["request_id"] == cli._RID


def test_desktop_report_is_not_a_model_call(model: Mock) -> None:
    error = {"stage": "test", "message": "模拟开发测试失败"}
    body = {"task": "修复模拟表单", "real_task": True, "errors": [error]}
    desk._call("report", body | {"task": "JP-005"}, deny=True)
    desk._call("report", body | {"real_task": False}, deny=True)
    result = desk._call("report", body)
    desk._call("report", body, deny=True)
    [item] = cases.list_cases()["items"]
    assert result["id"] == item["id"] and item["origin"] == "desktop"
    assert "模拟开发测试失败" not in str(item)
    detail = cases.process_case(cases.CaseDetail(id=item["id"]))
    assert detail["events"][0]["message"] == error["message"]
    assert detail["auto_draft"]["evidence"]["stage"] == "test"
    assert error["message"] not in str(detail["auto_draft"])
    assert not model.called and cli._call("list")["count"] == 0
    model.return_value = _reply("[1]")
    finish = desk._start()
    assert len(cases.list_cases()["items"]) == 1
    desk._call("finish", finish | {"errors": [error]})
    assert len(cases.list_cases()["items"]) == 2
    assert model.call_count == 1 and cli._call("list")["count"] == 1


def test_custom_log_service_cannot_open_cases(tmp_path: Path) -> None:
    with (
        patch.object(sample_store, "_connect") as connect,
        TestClient(monitor_api.create_app(tmp_path), base_url=_ORIGIN, headers=_HEADERS) as browser,
    ):
        assert browser.get(_LIST).status_code == 503
        assert browser.post(_DETAIL, json={"id": "f" * 32}).status_code == 503
        connect.assert_not_called()
