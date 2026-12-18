"""公开题库导入和浏览。使用虚构例题和模拟的 SDK HTTP 响应。"""

import json
import logging
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from langsmith.utils import LangSmithConnectionError

from workbench.evaluation import import_questions
from workbench.evaluation.question_bank import (
    DATASET_NAME,
    SHARE_ID,
    SOURCE_URL,
    get_question_path,
    read_question_bank,
)
from workbench.monitor.backend.monitor_api import create_app

_ORIGIN = "http://127.0.0.1:8765"
_URL = "/api/question-bank"
_HEADERS = {"Sec-Fetch-Site": "same-origin"}
_DATASET_ID = "3f29798f-5939-4643-bd99-008ca66b72ed"


def _response(data: object) -> Mock:
    response = Mock(status_code=200)
    response.json.return_value = data
    return response


def _dataset(count: int) -> Mock:
    return _response(
        {
            "name": DATASET_NAME,
            "created_at": "2026-01-01T00:00:00Z",
            "id": _DATASET_ID,
            "example_count": count,
        }
    )


def _example(number: int) -> dict[str, object]:
    return {
        "id": str(UUID(int=number)),
        "dataset_id": _DATASET_ID,
        "inputs": {"question": "  <script>题目</script>  ", "other": "不应保留"},
        "outputs": {"answer": f" 答案 {number}\n"},
        "metadata": {"sample": "不应保留"},
    }


def test_import_pages_anonymously_and_browse_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "fixture")
    monkeypatch.setenv("LANGSMITH_WORKSPACE_ID", "fixture")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://fixture.invalid")
    pages = [
        _dataset(101),
        _response([_example(n) for n in range(1, 101)]),
        _response([_example(101) | {"outputs": None}]),
    ]
    with patch("requests.Session.send", autospec=True, side_effect=pages) as send:
        assert import_questions.import_questions(tmp_path) == 101
        assert send.call_count == 3
        for call, suffix in zip(
            send.call_args_list,
            ("datasets", "examples?limit=100&offset=0", "examples?limit=100&offset=100"),
            strict=True,
        ):
            session, request = call.args
            assert request.method == "GET"
            assert request.url == f"https://api.smith.langchain.com/public/{SHARE_ID}/{suffix}"
            assert not (
                {"x-api-key", "authorization", "x-tenant-id", "cookie"}
                & {key.lower() for key in request.headers}
            )
            assert not session.trust_env and session.max_redirects == 0
            assert call.kwargs["timeout"] == (5, 15)
    with (
        patch("requests.Session.send", side_effect=AssertionError("浏览题库禁止联网")),
        TestClient(create_app(tmp_path), base_url=_ORIGIN) as client,
    ):
        response = client.get(_URL, headers=_HEADERS)
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"name", "source_url", "imported_at", "questions"}
        assert body["name"] == DATASET_NAME and body["source_url"] == SOURCE_URL
        assert body["imported_at"].endswith("Z")
        assert len(body["questions"]) == 101
        assert body["questions"][0] == {
            "id": str(UUID(int=1)),
            "question": "  <script>题目</script>  ",
            "answer": " 答案 1\n",
        }
        assert body["questions"][-1]["answer"] is None
        assert "不应保留" not in response.text
        assert client.get(_URL, headers=_HEADERS).json() == body
    assert list(tmp_path.iterdir()) == [get_question_path(tmp_path)]


@pytest.mark.parametrize(
    ("count", "rows"),
    [
        (0, []),
        (2, [_example(1)]),
        (1, [_example(1), _example(2)]),
        (2, [_example(1), _example(1)]),
        (1, [_example(1) | {"inputs": {"question": "  "}}]),
        (1, [_example(1) | {"outputs": {"answer": 42}}]),
        (1, [_example(1) | {"dataset_id": str(UUID(int=1))}]),
    ],
)
def test_invalid_import_preserves_old_file(
    tmp_path: Path, count: int, rows: list[dict[str, object]]
) -> None:
    target = get_question_path(tmp_path)
    target.write_bytes(b"previous")
    with (
        patch("requests.Session.send", side_effect=[_dataset(count), _response(rows)]),
        pytest.raises(ValueError),
    ):
        import_questions.import_questions(tmp_path)
    assert target.read_bytes() == b"previous"


def test_failed_replacement_removes_temporary_file(tmp_path: Path) -> None:
    target = get_question_path(tmp_path)
    target.write_bytes(b"previous")
    with (
        patch("requests.Session.send", side_effect=[_dataset(1), _response([_example(1)])]),
        patch.object(Path, "replace", side_effect=OSError("不可写")),
        pytest.raises(OSError),
    ):
        import_questions.import_questions(tmp_path)
    assert target.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [target]


def test_cli_network_failure_hides_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with (
        patch("sys.argv", ["import_questions"]),
        patch.object(import_questions, "get_llm_log_directory", return_value=tmp_path),
        patch("requests.Session.send", side_effect=LangSmithConnectionError("private.invalid")),
    ):
        assert import_questions.main() == 1
    output = capsys.readouterr()
    assert "导入失败" in output.err
    assert "private.invalid" not in output.out + output.err
    assert not list(tmp_path.iterdir())


def test_missing_empty_damaged_and_access_control(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        assert client.get(_URL).status_code == 403
        assert client.get(_URL, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.get(_URL + "?q=hidden", headers=_HEADERS).status_code == 400
        assert client.post(_URL, headers=_HEADERS).status_code == 405
        assert client.get(_URL, headers=_HEADERS).status_code == 404
        target = get_question_path(tmp_path)
        snapshot = {
            "name": DATASET_NAME,
            "source_url": SOURCE_URL,
            "imported_at": "2026-01-01T00:00:00Z",
            "questions": [],
        }
        target.write_text(json.dumps(snapshot), encoding="utf-8")
        assert client.get(_URL, headers=_HEADERS).json() == snapshot
        caplog.set_level(logging.INFO, logger="uvicorn.monitor")
        snapshot["source_url"] = "https://private.invalid"
        target.write_text(json.dumps(snapshot), encoding="utf-8")
        response = client.get(_URL, headers=_HEADERS)
        assert response.status_code == 503
        assert "private.invalid" not in caplog.text + response.text
        assert "route=/api/question-bank | status=503" in caplog.text
        assert any(r.levelno == logging.ERROR for r in caplog.records)
        target.write_bytes(b"{")
        assert client.get(_URL, headers=_HEADERS).status_code == 503
        (tmp_path / "link").hardlink_to(target)
        with pytest.raises(OSError):
            read_question_bank(tmp_path)
