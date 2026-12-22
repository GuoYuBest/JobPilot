"""通过本机接口验证多来源错误合并、原请求关联和只读隔离。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
import test_candidate_review as cli
import test_capture_desktop as desk
import test_issue_store as issues
import test_swe_api as swe
from fastapi.testclient import TestClient
from test_candidate_api import _HEADERS
from test_candidate_api import client as client
from test_candidate_review import path as path
from test_capture_desktop import model as model

from workbench.capture import desktop
from workbench.evaluation import issue_store
from workbench.evaluation.issue_records import Finding, Timeline
from workbench.monitor.backend import case_history, dataset_sources
from workbench.monitor.backend.swe_api import REPORT_NAME, attach_assistance

_RID = "7" * 32
_LIST = "/api/cases"
_TIME = "2026-01-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(issue_store, "issue_path", lambda: tmp_path / "issues.sqlite3")
    monkeypatch.setattr(
        case_history, "attach_assistance", lambda data, root: attach_assistance(data, tmp_path)
    )


def _event(name: str, request: str = _RID, **fields: object) -> dict[str, object]:
    return dict(
        event=name,
        request_id=request,
        level="INFO",
        timestamp=_TIME,
        message="private-text",
        **fields,
    )


def _write(directory: Path, *rows: dict[str, object]) -> None:
    (directory / "llm.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf8"
    )


def test_dataset_preserves_explicit_categories(tmp_path: Path, model: Mock, path: Path) -> None:
    desk._call(
        "report",
        {
            "task": "修复表单",
            "real_task": True,
            "errors": [{"stage": "development", "message": "模拟异常", "category": "batch_read"}],
        },
    )
    event = issues._EVENT.model_copy(
        update={"event": "tool.failed", "tool": "verify_python", "reason": "代码检查未通过"}
    )
    issue_store.save_case(issues._case(result="error", timeline=Timeline(events=(event,))))
    data = dataset_sources.inventory(tmp_path, tmp_path)
    assert data.excluded == 0 and data.topics == {"batch_read": 1, "python_check": 1}
    assert "categories" not in str(case_history.read_history(tmp_path))
    model.assert_not_called()


def _report(directory: Path, **case: Any) -> None:
    report = swe._REPORT | {"cases": [swe._CASE | {"id": "JP-005"} | case]}
    (directory / REPORT_NAME).write_text(json.dumps(report), encoding="utf8")


def _get(browser: TestClient, key: str | None = None) -> dict[str, Any]:
    response = (
        browser.post(_LIST + "/detail", headers=_HEADERS, json={"id": key})
        if key
        else browser.get(_LIST, headers=_HEADERS)
    )
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert "private" not in response.text
    data = response.json()
    assert isinstance(data, dict)
    return data


def test_archive_trace_and_issue_merge(client: TestClient, tmp_path: Path) -> None:
    _write(
        tmp_path,
        _event("request.started"),
        _event("tool.failed"),
        _event("tool.failed"),
        _event("execution.report", status="failed"),
        _event("request.finished", status="error"),
    )
    failed = swe._DETAIL | {"status": "failed"}
    traced = swe._TRACED | {
        "request_id": _RID,
        "status": "error",
        "reason": "private",
        "tool_trace": [swe._TURN | {"responses": [swe._RESPONSE | {"tools": [failed]}]}],
    }
    _report(tmp_path, platform=traced)
    issue = issues._case(
        case="JP-005",
        round_id=swe._REPORT["id"],
        result="error",
        timeline=Timeline(
            events=(issues._EVENT.model_copy(update={"event": "tool.failed"}),),
            findings=(Finding(source="failure", message="private"),),
        ),
    )
    issue_store.save_case(issue)
    [row] = _get(client)["items"]
    assert "JP-005" in row["title"] and row["origin"] == "evaluation" and row["request_id"] == _RID
    assert row["round_id"] == swe._REPORT["id"]
    assert _get(client)["items"] == [row]
    data = _get(client, row["id"])
    assert data["version"] == row["version"] and data["outcome"] == "error"
    events = [e["event"] for e in data["events"]]
    assert events.count("tool.failed") == 2 and "issue.failure" in events
    assert not data["samples"] and not data["training_json"] and not data["rag_document"]
    assert data.get("auto_draft") is None
    response = client.post(
        _LIST + "/review",
        headers=_HEADERS,
        json={
            "action": "dismiss",
            "id": row["id"],
            "version": row["version"],
            "reviewer": "甲",
            "verification": "无",
        },
    )
    assert response.status_code == 422 and cli._call("list")["count"] == 0
    assert issue_store.list_cases() == [(issue, "pending")]


def test_unbound_arms_and_successful_intermediate_failure(
    client: TestClient, tmp_path: Path
) -> None:
    failed = swe._RESULT | {"request_id": None, "status": "unresolved", "fixed": 0}
    _report(tmp_path, platform=failed, direct=failed)
    rows = _get(client)["items"]
    assert len(rows) == 2 and len({r["id"] for r in rows}) == 2
    for row in rows:
        assert row["request_id"] is None and _get(client, row["id"])["outcome"] == "unresolved"
    _report(tmp_path, platform=swe._RESULT | {"request_id": _RID})
    assert not _get(client)["items"]
    _write(tmp_path, _event("codex.timeout"), _event("request.finished", status="routed"))
    [row] = _get(client)["items"]
    assert "JP-005" in row["title"] and _get(client, row["id"])["outcome"] == "resolved"
    (tmp_path / REPORT_NAME).unlink()
    assert (
        client.post(_LIST + "/detail", headers=_HEADERS, json={"id": row["id"]}).status_code == 404
    )


def test_standalone_log_interrupted_and_unknown(client: TestClient, tmp_path: Path) -> None:
    _write(
        tmp_path,
        _event("request.cancelled"),
        _event("gemma.requested"),
        _event("request.paused"),
        _event("material.reread"),
        _event("retrieval.no_match"),
    )
    assert _get(client) == {"items": [], "invalid": 0}
    _write(
        tmp_path,
        _event("log.unavailable", "-"),
        _event("config.failed", "-"),
        _event("config.failed", "-"),
        _event("codex.requested", stage="intent"),
        _event("codex.timeout"),
    )
    with (tmp_path / "llm.jsonl").open("a") as stream:
        stream.write("bad\n")
    (tmp_path / REPORT_NAME).write_text("broken")
    data = _get(client)
    assert data["incomplete"] and len(data["items"]) == 4
    assert len({r["id"] for r in data["items"]}) == 4
    [bound] = [r for r in data["items"] if r["request_id"]]
    assert bound["stage"] == "intent" and bound["origin"] == "monitor"
    detail = _get(client, bound["id"])
    assert detail["outcome"] == "unknown" and detail.get("auto_draft") is None


def test_daily_case_preserves_id_and_adds_missing_event(client: TestClient, tmp_path: Path) -> None:
    cli._capture(None)
    [daily] = _get(client)["items"]
    original_draft = _get(client, daily["id"])["auto_draft"]
    _write(tmp_path, _event("codex.warning", cli._RID))
    [row] = _get(client)["items"]
    assert row["id"] == daily["id"] and row["origin"] == "workbench"
    assert row["version"] == daily["version"]
    assert row["event_count"] == daily["event_count"] + 1
    detail = _get(client, row["id"])
    assert row["version"] == detail["version"] and detail["events"][0]["event"] == "codex.warning"
    assert detail["auto_draft"] == original_draft
    with patch.object(case_history, "iter_history", side_effect=OSError):
        data = _get(client)
        assert data["incomplete"] and data["items"] == [daily]


def test_daily_truncation_visible(client: TestClient, tmp_path: Path, path: Path) -> None:
    cli._capture(None)
    with closing(sqlite3.connect(path)) as db, db:
        outcome = json.loads(db.execute("SELECT outcome FROM runs").fetchone()[0])
        outcome["incidents"]["gap"] = False
        db.execute("UPDATE runs SET outcome=?", (json.dumps(outcome),))
    _write(tmp_path, *[_event("codex.warning", cli._RID)] * 514)
    [row] = _get(client)["items"]
    events = _get(client, row["id"])["events"]
    assert row["event_count"] == len(events) == 513
    assert events[-1]["event"] == "capture.gap"


def test_gp_action_failure_without_failed_outcome(client: TestClient, tmp_path: Path) -> None:
    gp = swe._GP | {"actions": [swe._ACTION | {"failed": 1}]}
    case = swe._GP_CASE | {"platform": swe._GP_RESULT | {"gp": gp}, "direct": None}
    (tmp_path / REPORT_NAME).write_text(json.dumps(swe._GP_REPORT | {"cases": [case]}))
    [row] = _get(client)["items"]
    assert row["event_count"] == 1 and "GP-002" in row["title"]
    assert _get(client, row["id"])["outcome"] == "resolved"
    _write(tmp_path, _event("tool.failed", row["request_id"]))
    [merged] = _get(client)["items"]
    assert merged["id"] == row["id"] and merged["event_count"] == 1


def test_gp_repair_without_other_failure(client: TestClient, tmp_path: Path) -> None:
    case = swe._GP_CASE | {"direct": None}
    report = swe._GP_REPORT | {"cases": [case]}
    (tmp_path / REPORT_NAME).write_text(json.dumps(report))
    assert not _get(client)["items"]
    case["platform"] = swe._GP_RESULT | {"gp": swe._GP | {"repair_rounds": 1}}
    (tmp_path / REPORT_NAME).write_text(json.dumps(report))
    [row] = _get(client)["items"]
    detail = _get(client, row["id"])
    assert detail["outcome"] == "resolved" and detail["events"][0]["event"] == "evaluation.repair"
    rid = row["request_id"]
    _write(tmp_path, _event("agent.defects", rid), _event("agent.repair.completed", rid))
    [merged] = _get(client)["items"]
    assert merged["event_count"] == 1 and merged["id"] == row["id"]
    _write(tmp_path, _event("agent.repair.completed", rid))
    assert _get(client, row["id"])["events"][0]["event"] == "agent.repair.completed"


def test_failed_assistance_in_resolved_trial(client: TestClient, tmp_path: Path) -> None:
    report = swe._benefit_round(
        tmp_path,
        "swe-example",
        exclusive=True,
        total=500,
        tools=[("file_read", 100)],
        case="JP-005",
    )
    (tmp_path / REPORT_NAME).write_text(report.model_dump_json(), encoding="utf8")
    path = tmp_path / report.id / "JP-005-platform" / "metrics.json"
    metrics = json.loads(path.read_text("utf8"))
    metrics["gemma_usage"]["stages"][1]["failures"] = 1
    metrics["gemma_usage"]["code_selected"] = 0
    path.write_text(json.dumps(metrics), encoding="utf8")
    [row] = _get(client)["items"]
    assert _get(client, row["id"])["events"][0]["event"] == "retrieval.locate"
    _write(tmp_path, _event("retrieval.locate", row["request_id"], status="failed", elapsed_ms=1))
    [merged] = _get(client)["items"]
    assert merged["event_count"] == 1


def test_issue_only_and_corrupt_sibling(client: TestClient, tmp_path: Path) -> None:
    issue_store.save_case(
        issues._case(timeline=Timeline(findings=(Finding(source="review", message="private"),)))
    )
    with closing(sqlite3.connect(issue_store.issue_path())) as db, db:
        db.execute(
            "INSERT INTO issues VALUES (?,?,?,?,?)", ("b" * 32, "swe-other", "JP-002", "{}", "keep")
        )
    data = _get(client)
    assert data["incomplete"]
    [row] = data["items"]
    assert row["time"] is None and _get(client, row["id"])["events"][0]["event"] == "issue.review"


def test_desktop_failure_without_sample(model: Mock, tmp_path: Path) -> None:
    with patch.object(desktop, "_freeze", side_effect=ValueError("private")):
        desk._call("start", desk._TASK, deny=True)
    assert not model.called and not (tmp_path / "samples.db").exists()
    with patch("sys.argv", ["desktop", "incident", "--kind", "tool"]):
        desktop.main()
    listing = case_history.read_history(tmp_path)
    assert {row["title"] for row in listing["items"]} == {
        "桌面 Codex 工具调用失败",
        "桌面 Codex 采集未完成",
    }
    assert all(row["origin"] == "desktop" and row["request_id"] is None for row in listing["items"])
    assert cli._call("list")["count"] == 0
    with patch.object(desktop, "in_evaluation", return_value=True), pytest.raises(ValueError):
        desktop._incident("test")
    assert case_history.read_history(tmp_path) == listing
    with patch.object(desktop, "configure_llm_logging"), pytest.raises(RuntimeError):
        desktop._incident("test")
