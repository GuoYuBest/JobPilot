"""隔离签收审查回执，关闭原连接后用实际监测接口核对只读投影。"""

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from test_pilot_acceptance import _CHECK
from test_pilot_acceptance import items as items
from test_pilot_acceptance import multiple as multiple
from test_pilot_developer import developer_project as developer_project
from test_pilot_status import _BASE, _HEADERS, _PATH
from test_pilot_workflow import _call, _fake_tester, _retry_request

from workbench.monitor.backend import monitor_api
from workbench.workflow import pilot_review, pilot_workflow
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_review import PilotReviewRun, find_pilot_review
from workbench.workflow.task_store import TaskConflictError, lock_task_store

_PRIVATE = "fixture-private-987"


@pytest.fixture
def reviewer(developer_project: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", lambda: True)
    _fake_tester(monkeypatch, developer_project)
    role = Mock()
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", role)
    return role


def _reply(summary: str, *, status: str = "blocked", wrong_id: bool = False) -> Callable[..., str]:
    def review(
        task_id: str,
        *,
        run: PilotReviewRun,
        on_started: Callable[[], None],
        message: str,
        **_: object,
    ) -> str:
        on_started()
        assert run.task_id == task_id
        assert "missing_runtime | A1,A2" in message and "unconfirmed" in message
        data = run.model_dump()
        if wrong_id:
            data["call_id"] = "f" * 32
        return json.dumps(data | {"status": status, "summary": summary})

    return review


def _read_status(task_id: str) -> str:
    with TestClient(monitor_api.create_app(), base_url=_BASE) as client:
        response = client.get(_PATH, headers=_HEADERS)
    assert response.status_code == 200
    (item,) = response.json()
    assert item["request_id"] == task_id and item["state"] == "blocked"
    assert item["label"] == "只读审查受阻"
    message = item["recovery"]
    assert isinstance(message, str) and 0 < len(message) <= 512
    return message


@pytest.mark.parametrize(
    ("summary", "text", "owner", "technical"),
    [
        ("output_truncated", "输出截断", "宿主", True),
        ("tool_unavailable", "工具不可用", "宿主", True),
        ("evidence_unavailable", "证据不可读", "宿主", True),
        ("missing_test | A2", "测试覆盖不足", "测试 Agent", False),
        ("missing_runtime | A1,A2", "运行证据不足", "宿主", False),
        ("missing_evidence | A1", "验收证据不足", "宿主", False),
        ("unconfirmed", "原因未确认", "宿主", False),
        ("missing_test | A3", "说明已过滤", "宿主", False),
        ("missing_test | A1,A1", "说明已过滤", "宿主", False),
        (f"output_truncated | A2 密钥={_PRIVATE}", "说明已过滤", "宿主", False),
    ],
)
def test_blocked_detail(
    multiple: PilotDeveloperRun,
    reviewer: Mock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    summary: str,
    text: str,
    owner: str,
    technical: bool,
) -> None:
    reviewer.side_effect = _reply(summary)
    result = _call(multiple, checks=[_CHECK])
    assert result["status"] == "review_blocked"
    call_id = result["review"]["run"]["call_id"]
    saved = find_pilot_review(multiple.task_id, call_id=call_id)
    assert saved and saved.block_reason == (summary if technical else None)
    assert saved.block_detail and text in saved.block_detail.describe()
    message = _read_status(multiple.task_id)
    assert text in message and owner in message
    assert "缺少" in message and "验收项" in message
    assert ("满足条件后可续审" if technical else "不可直接续审") in message
    if summary.startswith("missing") and text != "说明已过滤":
        assert summary.split(" | ")[1] in message
    else:
        assert "A2" not in message and "A3" not in message
    if not technical:
        with pytest.raises(TaskConflictError):
            _call(multiple, checks=[_CHECK], review_retry=_retry_request(saved.run))
    reviewer.assert_called_once()
    assert _PRIVATE not in str(result) + caplog.text + message
    for file in [tmp_path / "tasks.sqlite3", *tmp_path.glob("llm.jsonl*")]:
        assert _PRIVATE.encode() not in file.read_bytes()


def test_coverage_gap_and_retry_keep_separate_reasons(
    multiple: PilotDeveloperRun, reviewer: Mock, tmp_path: Path
) -> None:
    reviewer.side_effect = _reply("A1 | 缺少其他验收结论", status="passed")
    result = _call(multiple, checks=[_CHECK])
    assert result["status"] == "review_blocked"
    first = find_pilot_review(multiple.task_id)
    assert first and first.block_reason == "evidence_unavailable"
    assert "逐项核实依据不全" in _read_status(multiple.task_id)
    retry = _retry_request(first.run)
    retry.pop("output_token_budget")
    retry.update(reason="evidence_unavailable", recovery_step="evidence_restored")
    reviewer.side_effect = _reply("missing_test | A2")
    _call(multiple, checks=[_CHECK], review_retry=retry)
    latest = find_pilot_review(multiple.task_id)
    assert latest and latest.retry_of == first.run.call_id
    assert "测试覆盖不足" in _read_status(multiple.task_id)
    assert find_pilot_review(multiple.task_id, call_id=first.run.call_id) == first
    # 模拟已有续审记录、尚无说明列的库。读取不升级，升级不覆盖原技术码或续审关联。
    with lock_task_store() as db:
        db.execute("ALTER TABLE pilot_audit_history DROP COLUMN block_detail")
    path = tmp_path / "tasks.sqlite3"
    before = path.read_bytes()
    assert "历史记录未保存原因，需人工核实" in _read_status(multiple.task_id)
    assert path.read_bytes() == before
    with lock_task_store() as db:
        assert "block_detail" not in pilot_review._review_columns(db)
        pilot_review._ensure_review_history(db)
        assert "block_detail" in pilot_review._review_columns(db)
    previous = find_pilot_review(multiple.task_id, call_id=first.run.call_id)
    current = find_pilot_review(multiple.task_id)
    assert previous and previous.block_reason == "evidence_unavailable"
    assert current and current.retry_of == first.run.call_id and current.block_detail is None


def test_interrupted_only_displays_matching_history(
    multiple: PilotDeveloperRun, reviewer: Mock
) -> None:
    reviewer.side_effect = _reply("tool_unavailable")
    _call(multiple, checks=[_CHECK])
    with lock_task_store() as db:
        db.execute("UPDATE pilot_developer_runs SET state='interrupted'")
    with TestClient(monitor_api.create_app(), base_url=_BASE) as client:

        def read() -> str | None:
            (row,) = client.get(_PATH, headers=_HEADERS).json()
            assert row["state"] == "failed" and row["label"] == "开发已中断"
            value = row["recovery"]
            assert value is None or isinstance(value, str)
            return value

        message = read()
        assert message and "历史审查受阻" in message and "工具不可用" in message
        assert "不可直接续审" in message
        with lock_task_store() as db:
            db.execute("UPDATE pilot_audit_history SET block_reason=NULL,block_detail=NULL")
        assert "历史记录未保存原因，需人工核实" in (read() or "")
        with lock_task_store() as db:
            db.execute("UPDATE pilot_audit_history SET candidate_tree=?", ("b" * 40,))
        assert read() is None


def test_reject_wrong_call_and_rollback_after_update(
    multiple: PilotDeveloperRun, reviewer: Mock
) -> None:
    reviewer.side_effect = _reply("missing_runtime | A1", wrong_id=True)
    assert _call(multiple, checks=[_CHECK])["status"] == "review_unknown"
    before = find_pilot_review(multiple.task_id)
    assert before and before.state == "started" and before.block_detail is None
    with lock_task_store() as db:
        db.execute("""CREATE TRIGGER reject_detail AFTER UPDATE ON pilot_audit_history
            WHEN NEW.block_detail IS NOT NULL
            BEGIN SELECT RAISE(FAIL, 'fixture rollback'); END""")
    report = json.dumps(before.run.model_dump() | {"status": "blocked", "summary": "unconfirmed"})
    with pytest.raises(sqlite3.IntegrityError, match="fixture rollback"):
        pilot_review.record_pilot_review_returned(before.run, report)
    assert find_pilot_review(multiple.task_id) == before
    reviewer.assert_called_once()
