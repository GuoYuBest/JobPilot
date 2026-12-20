"""真实入口、来源、记录字段和故障隔离。仅使用虚构样本。"""

import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from backend.config.settings import CaptureSettings, GemmaStages
from workbench.agents import Role
from workbench.capture import decisions, sample_store
from workbench.capture.session import capture_request, current, development_cli
from workbench.logger import agent_call_context, request_context
from workbench.models.gemma_client import _request_gemma

_ON = CaptureSettings(enabled=True, stages=GemmaStages.all_enabled())
_SECRET = "模拟原始资料-private-input"
_RID = "b" * 32


def test_test_session_isolates_default_capture_path() -> None:
    assert sample_store._get_sample_path().is_relative_to(Path(tempfile.gettempdir()))


def test_unrelated_resume_cannot_purge_existing_samples(tmp_path: Path) -> None:
    db = tmp_path / "samples.db"
    with (
        patch.object(sample_store, "_get_sample_path", return_value=db),
        patch("workbench.capture.session._revision", return_value=None),
        request_context(_RID),
        patch.object(sample_store, "time", return_value=0) as clock,
        sample_store.open_samples() as store,
    ):
        other = "e" * 32
        assert store.begin(other, _RID, resume=False, retention_days=30, metadata="{}")
        store.finish(_RID, "{}")
        clock.return_value = 40 * 86400
        with capture_request(CaptureSettings(), _RID, resume=True, excluded=False) as scope:
            assert scope
            scope.begin(resume=True, chat=True, build=None)
            assert current() is None
        assert store.prune(30) == 1


@pytest.mark.parametrize("case", ["disabled", "empty", "unknown", "evaluation", "no_request"])
def test_denied_capture_never_opens_store(case: str) -> None:
    config = {
        "disabled": CaptureSettings(enabled=False),
        "empty": CaptureSettings(stages=GemmaStages.all_disabled()),
    }.get(case, _ON)
    with request_context(_RID), patch.object(sample_store, "open_samples") as op:

        def run() -> None:
            with capture_request(
                config,
                "-" if case == "no_request" else _RID,
                resume=False,
                excluded=case == "evaluation",
            ) as scope:
                assert scope is None and current() is None
                with decisions.decision("a", subject=_SECRET) as item:
                    item.choose(outputs=[_SECRET])

        if case == "unknown":
            run()
        else:
            with development_cli():
                run()
        op.assert_not_called()


def test_verbatim_record_order_and_resume(tmp_path: Path) -> None:
    db = tmp_path / "samples.db"
    with (
        patch.object(sample_store, "_get_sample_path", return_value=db),
        patch("workbench.capture.session._revision", return_value=None),
        request_context(_RID),
    ):
        with capture_request(_ON, _RID, resume=True, excluded=False) as missing:
            assert missing
            missing.begin(resume=True, chat=True, build=None)
            assert current() is None and not db.exists()
        with development_cli(), capture_request(_ON, _RID, resume=False, excluded=False) as scope:
            assert scope
            scope.begin(resume=False, chat=True, build="a" * 16, task=_SECRET)
            with agent_call_context(_RID, Role.TEST_ENGINEER) as call_id:
                with decisions.decision("g", [_SECRET, "other", _SECRET], kind="read") as item:
                    decisions.isolated(decisions.invoking)
                    item.choose([2])
                decisions.mark(item.key, "prepared")
            with request_context():
                assert current() is None
        assert current() is None
        with capture_request(_ON, _RID, resume=True, excluded=False) as resumed:
            assert resumed
            resumed.begin(resume=True, chat=True, build=None)
            assert current() is resumed and decisions.latest("g") is None
    with sqlite3.connect(db) as con:
        runs = con.execute("SELECT alias, resume FROM runs ORDER BY rowid").fetchall()
        metadata = json.loads(con.execute("SELECT metadata FROM runs WHERE resume=0").fetchone()[0])
        records = [
            json.loads(row[0]) for row in con.execute("select record from records order by id")
        ]
    con.close()
    assert len(runs) == 2 and runs[0][0] == runs[1][0] and runs[1][1] == 1
    inputs, result, usage = records
    assert inputs["role"] == Role.TEST_ENGINEER and inputs["call"] != call_id
    x, y, z = inputs["candidates"]
    assert x == z and x != y
    assert inputs["decision"] == result["decision"] == usage["decision"]
    assert result["picks"] == [2] and result["called"] is True
    assert metadata["version"] == 2 and metadata["request_id"] == _RID
    assert metadata["task"] == x == _SECRET
    assert inputs["agent_call_id"] == call_id


@pytest.mark.parametrize("failure", ["open", "begin", "append", "finish"])
def test_storage_errors_preserve_original_failure(failure: str) -> None:
    with (
        patch.object(sample_store, "open_samples") as op,
        request_context(_RID),
        development_cli(),
        patch("workbench.capture.session._revision", return_value=None),
        patch("workbench.capture.session.log_event") as log,
    ):
        store = op.return_value.__enter__.return_value
        action = op if failure == "open" else getattr(store, failure)
        action.side_effect = OSError(_SECRET)
        with (
            pytest.raises(RuntimeError, match="original"),
            capture_request(_ON, _RID, resume=False, excluded=False) as scope,
        ):
            assert scope
            scope.begin(resume=False, chat=True, build=None)
            with decisions.decision("g", [_SECRET]):
                raise RuntimeError("original")
        assert log.call_count == 1 and _SECRET not in str(log.call_args)
        assert current() is None


@pytest.mark.parametrize("enabled", [True, False])
def test_message_conversion_failure_never_changes_inference(tmp_path: Path, enabled: bool) -> None:
    db = tmp_path / "samples.db"
    reply = AIMessage(" [1] \n")
    with (
        request_context(_RID),
        development_cli(),
        patch.object(sample_store, "_get_sample_path", return_value=db),
        patch("workbench.capture.session._revision", return_value=None),
        patch.object(
            decisions, "convert_to_openai_messages", side_effect=ValueError(_SECRET)
        ) as convert,
        patch("workbench.capture.session.log_event") as log,
        patch("workbench.models.gemma_client.BaseChatModel") as client,
        capture_request(
            CaptureSettings(enabled=enabled), _RID, resume=False, excluded=False
        ) as scope,
    ):
        client.invoke.return_value = reply
        if scope:
            scope.begin(resume=False, chat=False, build=None)
        with decisions.decision("b", ["候选"]) as item:
            result = decisions.isolated(
                _request_gemma, client, [SystemMessage("规则"), HumanMessage("问题")], 512, None, 20
            )
            item.choose([1])
        assert result is reply and client.invoke.call_count == 1
    assert convert.call_count == log.call_count == int(enabled)
    assert db.exists() == enabled and _SECRET not in str(log.call_args)
    if enabled:
        with sqlite3.connect(db) as con:
            outcome = json.loads(con.execute("SELECT outcome FROM runs").fetchone()[0])
        con.close()
        assert outcome == {"status": "incomplete", "label": "unverified"}
        assert _SECRET not in db.read_bytes().decode("utf8", errors="ignore")
