"""模拟 Ollama 传输，保留 LangChain、开发日志和临时会话库。"""

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree

import httpx
import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.runnables.config import set_config_context

from backend.config import DevelopmentContextSettings, DevelopmentLogSettings, DevelopmentSettings
from backend.config.settings import GemmaStages, LlmSettings
from workbench.agents import Role
from workbench.agents.role_agents import WORKBENCH_SCOPE
from workbench.context.context_compression import ContextCompressionError, PreparedContext
from workbench.context.context_session import load_chat_history, save_chat_reply
from workbench.context.context_store import ContextStore, ContextSummary
from workbench.evaluation.history_eval import _measure
from workbench.logger import (
    configure_llm_logging,
    get_request_id,
    log_event,
    request_context,
    shutdown_llm_logging,
)
from workbench.models.codex_model import CodexChatModel
from workbench.models.material_selection import use_gemma_material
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
_GEMMA = _LOCAL.model_copy(update={"model": "gemma4:fixture", "num_ctx": 8192})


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


def _response(
    request: httpx.Request, reason: str = "stop", *, text: str = "private-摘要"
) -> httpx.Response:
    return httpx.Response(
        200,
        request=request,
        json={
            "model": json.loads(request.content)["model"],
            "done": True,
            "done_reason": reason,
            "message": {"role": "assistant", "content": text},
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


def _short_messages(store: ContextStore) -> list[BaseMessage]:
    prior = uuid4().hex
    load_chat_history(
        store, ChatRequest(session_id=store.session_id, text="private-历史"), prior, is_resume=False
    )
    save_chat_reply(store, prior, "private-旧授权")
    history = load_chat_history(
        store,
        ChatRequest(session_id=store.session_id, text=_CURRENT),
        get_request_id(),
        is_resume=False,
    )
    return [
        SystemMessage("private-规则", additional_kwargs={WORKBENCH_SCOPE: True}),
        *history,
        HumanMessage("private-本轮澄清"),
        AIMessage("private-本轮任务材料"),
        HumanMessage(_CURRENT),
    ]


def _workbench(role: Role | None = None) -> CodexChatModel:
    return CodexChatModel(
        settings=DevelopmentSettings(
            enabled=True,
            project_retrieval="gemma_code",
            standard_tools=True,
            context=DevelopmentContextSettings(enabled=True, summary_provider="codex"),
        ),
        cache=False,
        role=role,
    )


@pytest.mark.parametrize("tools", [True, False])
def test_required_summary_keeps_current_material_and_source_selection(
    store: ContextStore, tools: bool
) -> None:
    messages = _short_messages(store)
    request_id = get_request_id()
    calls: list[str] = []

    def send(client: httpx.Client, request: httpx.Request, **kwargs: object) -> httpx.Response:
        data = json.loads(request.content)
        assert data["model"] == _GEMMA.model and not data.get("tools")
        assert "合并重复信息" in data["messages"][0]["content"]
        calls.append(data["messages"][-1]["content"])
        return _response(request)

    with (
        patch("workbench.models.local_summary.get_assist_llm", return_value=_GEMMA),
        patch.object(httpx.Client, "send", autospec=True, side_effect=send),
        patch("workbench.models.codex_model.resolve_codex_cli", return_value="codex"),
        patch("workbench.models.codex_model.read_changes", return_value=None),
        patch("workbench.models.codex_model.build_source_context", return_value="private-源码"),
        patch("workbench.models.codex_model.CodexCall.invoke", return_value="答复") as cli,
    ):
        with use_gemma_material(True, GemmaStages.all_enabled().model_copy(update={"i": False})):
            baseline = _workbench()._prepare_input(
                messages, prefix="", schema_text="", request_id=request_id
            )
        assert baseline.summary_id is None and not calls
        stages = GemmaStages.all_disabled().model_copy(update={"i": True, "g": tools})
        with use_gemma_material(True, stages):
            with set_config_context(
                {"configurable": {"jobpilot_request_id": request_id}}
            ) as context:
                context.run(_workbench().invoke, messages)
            with set_config_context(
                {"configurable": {"jobpilot_request_id": request_id, "jobpilot_phase": "task"}}
            ) as context:
                context.run(_workbench(Role.BACKEND_DEVELOPER).invoke, messages)
    assert len(calls) == 1 and "private-旧授权" in calls[0] and "private-历史" in calls[0]
    assert "private-本轮" not in calls[0] and _CURRENT not in calls[0]
    assert cli.call_count == 2
    for call in cli.call_args_list:
        prompt = call.kwargs["prompt"]
        assert (
            "private-摘要" in prompt
            and "private-历史" not in prompt
            and "private-旧授权" not in prompt
        )
        assert (
            _CURRENT in prompt and "private-本轮任务材料" in prompt and "private-本轮澄清" in prompt
        )
    assert "private-源码" in cli.call_args.kwargs["prompt"]
    assert ("同参重读" in cli.call_args.kwargs["prompt"]) == tools
    summary = store.get_summary()
    assert summary and summary.model == _GEMMA.model
    assert store.messages_for_summary(summary.summary_id) == store.list_messages()[:2]
    assert [u.phase for u in store.usages_for_summary(summary.summary_id)] == ["intent", "task"]


def test_required_summary_rejects_mixed_lineage_and_rebuilds(store: ContextStore) -> None:
    messages = _short_messages(store)
    original = store.list_messages()
    parent = ContextSummary(
        request_id=original[0].request_id,
        version=1,
        content="旧版",
        model="codex",
        tokens_before=200,
        tokens_after=90,
    )
    store.save_summary(parent, message_ids=[original[0].message_id])
    current = parent.model_copy(
        update={
            "model": _GEMMA.model,
            "version": 2,
            "summary_id": uuid4().hex,
            "parent_summary_id": parent.summary_id,
            "content": "混合版",
        }
    )
    store.save_summary(current, message_ids=[original[1].message_id])
    with (
        use_gemma_material(True),
        patch("workbench.models.local_summary.get_assist_llm", return_value=_GEMMA),
        patch.object(
            httpx.Client, "send", side_effect=lambda request, **kw: _response(request)
        ) as send,
    ):
        _prepare(messages)
    latest = store.get_summary()
    assert latest and latest.version == 3 and latest.parent_summary_id is None
    assert store.messages_for_summary(latest.summary_id) == original[:2]
    assert send.call_count == 1 and "混合版" not in send.call_args.args[0].content.decode()


def test_required_summary_extends_matching_parent_even_under_budget(store: ContextStore) -> None:
    messages = _short_messages(store)
    with (
        use_gemma_material(True),
        patch("workbench.models.local_summary.get_assist_llm", return_value=_GEMMA),
        patch.object(
            httpx.Client, "send", side_effect=lambda request, **kw: _response(request)
        ) as send,
    ):
        first = _prepare(messages)
        save_chat_reply(store, get_request_id(), "新增答复")
        with request_context() as current:
            log_event("request.started", "开发请求开始")
            history = load_chat_history(
                store,
                ChatRequest(session_id=store.session_id, text="下一问"),
                current,
                is_resume=False,
            )
            following = _prepare([*history, HumanMessage("下一问")])
    assert first.summary_id and following.summary_id != first.summary_id and send.call_count == 2
    source = json.loads(send.call_args.args[0].content)["messages"][-1]["content"]
    assert "private-摘要" in source and "新增答复" in source and "private-旧授权" not in source
    latest = store.get_summary()
    assert latest and latest.parent_summary_id == first.summary_id
    assert store.messages_for_summary(latest.summary_id) == store.list_messages()[:4]
    assert [u.phase for u in store.usages_for_summary(first.summary_id)] == ["summary"]


def test_required_summary_no_source_or_unavailable_never_uses_codex(store: ContextStore) -> None:
    messages = _short_messages(store)
    with (
        use_gemma_material(True),
        patch("workbench.models.codex_model.CodexCall.invoke") as cli,
        patch.object(httpx.Client, "send", side_effect=httpx.ReadTimeout("private")) as send,
    ):
        assert _prepare([messages[0], *messages[3:]]).summary_id is None
        with pytest.raises(ContextCompressionError, match="Gemma"):
            _prepare(messages)
        assert not send.called
        with (
            patch("workbench.models.local_summary.get_assist_llm", return_value=_GEMMA),
            pytest.raises(UnconfirmedResultError),
        ):
            _workbench()._prepare_input(
                messages, prefix="", schema_text="", request_id=get_request_id()
            )
        assert send.call_count == 1 and not cli.called and not store.get_summary()


def test_history_evaluation_checks_facts_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "history-fixture"
    folder.mkdir()
    monkeypatch.setattr(Path, "home", lambda: folder)
    monkeypatch.setattr("workbench.models.local_summary.get_assist_llm", lambda task: _GEMMA)
    monkeypatch.setattr(
        "workbench.evaluation.history_eval.get_development_settings", lambda: _workbench().settings
    )
    with (
        patch.object(
            httpx.Client,
            "send",
            side_effect=lambda request, **kw: _response(
                request, text="JP-472 只读，17 条重复记录，来源字段待核实。"
            ),
        ) as send,
        patch("workbench.models.codex_model.CodexCall.invoke") as cli,
    ):
        report = _measure(folder)
    assert report["status"] == "passed" and report["verified"] is True
    assert report["usage"] and send.call_count == 1 and not cli.called
