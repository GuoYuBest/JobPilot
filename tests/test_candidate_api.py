"""仅用临时库、模拟调用与进程内页面请求核对候选 API 和 CLI。"""

import json
import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
import test_candidate_review as cli
from fastapi.testclient import TestClient
from httpx2 import Response
from test_candidate_review import path as path

from workbench.capture import sample_store
from workbench.monitor.backend import monitor_api

_ORIGIN = "http://127.0.0.1:8765"
_HEADERS = {"Origin": _ORIGIN, "Sec-Fetch-Site": "same-origin"}
_LIST = "/api/candidates"
_DETAIL = f"{_LIST}/detail"
_REVIEW = f"{_LIST}/review"
_KEY = {"id": "a" * 32 + "." + "b" * 32}
_PROPOSAL = {**_KEY, "action": "propose", "version": "a" * 64, **cli._PROPOSE}


@pytest.fixture
def client(path: Path) -> Iterator[TestClient]:
    with patch.object(monitor_api, "get_llm_log_directory", return_value=path.parent):
        app = monitor_api.create_app()
    with TestClient(app, base_url=_ORIGIN) as browser:
        yield browser


def _check_error(response: Response, status: int) -> None:
    assert response.status_code == status
    assert set(response.json()) == {"detail"}
    assert "private" not in response.text
    assert response.headers["Cache-Control"] == "no-store"


def test_isolated_logs_never_open_workspace_samples(tmp_path: Path) -> None:
    app = monitor_api.create_app(tmp_path)
    with (
        patch.object(sample_store, "_connect") as connect,
        TestClient(app, base_url=_ORIGIN, headers=_HEADERS) as browser,
    ):
        _check_error(browser.get(_LIST), 503)
        _check_error(browser.post(_DETAIL, json=_KEY), 503)
        _check_error(browser.post(_REVIEW, json=_PROPOSAL), 503)
        connect.assert_not_called()


def test_reject_cross_origin_queries_and_invalid_bodies(client: TestClient, path: Path) -> None:
    _check_error(client.get(_LIST), 403)
    _check_error(client.get(_LIST + "?private", headers=_HEADERS), 400)
    _check_error(client.get(_LIST, headers={**_HEADERS, "Host": "invalid.example"}), 403)
    _check_error(client.get(_LIST, headers={**_HEADERS, "Sec-Fetch-Site": "cross-site"}), 403)
    for route, data, limit in ((_DETAIL, _KEY, 1024), (_REVIEW, _PROPOSAL, 1024 * 1024)):
        _check_error(client.post(route, headers={"Sec-Fetch-Site": "same-origin"}, json=data), 403)
        _check_error(client.post(route, headers={"Origin": _ORIGIN}, json=data), 403)
        cross = {**_HEADERS, "Origin": "https://invalid.example"}
        _check_error(client.post(route, headers=cross, json=data), 403)
        _check_error(client.post(route + "?private", headers=_HEADERS, json=data), 400)
        _check_error(client.post(route, headers=_HEADERS, content=json.dumps(data)), 415)
        headers = {**_HEADERS, "Content-Type": "application/json"}
        raw = json.dumps(data)
        duplicate = raw[:-1] + ',"id":"private"}'
        _check_error(client.post(route, headers=headers, content=duplicate), 422)
        _check_error(client.post(route, headers=headers, content=" " * limit + raw), 413)
        for invalid in ({"id": "private"}, {"messages": True}, {"path": "private"}):
            _check_error(client.post(route, headers=headers, json={**data, **invalid}), 422)
    assert not path.exists()


def test_cli_and_page_share_evidence_and_review(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="uvicorn.monitor")
    client.headers.update(_HEADERS)
    assert client.get(_LIST).json() == {"items": [], "count": 0, "invalid_requests": 0}
    _check_error(client.post(_DETAIL, json=_KEY), 404)
    _check_error(client.post(_REVIEW, json=_PROPOSAL), 404)
    cli._capture("  private-broken\n")
    listing = client.get(_LIST)
    assert listing.status_code == 200 and listing.json() == cli._call("list")
    assert "private" not in listing.text
    [item] = listing.json()["items"]
    key = item["id"]
    detail = client.post(_DETAIL, json={"id": key})
    assert detail.status_code == 200 and detail.json() == cli._call("show", key)
    assert detail.headers["Cache-Control"] == "no-store"
    assert detail.headers["Cross-Origin-Resource-Policy"] == "same-origin"
    assert detail.json()["source"]["result"]["messages"][-1]["content"] == "  private-broken\n"
    proposal = {**_PROPOSAL, "id": key, "version": item["version"]}
    _check_error(client.post(_REVIEW, json={**proposal, "answer": "[2]"}), 422)
    saved = client.post(_REVIEW, json=proposal)
    assert saved.status_code == 200 and "private" not in saved.text
    assert saved.json() == cli._call("list")["items"][0]
    _check_error(client.post(_REVIEW, json=proposal), 409)
    verify = {**cli._PASS, "id": key, "action": "verify", "version": saved.json()["version"]}
    for invalid in (
        {"reviewer": " 甲 "},
        {"real_task": False},
        {"independent": 1},
        {"action": "private"},
        {"evidence": " "},
    ):
        _check_error(client.post(_REVIEW, json={**verify, **invalid}), 422)
    assert len(cli._call("show", key)["history"]) == 1
    unknown = cli._call(
        "verify", key, body={**cli._PASS, "result": "unknown", "version": saved.json()["version"]}
    )
    _check_error(client.post(_REVIEW, json=verify), 409)
    approved = client.post(_REVIEW, json={**verify, "version": unknown["version"]})
    assert approved.status_code == 200 and approved.json()["state"] == "approved"
    assert cli._call("show", key, "--messages")["messages"][-1]["content"] == "[1]"
    reject = {
        "action": "reject",
        "id": key,
        "version": approved.json()["version"],
        "reviewer": "丙",
        "reason": "private-reason",
    }
    revoked = client.post(_REVIEW, json=reject)
    assert revoked.status_code == 200 and revoked.json()["state"] == "rejected"
    assert "private" not in revoked.text
    cli._call("show", key, "--messages", deny=True)
    current = client.post(_DETAIL, json={"id": key}).json()
    assert current == cli._call("show", key) and len(current["history"]) == 4
    assert key not in caplog.text and "private" not in caplog.text


def test_conflict_and_uncertain_write_never_retry(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    cli._capture("[]")
    [item] = cli._call("list")["items"]
    proposal = {**_PROPOSAL, "id": item["id"], "version": item["version"]}
    for error, status in ((ValueError("private"), 409), (sqlite3.Error("private"), 503)):
        with patch.object(sample_store.SampleStore, "append_review", side_effect=error) as write:
            _check_error(client.post(_REVIEW, headers=_HEADERS, json=proposal), status)
            write.assert_called_once()
    assert cli._call("show", item["id"])["history"] == []
    assert "private" not in caplog.text
