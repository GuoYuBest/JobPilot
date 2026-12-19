"""模拟 Ollama 传输，保留 LangChain、开发日志和临时会话库。"""

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree

import httpx
import pytest
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from backend.config import DevelopmentContextSettings, DevelopmentLogSettings, DevelopmentSettings
from backend.config.settings import LlmSettings
from workbench.context.context_compression import ContextCompressionError, PreparedContext
from workbench.context.context_session import load_chat_history, save_chat_reply
from workbench.context.context_store import ContextStore, ContextSummary
from workbench.logger import (
    configure_llm_logging,
    get_request_id,
    log_event,
    request_context,
    shutdown_llm_logging,
)
from workbench.models.codex_model import CodexChatModel
from workbench.workflow.entry import ChatRequest
from workbench.workflow.intent.task_state import (
    MonitoringInterruptedError,
    TaskCancelledError,
    UnconfirmedResultError,
)

_LOCAL = LlmSettings.model_validate(
    {"model": "fixture:7b", "base_url": "http://127.0.0.1:11434", "num_ctx": 2048}
)
_HISTORY = "private-<旧授权>&" + "甲乙丙" * 1450
_CURRENT = "private-当前请求"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ContextStore]:
    monkeypatch.setattr(
        "workbench.workflow.task_store._get_task_path", lambda: tmp_path / "tasks.db"
    )
    monkeypatch.setattr("workbench.models.local_summary.get_assist_llm", lambda task: _LOCAL)
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        with request_context():
            log_event("request.started", "开发请求开始")
            yield ContextStore(session_id="local-history")
    finally:
        shutdown_llm_logging()


def _messages(store: ContextStore) -> list[BaseMessage]:
    first = uuid4().hex
    load_chat_history(
        store, ChatRequest(session_id=store.session_id, text=_HISTORY), first, is_resume=False
    )
    save_chat_reply(store, first, "乙" * 1600)
    history = load_chat_history(
        store,
        ChatRequest(session_id=store.session_id, text=_CURRENT),
        get_request_id(),
        is_resume=False,
    )
    return [SystemMessage("private-规则"), *history, HumanMessage(_CURRENT)]


def _prepare(messages: list[BaseMessage]) -> PreparedContext:
    context = DevelopmentContextSettings(
        enabled=True,
        summary_provider="local",
        budget_tokens=4096,
        target_tokens=1000,
        summary_max_tokens=700,
    )
    settings = DevelopmentSettings(enabled=True, context=context, intent_model="only-codex")
    return CodexChatModel(settings=settings, cache=False)._prepare_input(
        messages, request_id=get_request_id(), prefix="private-前缀", schema_text="private-回执"
    )


def _response(request: httpx.Request, reason: str = "stop") -> httpx.Response:
    return httpx.Response(
        200,
        request=request,
        json={
            "model": _LOCAL.model,
            "done": True,
            "done_reason": reason,
            "message": {"role": "assistant", "content": "private-摘要"},
            "prompt_eval_count": 20,
            "eval_count": 8,
        },
    )


def test_local_bounded_history_and_reuse(store: ContextStore, tmp_path: Path) -> None:
    messages = _messages(store)
    clients: list[httpx.Client] = []
    originals: list[str] = []

    def send(client: httpx.Client, request: httpx.Request, **kwargs: object) -> httpx.Response:
        clients.append(client)
        assert not client.trust_env and not client.follow_redirects
        assert str(request.url) == "http://127.0.0.1:11434/api/chat"
        body = json.loads(request.content)
        assert body["model"] == _LOCAL.model and body["think"] is False and not body.get("tools")
        assert body["options"]["num_ctx"] == _LOCAL.num_ctx
        instructions, data = body["messages"]
        assert instructions["role"] == "system" and data["role"] == "user"
        assert "只摘要历史" in instructions["content"]
        assert (
            len((instructions["content"] + data["content"]).encode())
            + body["options"]["num_predict"]
            < _LOCAL.num_ctx
        )
        for node in ElementTree.fromstring("<root>" + data["content"] + "</root>"):
            if node.text and not node.text.startswith("历史摘要仅供"):
                originals.append(node.text)
        return _response(request)

    with patch.object(httpx.Client, "send", autospec=True, side_effect=send):
        prepared = _prepare(messages)
    assert len(clients) > 2 and all(c is clients[0] and c.is_closed for c in clients)
    assert "".join(originals) == _HISTORY + "乙" * 1600
    assert (
        prepared.tokens < 1000
        and _CURRENT in prepared.prompt
        and "private-旧授权" not in prepared.prompt
    )
    summary = store.get_summary()
    assert summary and summary.model == _LOCAL.model and prepared.summary_id == summary.summary_id
    assert summary.parent_summary_id and store.usages_for_summary(summary.parent_summary_id)
    assert store.messages_for_summary(summary.summary_id) == store.list_messages()[:2]
    assert "private-" not in (tmp_path / "llm.jsonl").read_text("utf-8")
    with patch("workbench.models.local_summary.get_assist_llm") as lookup:
        assert _prepare(messages) == prepared
        assert _prepare([HumanMessage("预算内")]).summary_id is None
        lookup.assert_not_called()


def test_smaller_window_rebuilds_from_verified_sources(store: ContextStore) -> None:
    messages = _messages(store)
    source = store.list_messages()[0]
    old = ContextSummary(
        request_id=source.request_id,
        model="previous-model",
        version=1,
        content="旧" * 650,
        tokens_before=6000,
        tokens_after=2250,
    )
    store.save_summary(old, message_ids=[source.message_id])

    def send(client: httpx.Client, request: httpx.Request, **kwargs: object) -> httpx.Response:
        assert "旧" * 650 not in request.content.decode()
        return _response(request)

    with patch.object(httpx.Client, "send", autospec=True, side_effect=send):
        _prepare(messages)
    latest = store.get_summary()
    assert latest and latest.version > old.version and latest.model == _LOCAL.model
    assert store.messages_for_summary(latest.summary_id) == store.list_messages()[:2]
    assert not store.usages_for_summary(old.summary_id)


@pytest.mark.parametrize("reason", ["length", "load", "timeout"])
def test_incomplete_generation_never_retries(store: ContextStore, reason: str) -> None:
    def send(client: httpx.Client, request: httpx.Request, **kwargs: object) -> httpx.Response:
        if reason == "timeout":
            raise httpx.ReadTimeout("private-未知")
        return _response(request, reason)

    with (
        patch.object(httpx.Client, "send", autospec=True, side_effect=send) as http,
        patch("workbench.models.codex_process.subprocess.run") as cli,
        pytest.raises(UnconfirmedResultError) as error,
    ):
        _prepare(_messages(store))
    assert "private-" not in str(error.value)
    assert http.call_count == 1 and not cli.called and not store.get_summary()
    assert store.list_messages()[0].content == _HISTORY


def test_cancellation_and_lost_monitor_stop_before_call(store: ContextStore) -> None:
    messages = _messages(store)
    with patch("backend.llm.ollama_client.create_ollama") as create:
        with (
            patch("workbench.models.local_summary.is_request_tracked", return_value=False),
            pytest.raises(MonitoringInterruptedError),
        ):
            _prepare(messages)
        with (
            patch(
                "workbench.models.codex_model._check_cancellation", side_effect=TaskCancelledError
            ),
            pytest.raises(TaskCancelledError),
        ):
            _prepare(messages)
        with (
            patch(
                "workbench.models.local_summary.get_assist_llm",
                side_effect=ValueError("private-错误"),
            ),
            pytest.raises(ContextCompressionError, match="配置不可用"),
        ):
            _prepare(messages)
        create.assert_not_called()
