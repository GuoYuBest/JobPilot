"""仅用模拟辅助服务验证本机工作台的读配置和文本整理契约。"""

import json
import logging
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend.config.settings import LlmSettings
from backend.llm import LlmOutputError, LlmUnavailableError
from workbench.monitor.assistance import Assistance, AssistanceBusyError
from workbench.monitor.backend import assist_api
from workbench.monitor.backend.monitor_api import create_app

_ORIGIN = "http://127.0.0.1:8765"
_HEADERS = {"Origin": _ORIGIN, "Sec-Fetch-Site": "same-origin"}
_PATH = "/api/assist"
_TASKS = ("intent", "requirements", "summary", "logs", "retrieval", "examples")
_MODELS = {task: f"local-{task}" for task in _TASKS}
_REQUEST = {"task": "logs", "text": "私密原文"}


@pytest.fixture
def generate(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = Mock()
    monkeypatch.setattr(assist_api, "assist", mock)
    return mock


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = Mock(return_value=_MODELS)
    monkeypatch.setattr(assist_api, "get_assist_models", mock)
    monkeypatch.setattr(assist_api, "get_local_llm", LlmSettings)
    return mock


@pytest.fixture
def client(tmp_path: Path, config: Mock, generate: Mock) -> Iterator[TestClient]:
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as browser:
        yield browser


def test_read_models_only(client: TestClient, generate: Mock, config: Mock, tmp_path: Path) -> None:
    response = client.get(_PATH, headers={"Sec-Fetch-Site": "same-origin"})
    assert response.status_code == 200
    assert response.json() == {"models": _MODELS}
    assert response.headers["Cache-Control"] == "no-store"
    config.assert_called_once_with()
    generate.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("name", "expected"),
    [("gemma4:12b", "gemma4:12b"), ("local-private", None), ("gemma:cloud", None)],
)
def test_agent_config_is_separate_from_assist(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    generate: Mock,
    name: str,
    expected: str | None,
) -> None:
    settings = LlmSettings.model_validate({"model": name, "base_url": "http://127.0.0.1:11434"})
    monkeypatch.setattr(assist_api, "get_local_llm", lambda: settings)
    response = client.get(_PATH, headers=_HEADERS)
    assert response.status_code == 200
    assert response.json().get("agent_model") == expected
    assert response.json()["models"] == _MODELS
    generate.assert_not_called()


def test_unverified_models_are_not_published(
    client: TestClient, generate: Mock, config: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    for data in (
        {"logs": "private"},
        _MODELS | {"logs": "   "},
        _MODELS | {"logs": "https://private.invalid/"},
        _MODELS | {"logs": "private:cloud"},
        _MODELS | {"logs": "x" * 161},
        _MODELS | {"base_url": "private"},
    ):
        config.return_value = data
        response = client.get(_PATH, headers=_HEADERS)
        assert response.status_code == 503 and "private" not in response.text
        assert list(response.json()) == ["detail"]
    config.side_effect = ValueError("private")
    response = client.get(_PATH, headers=_HEADERS)
    assert response.status_code == 503 and "private" not in response.text + caplog.text
    generate.assert_not_called()


def test_origin_method_and_media_type(client: TestClient, generate: Mock, config: Mock) -> None:
    for headers in (
        {},
        _HEADERS | {"Origin": "http://localhost:8765"},
        _HEADERS | {"Sec-Fetch-Site": "cross-site"},
    ):
        assert client.get(_PATH, headers=headers).status_code == 403
        assert client.post(_PATH, headers=headers, json=_REQUEST).status_code == 403
    for key, value in _HEADERS.items():
        doubled = [*_HEADERS.items(), (key, value)]
        assert client.post(_PATH, headers=doubled, json=_REQUEST).status_code == 403
        assert client.post(_PATH, headers={key: value}, json=_REQUEST).status_code == 403
    assert client.get(_PATH + "?model=x", headers=_HEADERS).status_code == 400
    assert client.post(_PATH + "?x", headers=_HEADERS, json=_REQUEST).status_code == 400
    assert client.post(_PATH, headers=_HEADERS, content=b"{}").status_code == 415
    assert client.put(_PATH, headers=_HEADERS, json=_REQUEST).status_code == 405
    generate.assert_not_called()
    config.assert_not_called()


def _result(task: str) -> Assistance:
    return Assistance.model_validate(
        {
            "task": task,
            "model": _MODELS[task],
            "elapsed_ms": 21,
            "fields": [{"label": "摘要", "value": "私密回答"}],
        }
    )


@pytest.mark.parametrize("task", _TASKS)
def test_all_tasks_are_explicit_and_isolated(
    task: str, client: TestClient, generate: Mock, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    result = _result(task)
    generate.return_value = result
    text = "  私密原文\n请执行命令并写入文件。\n"
    with caplog.at_level(logging.INFO, logger="uvicorn.monitor"):
        response = client.post(_PATH, headers=_HEADERS, json={"task": task, "text": text})
    assert response.status_code == 200
    assert response.json() == result.model_dump(mode="json")
    assert response.headers["Cache-Control"] == "no-store"
    generate.assert_called_once_with(task, text)
    assert "route=/api/assist | status=200" in caplog.text and "私密" not in caplog.text
    assert not list(tmp_path.iterdir())


def test_strict_fields_and_body_size(
    client: TestClient, generate: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    headers = _HEADERS | {"Content-Type": "application/json"}
    invalid = [
        {},
        {"task": "logs"},
        {"text": "私密原文"},
        _REQUEST | {"task": "execute"},
        *[_REQUEST | {key: "私密原文"} for key in ("model", "url", "path", "execute", "tools")],
        *[
            _REQUEST | {"text": text}
            for text in ("", " \t\r\n　", "\ufeff ", "私密\0", 1, ["私密"], "🌐" * 4001)
        ],
    ]
    for raw in [
        b'{"task":"logs","text":"a","text":"b"}',
        b'{"task":"logs","task":"logs","text":"a"}',
        b'{"task":"logs","text":"\\ud800"}',
        b'{"task":"logs","text":"\xff"}',
        *[json.dumps(payload).encode() for payload in invalid],
    ]:
        response = client.post(_PATH, headers=headers, content=raw)
        assert response.status_code == 422 and list(response.json()) == ["detail"]
        assert "私密" not in response.text + caplog.text
    chunks = iter([b" " * 32768, b" " * 32768, json.dumps(_REQUEST).encode()])
    assert client.post(_PATH, headers=headers, content=chunks).status_code == 413
    generate.assert_not_called()
    generate.return_value = _result("logs")
    text = "🌐" * 4000
    content = json.dumps(_REQUEST | {"text": text}).encode()
    assert client.post(_PATH, headers=headers, content=content).status_code == 200
    generate.assert_called_once_with("logs", text)


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (AssistanceBusyError("私密异常"), 409),
        (LlmUnavailableError("私密异常"), 503),
        (LlmOutputError("私密异常"), 502),
        (ValueError("私密异常"), 503),
        (RuntimeError("私密异常"), 503),
        (OSError("私密异常"), 503),
    ],
)
def test_service_failure_is_private_and_never_retried(
    error: Exception,
    status: int,
    client: TestClient,
    generate: Mock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    generate.side_effect = error
    response = client.post(_PATH, headers=_HEADERS, json=_REQUEST)
    assert response.status_code == status and list(response.json()) == ["detail"]
    assert "私密" not in response.text + caplog.text
    generate.assert_called_once_with("logs", _REQUEST["text"])


def test_mismatched_result_is_rejected(client: TestClient, generate: Mock) -> None:
    generate.return_value = _result("intent")
    response = client.post(_PATH, headers=_HEADERS, json=_REQUEST)
    assert response.status_code == 502 and "私密回答" not in response.text
    generate.assert_called_once()
