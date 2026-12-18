"""用虚构 HTTP 回执核对本机角色推理，不连接 Ollama。"""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import httpx
import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage, HumanMessage
from langchain_core.tracers.context import collect_runs
from langsmith import get_tracing_context, tracing_context

from backend.config.settings import LlmSettings
from workbench.models import gemma_client
from workbench.models.gemma_client import invoke_gemma, open_gemma_client

_LOCAL = LlmSettings.model_validate(
    {"model": "gemma4:12b", "base_url": "http://127.0.0.1:11434", "num_ctx": 2048}
)
_MESSAGES: list[BaseMessage] = [HumanMessage("private input")]


def _reply(**changes: object) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": _LOCAL.model,
            "done": True,
            "done_reason": "stop",
            "message": {"role": "assistant", "content": "private reply"},
            "prompt_eval_count": 2000,
            "eval_count": 48,
            **changes,
        },
    )


@pytest.fixture
def send(monkeypatch: pytest.MonkeyPatch) -> Mock:
    transport = Mock(return_value=_reply())

    def forward(client: httpx.Client, request: httpx.Request, **kwargs: object) -> httpx.Response:
        assert get_tracing_context()["enabled"] is False
        response: httpx.Response = transport(client, request)
        response.request = request
        return response

    monkeypatch.setattr(httpx.Client, "send", forward)
    return transport


@pytest.mark.parametrize("schema", [None, {"type": "object"}])
def test_single_turn_isolated_request(
    send: Mock, schema: dict[str, str] | None, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        collect_runs() as runs,
        tracing_context(enabled="local"),
        open_gemma_client(_LOCAL) as client,
    ):
        reply = invoke_gemma(client, _LOCAL, _MESSAGES, schema=schema, output_limit=48)
        assert not runs.traced_runs and get_tracing_context()["enabled"] == "local"
    assert reply.usage_metadata and reply.usage_metadata["total_tokens"] == 2048
    send.assert_called_once()
    http, request = send.call_args.args
    assert http.is_closed and not http.trust_env and not http.follow_redirects
    data = json.loads(request.content)
    assert data["model"] == _LOCAL.model and data.get("format") == schema
    assert data["stream"] is False and data["think"] is False and not data.get("tools")
    assert data["options"] == {"temperature": 0, "num_ctx": 2048, "num_predict": 48}
    assert "private" not in caplog.text


def test_client_lifetime_per_settings(send: Mock) -> None:
    ready = Barrier(2, timeout=5)

    def worker(settings: LlmSettings) -> None:
        with open_gemma_client(settings) as client:
            ready.wait()
            invoke_gemma(client, settings, _MESSAGES, schema=None, output_limit=48)

    other = _LOCAL.model_copy(update={"timeout_seconds": 15})
    with open_gemma_client(_LOCAL) as active, ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(worker, [_LOCAL, other]))
        clients = {call.args[0].timeout.read: call.args[0] for call in send.call_args_list}
        assert clients[15].is_closed and not clients[_LOCAL.timeout_seconds].is_closed
        with pytest.raises(RuntimeError):
            invoke_gemma(active, other, _MESSAGES, schema=None, output_limit=48)
    assert clients[_LOCAL.timeout_seconds].is_closed
    with pytest.raises(RuntimeError):
        invoke_gemma(active, _LOCAL, _MESSAGES, schema=None, output_limit=48)
    assert send.call_count == 2


@pytest.mark.parametrize(
    "overrides",
    [
        {"base_url": "http://example.invalid"},
        {"model": "other:4b"},
        {"model": "gemma4:cloud12b"},
    ],
)
def test_disallowed_endpoint_or_model(overrides: dict[str, str], send: Mock) -> None:
    settings = LlmSettings.model_validate(_LOCAL.model_dump() | overrides)
    with pytest.raises(RuntimeError), open_gemma_client(settings):
        pytest.fail("不应取得客户端")
    send.assert_not_called()


@pytest.mark.parametrize("flag", ["get_debug", "get_verbose"])
def test_debug_rechecked_before_inference(
    flag: str, monkeypatch: pytest.MonkeyPatch, send: Mock
) -> None:
    with open_gemma_client(_LOCAL) as client:
        monkeypatch.setattr(gemma_client, flag, lambda: True)
        with pytest.raises(RuntimeError):
            invoke_gemma(client, _LOCAL, _MESSAGES, schema=None, output_limit=48)
    send.assert_not_called()


def test_instance_callbacks_never_receive_prompt(send: Mock) -> None:
    with open_gemma_client(_LOCAL) as client:
        client.callbacks = [BaseCallbackHandler()]
        with pytest.raises(RuntimeError):
            invoke_gemma(client, _LOCAL, _MESSAGES, schema=None, output_limit=48)
    send.assert_not_called()


def test_mismatched_usage_is_rejected(send: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    with open_gemma_client(_LOCAL) as client:
        reply = invoke_gemma(client, _LOCAL, _MESSAGES, schema=None, output_limit=48)
        reply.response_metadata["eval_count"] = 47
        monkeypatch.setattr(type(client), "invoke", Mock(return_value=reply))
        with pytest.raises(RuntimeError):
            invoke_gemma(client, _LOCAL, _MESSAGES, schema=None, output_limit=48)
    send.assert_called_once()


@pytest.mark.parametrize(
    "changes",
    [
        {"model": "other"},
        {"done": False},
        {"done_reason": "length"},
        {"message": {"role": "assistant", "content": " "}},
        {
            "message": {
                "role": "assistant",
                "content": "x",
                "tool_calls": [{"function": {"name": "fake", "arguments": {}}}],
            }
        },
        {"prompt_eval_count": None},
        {"prompt_eval_count": 2001},
        {"prompt_eval_count": 10, "eval_count": 49},
        {"eval_count": 0},
    ],
)
def test_reject_invalid_generation(send: Mock, changes: dict[str, object]) -> None:
    send.return_value = _reply(**changes)
    with open_gemma_client(_LOCAL) as client, pytest.raises(RuntimeError):
        invoke_gemma(client, _LOCAL, _MESSAGES, schema=None, output_limit=48)
    send.assert_called_once()


def test_failure_is_sanitized_and_not_retried(send: Mock, caplog: pytest.LogCaptureFixture) -> None:
    send.side_effect = httpx.ReadTimeout("private timeout")
    with open_gemma_client(_LOCAL) as client:
        for limit in (True, 0, _LOCAL.num_ctx):
            with pytest.raises(RuntimeError):
                invoke_gemma(client, _LOCAL, _MESSAGES, schema=None, output_limit=limit)
        send.assert_not_called()
        with pytest.raises(RuntimeError) as failure:
            invoke_gemma(client, _LOCAL, _MESSAGES, schema=None, output_limit=48)
    assert failure.value.__context__ is None
    assert "private" not in str(failure.value) + caplog.text
    send.assert_called_once()
