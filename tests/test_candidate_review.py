"""临时库联测真实采集边界、CLI 和审核写入。不使用真实模型或用户数据。"""

import io
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage

from backend.config import get_assist_llm
from backend.config.settings import CaptureSettings
from workbench.capture import candidates, decisions, sample_store
from workbench.capture.session import alias, capture_request, development_cli
from workbench.logger import request_context
from workbench.models import material_selection, query_features
from workbench.workflow.intent.task_state import UnconfirmedResultError

_RID = "f" * 32
_PROPOSE = {"author": "甲", "reason": "遗漏关键位置", "answer": "[1]"}
_PASS = {
    "reviewer": "乙",
    "method": "核对原始行和候选位置",
    "evidence": "模拟复核单 T-01 第 2 行",
    "result": "passed",
    "independent": True,
    "real_task": True,
}


def _call(*args: str, body: object = None, deny: bool = False) -> dict[str, Any]:
    output = io.StringIO()
    errors = io.StringIO()
    raw = body if isinstance(body, str) else json.dumps(body)
    with (
        patch("sys.argv", ["candidates", *args]),
        patch("sys.stdin", io.StringIO(raw)),
        patch("sys.stdout", output),
        patch("sys.stderr", errors),
    ):
        if deny:
            with pytest.raises(SystemExit) as exc:
                candidates.main()
            assert exc.value.code == 1
            assert not output.getvalue() and "private" not in errors.getvalue()
            return {}
        candidates.main()
    assert not errors.getvalue()
    data = json.loads(output.getvalue())
    assert isinstance(data, dict)
    return data


def _capture(
    reply: str | None, *, resume: bool = False, excluded: bool = False, wrong_model: bool = False
) -> None:
    with (
        request_context(_RID),
        development_cli(),
        capture_request(CaptureSettings(), _RID, resume=resume, excluded=excluded) as scope,
        patch("workbench.capture.session._revision", return_value="b" * 40),
        patch.object(query_features, "_open_client") as client,
        patch.object(material_selection, "log_event"),
    ):
        if excluded:
            assert scope is None
            return
        assert scope
        scope.begin(resume=resume, chat=False, build="a" * 16, task="private-task")
        invoke = client.return_value.__enter__.return_value.invoke
        if reply is None:
            invoke.side_effect = TimeoutError("private-failure")
        else:
            invoke.return_value = AIMessage(
                content=reply,
                response_metadata={
                    "model": "private-model"
                    if wrong_model
                    else get_assist_llm("retrieval").require_gemma(),
                    "done": True,
                    "done_reason": "stop",
                },
            )

        def select() -> None:
            material_selection.select_material("read", ["private-input"], lambda: None)

        if wrong_model or reply is None or reply.strip() != "[]":
            with pytest.raises(UnconfirmedResultError):
                select()
            scope.finalize("error", None, 0)
        else:
            select()
            decisions.mark(decisions.latest("g"), "reread", after=12)
            scope.finalize("routed", None, 0)
        invoke.assert_called_once()
        assert not scope.failed
    assert not scope.failed


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    filename = tmp_path / "private.sqlite3"
    monkeypatch.setattr(sample_store, "_get_sample_path", lambda: filename)
    return filename


def _propose() -> dict[str, Any]:
    [entry] = _call("list", "--stage", "g", "--state", "pending")["items"]
    return _call("propose", entry["id"], body={**_PROPOSE, "version": entry["version"]})


def test_review_actual_gemma_capture_and_corrected_messages(path: Path) -> None:
    _capture(None, excluded=True)
    assert not path.exists()
    _capture("  private-broken\n")
    summary = _call("list")
    assert "private" not in str(summary) and summary["count"] == 1
    [item] = summary["items"]
    key = item["id"]
    assert "failed" in item["signals"] and item["state"] == "pending"
    source = _call("show", key)["source"]
    original = source["result"]["messages"]
    assert original[-1]["content"] == "  private-broken\n"
    assert "private-input" in original[1]["content"]
    assert source["result"]["reason"] == "json"
    _call("show", key, "--messages", deny=True)
    _call("verify", key, body={**_PASS, "version": item["version"]}, deny=True)
    _call("propose", key, body={**_PROPOSE, "version": item["version"], "answer": "[2]"}, deny=True)
    assert _call("list") == summary
    proposal = _propose()
    check = {**_PASS, "version": proposal["version"]}
    assert proposal["version"] != item["version"]
    for invalid in (
        {"version": item["version"]},
        {"independent": False},
        {"real_task": False},
        {"reviewer": " 甲 "},
        {"evidence": "  "},
        {"result": "approved"},
        {"real_task": 1},
        {"extra": "private"},
    ):
        _call("verify", key, body=check | invalid, deny=True)
    _call("verify", key, body=json.dumps(check)[:-1] + ',"reviewer":"甲"}', deny=True)
    approved = _call("verify", key, body=check)
    assert approved["state"] == "approved"
    _call("verify", key, body=check, deny=True)
    assert _call("show", key, "--messages") == {
        "messages": [*original[:2], {"role": "assistant", "content": "[1]"}]
    }
    assert _call("show", key)["source"] == source
    assert _call("list", "--state", "approved")["count"] == 1
    _call(
        "reject", key, body={"version": approved["version"], "reviewer": "丙", "reason": "证据变更"}
    )
    _call("show", key, "--messages", deny=True)
    assert _call("list", "--state", "rejected")["count"] == 1
    with sample_store.open_samples() as store:
        assert store.delete(alias(_RID)) == 1
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("SELECT * FROM reviews").fetchall()
    assert _call("list")["count"] == 0


def test_wrong_model_reply_is_visible_but_only_rejection_is_allowed(path: Path) -> None:
    _capture("[]", wrong_model=True)
    [item] = _call("list")["items"]
    key, version = item["id"], item["version"]
    detail = _call("show", key)
    result = detail["source"]["result"]
    assert result["reason"] == "model" and result["messages"][-1]["content"] == "[]"
    assert "private-model" not in str(detail)
    _call("propose", key, body={**_PROPOSE, "version": version}, deny=True)
    _call("verify", key, body={**_PASS, "version": version}, deny=True)
    _call("show", key, "--messages", deny=True)
    rejected = _call("reject", key, body={"reviewer": "乙", "version": version, "reason": "无归属"})
    assert rejected["state"] == "rejected"
    _call("propose", key, body={**_PROPOSE, "version": rejected["version"]}, deny=True)


def test_failed_unknown_and_stale_approval(path: Path) -> None:
    _capture(" [] ")
    proposal = _propose()
    key = proposal["id"]
    assert proposal["signals"] == ["reread"]
    for outcome in ("unknown", "failed"):
        proposal = _call(
            "verify", key, body={**_PASS, "version": proposal["version"], "result": outcome}
        )
        assert proposal["validation"] == outcome
        _call("show", key, "--messages", deny=True)
    assert proposal["state"] == "rejected"
    review = _call("propose", key, body={**_PROPOSE, "version": proposal["version"]})
    _call("verify", key, body={**_PASS, "version": review["version"]})
    assert len(_call("show", key)["history"]) == 5
    _capture(None, resume=True)
    result = _call("show", key)
    assert result["state"] == "pending" and not result["proposed"]
    assert not any(event["current_source"] for event in result["history"])
    _call("show", key, "--messages", deny=True)
    assert _call("list")["count"] == 2
    [missing] = [row for row in _call("list")["items"] if row["id"] != key]
    assert "missing_output" in missing["signals"]
    _call("propose", missing["id"], body={**_PROPOSE, "version": missing["version"]}, deny=True)
    with patch.object(sample_store, "time", return_value=10**11):
        assert _call("list")["count"] == 0
        _call("show", key, deny=True)
        with sample_store.open_samples() as store:
            assert store.prune(30) == 1
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM reviews").fetchone() == (0,)


def test_concurrent_change_aborts_write(path: Path) -> None:
    _capture("[]")
    with sample_store.open_samples() as store:
        [snapshot] = store.review_sources(30)
        item = _propose()
        run, decision = item["id"].split(".")
        with pytest.raises(ValueError, match="变化"):
            store.append_review(snapshot, run, decision, "bad", "{}", 30)
        assert len(_call("show", item["id"])["history"]) == 1
        [current] = store.review_sources(30)
        store.delete(alias(_RID))
        with pytest.raises(ValueError, match="变化"):
            store.append_review(current, run, decision, "bad", "{}", 30)
