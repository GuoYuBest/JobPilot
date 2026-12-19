"""模型设置接口测试。配置读写及 Ollama 清单全部隔离。"""

import json
import logging
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend.config import ModelPreferences, ModelPreferencesConflictError
from backend.config.settings import LlmSettings
from backend.llm import LlmUnavailableError
from workbench.monitor.backend import model_settings_api
from workbench.monitor.backend.monitor_api import create_app

_URL = "http://127.0.0.1:8765"
_HEADERS = {"Origin": _URL, "Sec-Fetch-Site": "same-origin"}
_PATH = "/api/model-settings"
_GEMMA = "gemma4:12b"
_MODELS = [_GEMMA, "local:small"]
_CURRENT = ModelPreferences(
    agent_provider="codex",
    assistant_model="old",
    gemma_model=_GEMMA,
    gemma_retrieval=False,
    retrieval_override=None,
    revision="a" * 64,
)
_REQUEST = {
    "agent_provider": "gemma",
    "assistant_model": "local:small",
    "gemma_retrieval": False,
    "revision": "a" * 64,
}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = Mock()
    mock.read.return_value = _CURRENT
    mock.catalog.return_value = _MODELS
    mock.save.return_value = _CURRENT.model_copy(update=_REQUEST | {"revision": "b" * 64})
    monkeypatch.setattr(model_settings_api, "read_model_preferences", mock.read)
    monkeypatch.setattr(model_settings_api, "save_model_preferences", mock.save)
    monkeypatch.setattr(model_settings_api, "list_chat_models", mock.catalog)
    local = LlmSettings.model_validate({"model": _GEMMA, "base_url": "http://127.0.0.1:11434"})
    monkeypatch.setattr(model_settings_api, "get_local_llm", lambda: local)
    return mock


@pytest.fixture
def client(tmp_path: Path, store: Mock) -> Iterator[TestClient]:
    with TestClient(create_app(tmp_path), base_url=_URL) as browser:
        yield browser


def test_read_and_save_settings(
    client: TestClient, store: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    catalog = {"models": _MODELS, "ollama_available": True}
    response = client.get(_PATH, headers={"Sec-Fetch-Site": "same-origin"})
    assert response.status_code == 200
    assert response.json() == _CURRENT.model_dump() | catalog
    assert response.headers["Cache-Control"] == "no-store"
    store.save.assert_not_called()
    with caplog.at_level(logging.INFO, logger="uvicorn.monitor"):
        response = client.post(_PATH, headers=_HEADERS, json=_REQUEST)
    assert response.status_code == 200
    assert response.json() == store.save.return_value.model_dump() | catalog
    assert response.headers["Cache-Control"] == "no-store"
    store.save.assert_called_once_with(**_REQUEST)
    assert store.catalog.call_count == store.read.call_count == 2
    assert "route=/api/model-settings | status=200" in caplog.text
    assert _GEMMA not in caplog.text and _CURRENT.revision not in caplog.text


def test_late_catalog_cannot_commit_after_timeout(
    client: TestClient, store: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model_settings_api, "monotonic", Mock(side_effect=[0, 12]))
    response = client.post(_PATH, headers=_HEADERS, json=_REQUEST)
    assert response.status_code == 503
    store.save.assert_not_called()


@pytest.mark.parametrize("assistant", [None, "old"])
def test_offline_allows_return_to_codex_without_changing_assistant(
    client: TestClient, store: Mock, assistant: str | None
) -> None:
    current = _CURRENT.model_copy(update={"assistant_model": assistant, "agent_provider": "gemma"})
    store.read.return_value = current
    store.catalog.side_effect = LlmUnavailableError("private")
    offline = {"models": [], "ollama_available": False}
    assert client.get(_PATH, headers=_HEADERS).json() == current.model_dump() | offline
    body = {
        "agent_provider": "codex",
        "assistant_model": assistant,
        "gemma_retrieval": False,
        "revision": current.revision,
    }
    store.save.return_value = current.model_copy(update=body | {"revision": "c" * 64})
    response = client.post(_PATH, headers=_HEADERS, json=body)
    assert response.status_code == 200
    assert response.json() == store.save.return_value.model_dump() | offline
    store.save.assert_called_once_with(**body)


@pytest.mark.parametrize(
    ("enabled", "override", "assistant", "models", "status"),
    [
        (False, None, _GEMMA, _MODELS, 200),
        (False, _GEMMA, "local:small", _MODELS, 200),
        (False, None, "local:small", _MODELS, 422),
        (False, "local:small", _GEMMA, _MODELS, 422),
        (False, "gemma4:1b", _GEMMA, _MODELS, 422),
        (False, None, _GEMMA, None, 503),
        (True, None, "local:small", _MODELS, 422),
        (True, _GEMMA, "local:small", ["local:small"], 200),
        (True, None, _GEMMA, None, 200),
    ],
)
def test_validate_effective_retrieval_model_only_on_change(
    client: TestClient,
    store: Mock,
    enabled: bool,
    override: str | None,
    assistant: str,
    models: list[str] | None,
    status: int,
) -> None:
    current = _CURRENT.model_copy(
        update={
            "assistant_model": _GEMMA,
            "gemma_model": None,
            "gemma_retrieval": enabled,
            "retrieval_override": override,
        }
    )
    store.read.return_value = current
    if models is None:
        store.catalog.side_effect = LlmUnavailableError("private")
    else:
        store.catalog.return_value = models
    body = _REQUEST | {
        "agent_provider": "codex",
        "assistant_model": assistant,
        "gemma_retrieval": True,
    }
    store.save.return_value = current.model_copy(update=body | {"revision": "b" * 64})
    response = client.post(_PATH, headers=_HEADERS, json=body)
    assert response.status_code == status
    if status == 200:
        store.save.assert_called_once_with(**body)
        assert response.json()["gemma_retrieval"] is True
        assert response.json()["retrieval_override"] == override
    else:
        assert "private" not in response.text
        store.save.assert_not_called()


def test_disable_retrieval_offline(client: TestClient, store: Mock) -> None:
    current = _CURRENT.model_copy(update={"gemma_retrieval": True, "assistant_model": _GEMMA})
    store.read.return_value = current
    store.catalog.side_effect = LlmUnavailableError("private")
    body = _REQUEST | {"agent_provider": "codex", "assistant_model": _GEMMA}
    store.save.return_value = current.model_copy(update=body | {"revision": "b" * 64})
    response = client.post(_PATH, headers=_HEADERS, json=body)
    assert response.status_code == 200 and response.json()["gemma_retrieval"] is False
    store.save.assert_called_once_with(**body)


@pytest.mark.parametrize(
    ("options", "models", "status"),
    [
        ({"assistant_model": "old"}, None, 503),
        ({"agent_provider": "codex"}, None, 503),
        ({"assistant_model": "old"}, [], 422),
        ({"agent_provider": "codex"}, [_GEMMA], 422),
        ({"assistant_model": None}, _MODELS, 422),
        ({}, ["local:small"], 422),
    ],
)
def test_recheck_before_write(
    client: TestClient,
    store: Mock,
    options: dict[str, str | None],
    models: list[str] | None,
    status: int,
) -> None:
    assert client.get(_PATH, headers=_HEADERS).json()["models"] == _MODELS
    if models is None:
        store.catalog.side_effect = LlmUnavailableError("private")
    else:
        store.catalog.return_value = models
    response = client.post(_PATH, headers=_HEADERS, json=_REQUEST | options)
    assert response.status_code == status and list(response.json()) == ["detail"]
    assert "private" not in response.text
    store.save.assert_not_called()


def test_no_gemma_config_and_no_installed_models(client: TestClient, store: Mock) -> None:
    store.read.return_value = _CURRENT.model_copy(update={"gemma_model": None})
    store.catalog.return_value = []
    result = client.get(_PATH, headers=_HEADERS).json()
    assert result["models"] == [] and result["ollama_available"] and result["gemma_model"] is None
    store.catalog.return_value = _MODELS
    assert client.post(_PATH, headers=_HEADERS, json=_REQUEST).status_code == 422
    store.save.assert_not_called()


@pytest.mark.parametrize("is_gemma", [True, False])
def test_only_new_selections_must_be_installed(
    client: TestClient, store: Mock, is_gemma: bool
) -> None:
    if is_gemma:
        store.read.return_value = _CURRENT.model_copy(update={"agent_provider": "gemma"})
        body = _REQUEST
        store.catalog.return_value = ["local:small"]
    else:
        body = _REQUEST | {"assistant_model": "old"}
        store.catalog.return_value = [_GEMMA]
    store.save.return_value = _CURRENT.model_copy(update=body | {"revision": "f" * 64})
    response = client.post(_PATH, headers=_HEADERS, json=body)
    assert response.status_code == 200
    store.save.assert_called_once_with(**body)


def test_stale_and_concurrent_changes(client: TestClient, store: Mock) -> None:
    stale = _REQUEST | {"revision": "d" * 64}
    response = client.post(_PATH, headers=_HEADERS, json=stale)
    assert response.status_code == 409
    store.catalog.assert_not_called()
    store.save.assert_not_called()
    store.save.side_effect = ModelPreferencesConflictError("private")
    conflict = client.post(_PATH, headers=_HEADERS, json=_REQUEST)
    assert conflict.status_code == 409 and conflict.json() == response.json()
    assert "private" not in conflict.text
    store.save.assert_called_once_with(**_REQUEST)


def test_service_errors_are_sanitized(
    client: TestClient, store: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    store.save.side_effect = OSError("private")
    response = client.post(_PATH, headers=_HEADERS, json=_REQUEST)
    assert response.status_code == 503 and "private" not in response.text
    store.read.side_effect = ValueError("private")
    response = client.get(_PATH, headers=_HEADERS)
    assert response.status_code == 503 and list(response.json()) == ["detail"]
    assert "private" not in response.text + caplog.text
    assert any(record.levelno == logging.ERROR for record in caplog.records)


def test_forbid_extra_fields_and_invalid_input(client: TestClient, store: Mock) -> None:
    for body in (
        {},
        _REQUEST | {"agent_provider": "other"},
        _REQUEST | {"revision": "A" * 64},
        _REQUEST | {"assistant_model": "private:cloud"},
        _REQUEST | {"assistant_model": True},
        {key: value for key, value in _REQUEST.items() if key != "gemma_retrieval"},
        _REQUEST | {"gemma_retrieval": "true"},
        _REQUEST | {"gemma_retrieval": 1},
        _REQUEST | {"gemma_retrieval": None},
        _REQUEST | {"retrieval_override": _GEMMA},
        _REQUEST | {"gemma_model": "private"},
        _REQUEST | {"auto_route": True},
        _REQUEST | {"models": ["private"]},
    ):
        response = client.post(_PATH, headers=_HEADERS, json=body)
        assert response.status_code == 422 and list(response.json()) == ["detail"]
        assert "private" not in response.text
    headers = _HEADERS | {"Content-Type": "application/json"}
    duplicate = b'{"agent_provider":"codex",' + json.dumps(_REQUEST).encode()[1:]
    for raw in (duplicate, b"\xff"):
        assert client.post(_PATH, headers=headers, content=raw).status_code == 422
    assert client.post(_PATH, headers=headers, content=b" " * 4097).status_code == 413
    store.read.assert_not_called()
    store.save.assert_not_called()


def test_require_same_origin_json(client: TestClient, store: Mock) -> None:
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
    assert client.get(_PATH + "?x", headers=_HEADERS).status_code == 400
    assert client.post(_PATH + "?x", headers=_HEADERS, json=_REQUEST).status_code == 400
    assert client.post(_PATH, headers=_HEADERS, content=b"{}").status_code == 415
    store.read.assert_not_called()
    store.catalog.assert_not_called()
    store.save.assert_not_called()
