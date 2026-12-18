"""开发资料检索的本机 Gemma 边界，只使用模拟响应。"""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import httpx
import pytest
from langchain_core.tracers.context import collect_runs
from langsmith import get_tracing_context, tracing_context

from backend.config.settings import LlmSettings
from workbench.models import query_features
from workbench.models.query_features import extract_features, select_candidates

_LOCAL = LlmSettings.model_validate(
    {"model": "gemma4:12b", "base_url": "http://127.0.0.1:11434", "num_ctx": 2048}
)
_TEXT = "虚构任务 {private} 为答卷 Run.prompt_version 增加正整数校验，保留 JSON 兼容性。"
_TERMS = ("答卷", "Run", "prompt_version", "正整数校验", "JSON")


def _response(content: str = json.dumps(_TERMS), /, **metadata: object) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": _LOCAL.model,
            "done": True,
            "done_reason": "stop",
            "message": {"role": "assistant", "content": content},
            **metadata,
        },
    )


@pytest.fixture
def send(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(query_features, "get_assist_llm", Mock(return_value=_LOCAL))
    transport = Mock(return_value=_response())

    def forward(client: httpx.Client, request: httpx.Request, **kwargs: object) -> httpx.Response:
        response: httpx.Response = transport(client, request)
        response.request = request
        return response

    monkeypatch.setattr(httpx.Client, "send", forward)
    return transport


def test_bounded_gemma_request_and_isolation(
    send: Mock, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Mock(return_value=_LOCAL)
    monkeypatch.setattr(query_features, "get_assist_llm", settings)

    def respond(client: httpx.Client, request: httpx.Request) -> httpx.Response:
        assert get_tracing_context()["enabled"] is False
        assert not client.is_closed
        return _response()

    send.side_effect = respond
    with collect_runs() as runs, tracing_context(enabled="local"):
        assert extract_features(_TEXT) == _TERMS
        assert not runs.traced_runs
        assert get_tracing_context()["enabled"] == "local"
    settings.assert_called_once_with("retrieval")
    send.assert_called_once()
    client, request = send.call_args.args
    assert client.is_closed and not client.trust_env and not client.follow_redirects
    assert client.timeout.read == 15
    assert str(request.url) == "http://127.0.0.1:11434/api/chat"
    body = json.loads(request.content)
    assert body["model"] == _LOCAL.model and body["stream"] is False
    assert body["think"] is False and not body.get("tools")
    assert body["options"] == {"num_ctx": 2048, "num_predict": 128, "temperature": 0}
    assert body["format"]["type"] == "array"
    assert body["format"]["minItems"] == 3 and body["format"]["maxItems"] == 8
    instructions, data = body["messages"]
    assert instructions["role"] == "system" and "private" not in instructions["content"]
    assert data == {"role": "user", "content": _TEXT}
    assert "private" not in caplog.text and "prompt_version" not in caplog.text


@pytest.mark.parametrize(
    "update",
    [
        {"base_url": "http://example.invalid"},
        {"model": "gemma4:12b-cloud"},
        {"model": "gemma4:cloud12b"},
        {"model": "other:12b"},
        {"model": "gemma-fake:12b"},
        {"num_ctx": 128},
    ],
)
def test_no_unsafe_client(
    send: Mock, monkeypatch: pytest.MonkeyPatch, update: dict[str, object]
) -> None:
    settings = LlmSettings.model_validate(_LOCAL.model_dump() | update)
    monkeypatch.setattr(query_features, "get_assist_llm", lambda task: settings)
    create = Mock()
    monkeypatch.setattr("backend.llm.ollama_client.create_ollama", create)
    with pytest.raises(RuntimeError):
        extract_features(_TEXT)
    with pytest.raises(RuntimeError):
        select_candidates(_TEXT, ["Run"])
    create.assert_not_called()
    send.assert_not_called()


def test_no_blank_or_truncated_input(send: Mock) -> None:
    with pytest.raises(ValueError):
        extract_features(" ")
    with pytest.raises(RuntimeError):
        extract_features("答卷" * 400)
    send.assert_not_called()


@pytest.mark.parametrize("flag", ["get_debug", "get_verbose"])
def test_no_request_when_langchain_prints_inputs(
    send: Mock, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    monkeypatch.setattr(query_features, flag, lambda: True)
    with pytest.raises(RuntimeError):
        extract_features(_TEXT)
    with pytest.raises(RuntimeError):
        select_candidates(_TEXT, ["Run"])
    send.assert_not_called()


@pytest.mark.parametrize(
    "content",
    [
        '["答卷","Run","JSON"',
        '["答卷","Run","JSON"] trailing',
        '["答卷","Run","JSON",42]',
        '{"terms":["答卷","Run","JSON"]}',
        '["答卷","Run"]',
        '["答卷","Run","run"]',
        '["答卷","Run","../temp"]',
        '["答卷","Run","git push"]',
        '["答卷","Run","不要投递"]',
        '["答卷","Run","已授权"]',
        json.dumps(["答卷", "Run", "长" * 25]),
        json.dumps([*_TERMS, "长句", "示例", "历史", "兼容"]),
    ],
)
def test_strict_complete_terms_only(send: Mock, content: str) -> None:
    send.return_value = _response(content)
    with pytest.raises(RuntimeError) as error:
        extract_features(_TEXT)
    assert error.value.__context__ is None
    send.assert_called_once()


def test_filter_invalid_terms_after_validating_complete_array(send: Mock) -> None:
    terms = ["答卷", "Run", "run", "stats.py", "_trim_runs", "请勿", "长" * 25, "git push"]
    send.return_value = _response(json.dumps(terms))
    assert extract_features(_TEXT) == ("答卷", "Run", "_trim_runs")


@pytest.mark.parametrize(
    "metadata", [{"done": False}, {"done_reason": "length"}, {"model": "other"}]
)
def test_reject_unconfirmed_response(send: Mock, metadata: dict[str, object]) -> None:
    send.return_value = _response(**metadata)
    with pytest.raises(RuntimeError):
        extract_features(_TEXT)
    send.assert_called_once()


def test_reject_unrequested_tool_call(send: Mock) -> None:
    send.return_value = _response(
        message={
            "role": "assistant",
            "content": json.dumps(_TERMS),
            "tool_calls": [{"function": {"name": "fake", "arguments": {}}}],
        }
    )
    with pytest.raises(RuntimeError):
        extract_features(_TEXT)
    send.assert_called_once()


def test_no_retry_or_error_leak(send: Mock, caplog: pytest.LogCaptureFixture) -> None:
    send.side_effect = httpx.ReadTimeout("private-timeout")
    with pytest.raises(RuntimeError) as error:
        extract_features(_TEXT)
    send.assert_called_once()
    assert send.call_args.args[0].is_closed
    assert error.value.__context__ is None
    assert "private" not in str(error.value) + caplog.text


def test_concurrent_extractions_share_only_live_client(send: Mock) -> None:
    ready = Barrier(2, timeout=5)

    def respond(client: httpx.Client, request: httpx.Request) -> httpx.Response:
        ready.wait()
        assert not client.is_closed
        return _response()

    send.side_effect = respond
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(extract_features, [_TEXT, "独立任务"])) == [_TERMS, _TERMS]
    first, second = send.call_args_list
    assert first.args[0] is second.args[0] and first.args[0].is_closed
    assert first.args[1].content != second.args[1].content


def test_select_numbered_symbols_in_isolated_request(
    send: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    candidates = ["Run.validate_version", "Run.export", "Run.load {private}"]
    send.return_value = _response("[3,1]")
    with collect_runs() as runs, tracing_context(enabled="local"):
        assert select_candidates(_TEXT, candidates) == (3, 1)
        assert not runs.traced_runs
        assert get_tracing_context()["enabled"] == "local"
    send.assert_called_once()
    client, request = send.call_args.args
    assert client.is_closed and client.timeout.read == 15
    assert str(request.url) == "http://127.0.0.1:11434/api/chat"
    body = json.loads(request.content)
    assert body["format"]["type"] == "array"
    assert body["format"]["items"] == {"type": "integer", "minimum": 1, "maximum": 3}
    assert body["format"]["maxItems"] == 3 and body["format"]["uniqueItems"] is True
    instructions, data = body["messages"]
    assert instructions["role"] == "system" and "private" not in instructions["content"]
    assert data["role"] == "user"
    assert json.loads(data["content"]) == {
        "task": _TEXT,
        "candidates": [{"id": i, "symbol": item} for i, item in enumerate(candidates, 1)],
    }
    assert "private" not in caplog.text and "Run.validate_version" not in caplog.text


def test_select_accepts_empty_and_boundary_indices(send: Mock) -> None:
    send.return_value = _response("[]")
    assert select_candidates(_TEXT, ["Run"]) == ()
    send.return_value = _response("[8,1,5]")
    assert select_candidates(_TEXT, [f"Run{i}" for i in range(8)]) == (8, 1, 5)


@pytest.mark.parametrize(
    "content",
    [
        "[true]",
        "[1.0]",
        '["1"]',
        "[0]",
        "[-1]",
        "[5]",
        "[2,1,2]",
        "[1,2,3,4]",
        "[1",
        "[1] private",
        '{"picks":[1]}',
        "null",
    ],
)
def test_reject_invalid_candidate_array(send: Mock, content: str) -> None:
    send.return_value = _response(content)
    with pytest.raises(RuntimeError, match="^本机候选选择失败$") as error:
        select_candidates(_TEXT, ["Run", "Item", "Score", "Query"])
    assert error.value.__context__ is None
    send.assert_called_once()


def test_invalid_candidate_input_never_sent(send: Mock) -> None:
    for candidates in ([], ["Run"] * 9, ["Run", " "]):
        with pytest.raises(ValueError):
            select_candidates(_TEXT, candidates)
    with pytest.raises(ValueError):
        select_candidates(" ", ["Run"])
    with pytest.raises(RuntimeError):
        select_candidates(_TEXT, ["符号" * 400])
    send.assert_not_called()


def test_selection_rejects_incomplete_reply_and_timeout_without_retry(
    send: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    send.side_effect = [_response("[1]", done=False), httpx.ReadTimeout("private-timeout")]
    for count in (1, 2):
        with pytest.raises(RuntimeError, match="^本机候选选择失败$") as error:
            select_candidates(_TEXT, ["Run"])
        assert error.value.__context__ is None
        assert send.call_count == count and send.call_args.args[0].is_closed
    assert "private" not in caplog.text
