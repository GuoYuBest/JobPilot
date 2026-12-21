"""用受控的 Git 快照和模拟 Gemma 验证桌面旁路至审核页全链路。"""

import io
import json
import sqlite3
import subprocess
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
import test_candidate_review as cli
from fastapi.testclient import TestClient
from test_capture_retrieval import _LOCAL, _reply

from backend.config.settings import DevelopmentLogSettings, DevelopmentSettings, GemmaStages
from workbench.capture import decisions, desktop, sample_store
from workbench.capture.desktop_source import Completion
from workbench.models import query_features
from workbench.models.codex_workspace import CHILD_MARKER
from workbench.monitor.backend import monitor_api
from workbench.tools.tool_scope import read_text

_PATH = "workbench/context/cart.py"
_TASK = {"task": "修复扣款登记 charge_card 的重复扣款", "files": [_PATH], "real_task": True}
_EVIDENCE = {
    "used": [1],
    "outside": True,
    "development": "对照 cart.py:find_order 处理重复情况",
    "testing": "模拟验收 T1",
    "review": "模拟复核 R2",
}
_CONFIG = DevelopmentSettings(enabled=True, project_retrieval="gemma_code")
_ORIGIN = "http://127.0.0.1:8765"


@pytest.fixture
def model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Mock]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(desktop, "_ROOT", tmp_path)
    monkeypatch.setattr(desktop, "_revision", lambda: "a" * 40)
    monkeypatch.setattr(sample_store, "_get_sample_path", lambda: tmp_path / "samples.db")
    monkeypatch.setenv("CODEX_THREAD_ID", "b" * 32)
    monkeypatch.delenv(CHILD_MARKER, raising=False)
    config = _CONFIG.model_copy(update={"logging": DevelopmentLogSettings(directory=tmp_path)})
    monkeypatch.setattr(desktop, "get_development_settings", lambda: config)
    for module in (desktop, query_features, decisions):
        monkeypatch.setattr(module, "get_assist_llm", lambda task: _LOCAL)
    target = tmp_path / _PATH
    target.parent.mkdir(parents=True)
    target.write_text("def charge_card():\n    return 'private-body'\n", encoding="utf8")
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "add", "--", _PATH], check=True)
    with patch.object(query_features, "_open_client") as client:
        invoke = client.return_value.__enter__.return_value.invoke
        invoke.return_value = _reply("[1]")
        yield invoke


def _call(action: str, data: object, *, deny: bool = False) -> dict[str, Any]:
    raw = data if isinstance(data, str) else json.dumps(data)
    stream = io.TextIOWrapper(io.BytesIO(raw.encode()))
    with (
        patch("sys.argv", ["desktop", action]),
        patch("sys.stdin", stream),
        patch("sys.stdout", new_callable=io.StringIO) as output,
    ):
        if deny:
            with pytest.raises(SystemExit) as error:
                desktop.main()
            assert error.value.code == 1
        else:
            desktop.main()
        assert "private" not in output.getvalue()
        receipt = json.loads(output.getvalue())
        assert isinstance(receipt, dict)
        assert (receipt["status"] == "unconfirmed") is deny
        return receipt


def _start() -> dict[str, Any]:
    receipt = _call("start", _TASK)
    assert set(receipt) == {"run", "request_id", "cards", "status"}
    assert receipt["cards"] == {"1": _PATH + ":charge_card"}
    assert receipt["status"] == "pending_evidence"
    assert cli._call("list") == {"count": 0, "items": [], "invalid_requests": 0}
    return {"run": receipt["run"], "request_id": receipt["request_id"], "evidence": _EVIDENCE}


@pytest.mark.parametrize(
    ("reply", "answer"), [("[1]", "[1]"), ("[]", "[]"), ("[]", "[1]"), ("invalid", "[]")]
)
def test_desktop_review_round_trip(model: Mock, reply: str, answer: str) -> None:
    model.return_value = _reply(reply)
    body = _start()
    messages = model.call_args.args[0]
    assert "private" not in str(messages) and "find_order" not in str(messages)
    Path(_PATH).write_text("def new_function(): pass", encoding="utf8")
    result = _call("finish", body)
    _call("finish", body, deny=True)
    assert result["status"] == "pending_review" and model.call_count == 1
    key = result["id"]
    with patch.object(monitor_api, "get_llm_log_directory", return_value=Path.cwd()):
        app = monitor_api.create_app()
    with TestClient(
        app, base_url=_ORIGIN, headers={"Origin": _ORIGIN, "Sec-Fetch-Site": "same-origin"}
    ) as browser:
        [row] = browser.get("/api/candidates").json()["items"]
        assert row["origin"] == "desktop" and "cards" not in row and row["id"] == key
        detail = browser.post("/api/candidates/detail", json={"id": key}).json()
        assert detail["origin"] == "desktop" and detail["state"] == "pending"
        source = detail["source"]
        assert source["feedback"]["desktop"] == _EVIDENCE
        assert source["metadata"]["source"] == "desktop"
        assert source["result"]["messages"][-1]["content"] == reply
        assert "charge_card" in str(source) and "new_function" not in str(source)
        cli._call("show", key, "--messages", deny=True)
        proposal = {
            "id": key,
            "action": "propose",
            "version": row["version"],
            "answer": answer,
            "author": "甲",
            "reason": "已核对原始定义",
        }
        saved = browser.post("/api/candidates/review", json=proposal).json()
        assert saved["origin"] == "desktop" and saved["state"] == "pending"
        verify = {**cli._PASS, "version": saved["version"]}
        cli._call("verify", key, body={**verify, "reviewer": "甲"}, deny=True)
        cli._call("verify", key, body={**verify, "real_task": False}, deny=True)
        cli._call("show", key, "--messages", deny=True)
        assert cli._call("verify", key, body=verify)["state"] == "approved"
        approved = cli._call("show", key, "--messages")
        assert approved["origin"] == "desktop" and approved["request_id"] == body["request_id"]
        assert approved["messages"][-1]["content"] == answer


def test_duplicate_mismatched_and_expired(model: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    body = _start()
    _call("start", _TASK, deny=True)
    assert model.call_count == 1
    with monkeypatch.context() as other:
        other.setenv("CODEX_THREAD_ID", "d" * 32)
        _call("finish", body, deny=True)
    _call("finish", {**body, "request_id": "0" * 64}, deny=True)
    for change in (
        {"used": [2]},
        {"used": [True]},
        {"used": [1, 1]},
        {"review": "  "},
        {"testing": "JP-005"},
    ):
        _call("finish", {**body, "evidence": {**_EVIDENCE, **change}}, deny=True)
    with closing(sqlite3.connect("samples.db")) as db, db:
        db.execute("UPDATE runs SET updated_at=0")
    _call("finish", body, deny=True)
    assert cli._call("list")["count"] == 0


@pytest.mark.parametrize("name", ["cart-fixture.ts", "cart-fixtures.ts", "cart-demo.ts"])
def test_exclude_tracked_test_data_before_opening(model: Mock, name: str) -> None:
    folder = Path("workbench/monitor/frontend/src")
    folder.mkdir(parents=True)
    source = folder / name
    source.write_text("export function charge_card() { return 2 }", encoding="utf8")
    subprocess.run(["git", "add", "--", source.as_posix()], check=True)
    with patch.object(desktop, "read_text", wraps=read_text) as read:
        _call("start", {**_TASK, "files": [source.as_posix()]}, deny=True)
    read.assert_not_called()
    model.assert_not_called()
    assert not Path("samples.db").exists()


def test_disabled_and_forbidden(model: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    for bad in ("JP-005", "GP001", "评测", "盲测", "private@example.org", "token=private"):
        _call("start", {**_TASK, "task": bad}, deny=True)
    for path in (
        "workbench/evaluation/quiz_store.py",
        "tests/test_cart.py",
        "../" + _PATH,
        "workbench/monitor/frontend/src/page.test.ts",
        "workbench/context/unknown.py",
    ):
        _call("start", {**_TASK, "files": [path]}, deny=True)
    for change in (
        {"real_task": 1},
        {"real_task": False},
        {"is_evaluation": False},
        {"files": [_PATH, _PATH]},
    ):
        _call("start", {**_TASK, **change}, deny=True)
    _call("start", '{"task":"private","task":"other"}', deny=True)
    for settings in (
        {"auto_route": True},
        {"gemma_stages": GemmaStages.all_disabled()},
        {"capture": _CONFIG.capture.model_copy(update={"enabled": False})},
        {"capture": _CONFIG.capture.model_copy(update={"stages": GemmaStages.all_disabled()})},
        {"project_retrieval": "rules"},
    ):
        with patch.object(
            desktop, "get_development_settings", return_value=_CONFIG.model_copy(update=settings)
        ):
            _call("start", _TASK, deny=True)
            if "capture" in settings or "auto_route" in settings:
                _call(
                    "report",
                    {
                        "task": "修正表单",
                        "real_task": True,
                        "errors": [{"stage": "test", "message": "校验失败"}],
                    },
                    deny=True,
                )
    with patch.object(desktop, "in_evaluation", return_value=True):
        _call("start", _TASK, deny=True)
    monkeypatch.setenv(CHILD_MARKER, "1")
    _call("start", _TASK, deny=True)
    assert not Path("samples.db").exists()
    model.assert_not_called()


@pytest.mark.parametrize("wrong_model", [True, False])
def test_service_failure_and_unknown_model(model: Mock, wrong_model: bool) -> None:
    if wrong_model:
        model.return_value.response_metadata["model"] = "other"
    else:
        model.side_effect = TimeoutError("private")
    body = _start()
    key = _call("finish", body)["id"]
    item = cli._call("show", key)
    assert ("missing_output" in item["signals"]) is not wrong_model
    assert "failed" in item["signals"]
    cli._call(
        "propose", key, body={**cli._PROPOSE, "answer": "[]", "version": item["version"]}, deny=True
    )
    assert model.call_count == 1


def test_concurrent_completion_only_accepts_one_set_of_evidence(model: Mock) -> None:
    body = _start()

    def submit(value: int) -> bool:
        data = {**body, "evidence": {**_EVIDENCE, "testing": f"本地验收{value}"}}
        try:
            desktop._finish(Completion.model_validate(data))
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(submit, [0, 1]))
    assert sum(results) == 1
    [row] = cli._call("list")["items"]
    saved = cli._call("show", row["id"])["source"]["feedback"]["desktop"]
    assert saved["testing"] == f"本地验收{results.index(True)}"


def test_damaged_source_or_mixed_resume_is_not_reviewable(model: Mock) -> None:
    body = _start()
    _call("finish", body)
    with closing(sqlite3.connect("samples.db")) as db, db:
        db.execute("UPDATE runs SET metadata=json_set(metadata, '$.task', '替换的任务')")
    assert cli._call("list") == {"items": [], "count": 0, "invalid_requests": 1}
    with closing(sqlite3.connect("samples.db")) as db, db:
        db.execute("UPDATE runs SET metadata=json_set(metadata, '$.task', ?)", (_TASK["task"],))
        db.execute(
            "INSERT INTO runs SELECT ?,alias,1,metadata,started_at+1,updated_at,outcome FROM runs",
            ("1" * 32,),
        )
    assert cli._call("list") == {"items": [], "count": 0, "invalid_requests": 1}


def test_database_failure_cannot_retry_inference(model: Mock) -> None:
    with patch.object(sample_store.SampleStore, "finish", side_effect=sqlite3.Error("private")):
        _call("start", _TASK, deny=True)
    _call("start", _TASK, deny=True)
    assert model.call_count == 1 and cli._call("list")["count"] == 0
