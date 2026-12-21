"""模拟完整案例来源、并发提交和只读 Codex 回执，不启动真实生成。"""

import json
from collections.abc import Iterator
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import Any
from unittest.mock import Mock, patch

import pytest
import test_issue_store as issues
from fastapi.testclient import TestClient
from test_candidate_api import _HEADERS, _ORIGIN
from test_candidate_api import client as client
from test_candidate_review import path as path
from test_dataset_generator import _proposal, _reply

from workbench.evaluation import issue_store
from workbench.evaluation.issue_records import Timeline
from workbench.knowledge import dataset_generator
from workbench.monitor.backend import dataset_api, dataset_sources, monitor_api

_PATH = "/api/cases/dataset"
_DOWNLOAD = _PATH + "/download"
_START = {"action": "generate"}


def _case(origin: str, code: str, text: str) -> dict[str, Any]:
    return dict(
        origin=origin,
        id=origin,
        version="same",
        title="private-id",
        status="pending",
        events=[dict(event=code, message=text, stage="test")] * 2,
    )


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    data = {
        "items": [
            _case("monitor", "tool.failed", "工具调用失败 · verify_python · 代码检查未通过"),
            _case("desktop", "desktop.reported", "private@example.invalid"),
            _case("evaluation", "tool.failed", "private-test · read_batch · 工具参数无效"),
            _case("workbench", "gemma.failure", "private-source"),
            _case("monitor", "request.finished", "private"),
            _case("desktop", "capture.gap", "gap"),
        ],
        "invalid": 1,
    }
    monkeypatch.setattr(dataset_sources, "read_history", Mock(return_value=data))
    monkeypatch.setattr(dataset_api, "configured_codex_model", lambda: "mock-codex")
    return data


@pytest.fixture
def judge() -> Iterator[Mock]:
    with patch.object(
        dataset_generator, "request_judgment", return_value=_reply(_proposal())
    ) as call:
        yield call


def _wait(client: TestClient) -> dict[str, Any]:
    end = monotonic() + 5
    while monotonic() < end:
        row = client.get(_PATH, headers=_HEADERS).json()
        if row["status"] != "running":
            assert dataset_api._active is None
            return dict(row)
        sleep(0.01)
    pytest.fail("生成未完成")


def test_dismissed_issue_excludes_merged_log_and_invalidates_download(
    client: TestClient, path: Path, judge: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(issue_store, "issue_path", lambda: path.parent / "issues.sqlite3")
    event = issues._EVENT.model_copy(
        update={"event": "tool.failed", "tool": "verify_python", "reason": "代码检查未通过"}
    )
    issue = issues._case(result="error", timeline=Timeline(events=(event,)))
    issue_store.save_case(issue)
    log = dict(
        request_id=issue.request_id,
        timestamp=event.timestamp.isoformat(),
        level="INFO",
        event="codex.timeout",
    )
    (path.parent / "llm.jsonl").write_text(json.dumps(log) + "\n", encoding="utf8")
    client.post(_PATH, headers=_HEADERS, json=_START)
    row = _wait(client)
    assert row["status"] == "ready" and row["total"] == 1
    assert {t["key"] for t in row["topics"]} == {"python_check", "timeout"}
    issue_store.decide(issue.request_id, "dismiss")
    current = client.get(_PATH, headers=_HEADERS).json()
    assert current["status"] == "stale" and current["excluded"] == 1 and not current["topics"]
    assert (
        client.post(_DOWNLOAD, headers=_HEADERS, json={"version": row["version"]}).status_code
        == 409
    )
    judge.assert_called_once()


def test_all_sources_one_call_download_and_invalidate(
    client: TestClient, history: dict[str, Any], judge: Mock
) -> None:
    waiting = Event()
    release = Event()

    def respond(*args: object, **kwargs: object) -> str:
        waiting.set()
        assert release.wait(3)
        return _reply(_proposal())

    judge.side_effect = respond
    # 工作台记录可能同时含有明确的失败事件和日志缺口。
    history["items"][3]["events"].append({"event": "capture.gap", "message": "gap"})
    info = client.get(_PATH, headers=_HEADERS).json()
    assert info["status"] == "idle" and info["excluded"] == 2 and info["incomplete"]
    assert info["sources"] == {"desktop": 2, "monitor": 2, "workbench": 1, "evaluation": 1}
    assert info["total"] == 6 and info["invalid"] == 1
    assert client.post(_PATH, headers=_HEADERS, json=_START).json()["status"] == "running"
    try:
        assert waiting.wait(2)
        assert client.post(_PATH, headers=_HEADERS, json=_START).json()["status"] == "running"
        assert client.get(_PATH, headers=_HEADERS).json()["status"] == "running"
    finally:
        release.set()
    row = _wait(client)
    assert row["status"] == "ready" and row["samples"] == 1
    assert client.post(_PATH, headers=_HEADERS, json=_START).json() == row
    judge.assert_called_once()
    prompt = judge.call_args.args[0].to_string()
    assert "private" not in prompt and "private" not in str(row)
    assert {t["key"]: t["count"] for t in row["topics"]} == {
        "python_check": 1,
        "validation": 1,
        "batch_read": 1,
        "retrieval": 1,
    }

    def download(version: str) -> Any:
        return client.post(_DOWNLOAD, headers=_HEADERS, json={"version": version})

    assert download("0" * 64).status_code == 409
    res = download(row["version"])
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    assert res.headers["content-type"] == "application/x-ndjson"
    assert row["version"][:12] in res.headers["content-disposition"]
    [line] = res.content.decode("utf8").splitlines()
    payload = json.loads(line)
    assert set(payload) == {"messages"} and payload["messages"][2]["content"] == "[2]"
    assert "private" not in line
    history["items"][0]["events"][0]["time"] = "2026-01-01T00:00:00Z"
    assert download(row["version"]).status_code == 409
    assert client.get(_PATH, headers=_HEADERS).json()["status"] == "stale"
    judge.assert_called_once()


@pytest.mark.parametrize(
    ("outcome", "status"),
    [(_reply(), "empty"), ("bad", "failed"), (RuntimeError("private"), "unknown")],
)
def test_no_false_success_or_retry(
    client: TestClient, history: dict[str, Any], judge: Mock, outcome: object, status: str
) -> None:
    if isinstance(outcome, Exception):
        judge.side_effect = outcome
    else:
        judge.return_value = outcome
    client.post(_PATH, headers=_HEADERS, json=_START)
    row = _wait(client)
    assert row["status"] == status and row["samples"] == 0 and "private" not in str(row)
    assert client.post(_PATH, headers=_HEADERS, json=_START).json() == row
    assert (
        client.post(_DOWNLOAD, headers=_HEADERS, json={"version": row["version"]}).status_code
        == 409
    )
    judge.assert_called_once()


def test_boundaries(
    client: TestClient, history: dict[str, Any], judge: Mock, tmp_path: Path
) -> None:
    assert client.post(_PATH, headers={"Origin": _ORIGIN}, json=_START).status_code == 403
    assert client.get(_PATH + "?token=1", headers=_HEADERS).status_code == 400
    for extra in ("model", "prompt", "path", "command"):
        assert client.post(_PATH, headers=_HEADERS, json={**_START, extra: "x"}).status_code == 422
    assert client.post(_DOWNLOAD, headers=_HEADERS, json={"version": ".."}).status_code == 422
    with TestClient(monitor_api.create_app(tmp_path), base_url=_ORIGIN) as isolated:
        assert isolated.post(_PATH, headers=_HEADERS, json=_START).status_code == 503
    history["items"] = []
    assert client.post(_PATH, headers=_HEADERS, json=_START).json()["status"] == "empty"
    judge.assert_not_called()
