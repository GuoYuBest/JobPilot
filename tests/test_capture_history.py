"""I 的真实压缩链和使用记录。只模拟本机传输和下游 CLI。"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables.config import set_config_context

from backend.config import DevelopmentContextSettings, DevelopmentLogSettings, DevelopmentSettings
from backend.config.settings import CaptureSettings, GemmaStages, LlmSettings
from workbench.capture.session import capture_request, current, development_cli
from workbench.context.context_compression import ContextCompressionError
from workbench.context.context_session import (
    ContextPersistenceError,
    load_chat_history,
    save_chat_reply,
)
from workbench.context.context_store import ContextStore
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
from workbench.workflow.intent.task_state import UnconfirmedResultError

_I = GemmaStages.all_disabled().model_copy(update={"i": True})
_GEMMA = LlmSettings.model_validate(
    {"model": "gemma4:fixture", "base_url": "http://127.0.0.1:11434", "num_ctx": 8192}
)


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ContextStore]:
    monkeypatch.setattr(
        "workbench.workflow.task_store._get_task_path", lambda: tmp_path / "tasks.db"
    )
    monkeypatch.setattr(
        "workbench.capture.sample_store._get_sample_path", lambda: tmp_path / "samples.db"
    )
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        with (
            request_context() as rid,
            development_cli(),
            capture_request(
                CaptureSettings(enabled=True, stages=_I), rid, resume=False, excluded=False
            ) as scope,
            use_gemma_material(True, _I),
            patch("workbench.capture.session._revision", return_value=None),
            patch("workbench.capture.decisions.get_assist_llm", return_value=_GEMMA),
            patch("workbench.models.local_summary.get_assist_llm", return_value=_GEMMA),
            patch("workbench.models.codex_model.resolve_codex_cli", return_value="codex"),
        ):
            assert scope
            log_event("request.started", "开发请求开始")
            scope.begin(resume=False, chat=True, build=None)
            yield ContextStore(session_id="private-history")
    finally:
        shutdown_llm_logging()


def _read_records(path: Path) -> list[dict[str, object]]:
    db = path / "samples.db"
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute("SELECT record FROM records ORDER BY id").fetchall()
    assert b"private-" not in (path / "llm.jsonl").read_bytes()
    assert b"private-error" not in db.read_bytes() and b"private-timeout" not in db.read_bytes()
    return [json.loads(row[0]) for row in rows]


def _respond(request: httpx.Request, **kwargs: object) -> httpx.Response:
    assert current() is None
    assert b"private-current" not in request.content and b"private-rule" not in request.content
    return httpx.Response(
        200,
        request=request,
        json={
            "model": _GEMMA.model,
            "done": True,
            "done_reason": "stop",
            "message": {"role": "assistant", "content": "  private-summary\n"},
            "prompt_eval_count": 20,
            "eval_count": 8,
        },
    )


def _invoke(store: ContextStore, limit: int = 500, *, calls: int = 1) -> None:
    rid = get_request_id()
    history = load_chat_history(
        store,
        ChatRequest(session_id=store.session_id, text="private-current"),
        rid,
        is_resume=False,
    )
    model = CodexChatModel(
        settings=DevelopmentSettings(
            enabled=True,
            context=DevelopmentContextSettings(enabled=True, summary_max_tokens=limit),
        ),
        cache=False,
    )
    messages = [SystemMessage("private-rule"), *history, HumanMessage("private-current")]
    with set_config_context({"configurable": {"jobpilot_request_id": rid}}) as context:
        for _ in range(calls):
            context.run(model.invoke, messages)


def _seed(store: ContextStore, text: str = "private-prior", reply: str = "private-old") -> None:
    prior = uuid4().hex
    load_chat_history(
        store, ChatRequest(session_id=store.session_id, text=text), prior, is_resume=False
    )
    save_chat_reply(store, prior, reply)


def test_capture_history_reuses_the_selected_version(store: ContextStore, tmp_path: Path) -> None:
    _seed(store)
    with (
        patch.object(httpx.Client, "send", side_effect=_respond) as http,
        patch("workbench.models.codex_model.CodexCall.invoke", return_value="回答") as cli,
    ):
        _invoke(store, calls=2)
    assert http.call_count == 1 and cli.call_count == 2
    assert all("private-summary" in call.kwargs["prompt"] for call in cli.call_args_list)
    summary = store.get_summary()
    assert summary and len(store.usages_for_summary(summary.summary_id)) == 2
    records = _read_records(tmp_path)
    first, result, prepared, applied, reuse, cached, *uses = records
    assert first["subject"] == summary.summary_id
    assert first["candidates"] == ["private-prior", "private-old"]
    sent = json.loads(http.call_args.args[0].content)["messages"]
    assert result["messages"] == [
        *[{"role": m["role"], "content": m["content"]} for m in sent],
        {"role": "assistant", "content": "  private-summary\n"},
    ]
    assert result["outputs"] == ["private-summary"] and "messages" not in cached
    assert first["stage"] == "i" and first["lengths"] == [13, 11]
    assert first["subject"] == reuse["subject"] and first["decision"] != reuse["decision"]
    assert result["called"] is True and result["tokens"] == 28 and result["status"] == "success"
    assert cached["called"] is False and cached["outputs"] == result["outputs"]
    assert prepared["action"] == "prepared" and applied["action"] == "applied"
    assert prepared["before"] == summary.tokens_before and prepared["after"] == summary.tokens_after
    assert all(r["decision"] == first["decision"] for r in records[:4])
    assert all(r["decision"] == reuse["decision"] for r in records[4:])
    assert [u["action"] for u in uses] == ["reused", "prepared", "applied"]


@pytest.mark.parametrize("split_reply", [False, True])
def test_capture_history_marks_only_final_version_for_target(
    store: ContextStore, tmp_path: Path, split_reply: bool
) -> None:
    _seed(store, text="甲" * 4000, reply="乙" * (4000 if split_reply else 1))
    with (
        patch.object(httpx.Client, "send", side_effect=_respond) as http,
        patch("workbench.models.codex_model.CodexCall.invoke", return_value="回答") as cli,
    ):
        _invoke(store)
    summary = store.get_summary()
    assert summary and summary.parent_summary_id
    assert [u.phase for u in store.usages_for_summary(summary.parent_summary_id)] == ["summary"]
    assert [u.phase for u in store.usages_for_summary(summary.summary_id)] == ["intent"]
    records = _read_records(tmp_path)
    parts = [r for r in records if r["event"] == "candidate"]
    assert http.call_count == len(parts) and cli.call_count == 1
    parent = [r["decision"] for r in parts if r["subject"] == parts[0]["subject"]]
    target = [r["decision"] for r in parts if r["subject"] == parts[-1]["subject"]]
    assert len(parent) > 1 and (len(target) > 1) == split_reply
    prepared = [r for r in records if r.get("action") == "prepared"]
    assert [r["decision"] for r in prepared] == target
    assert [r["decision"] for r in records if r.get("action") == "applied"] == parent + target
    assert sum(r["before"] is not None for r in prepared) == 1
    assert prepared[0]["after"] == summary.tokens_after


def test_capture_history_skips_missing_history(store: ContextStore, tmp_path: Path) -> None:
    with (
        patch.object(httpx.Client, "send") as http,
        patch("workbench.models.codex_model.CodexCall.invoke", return_value="回答"),
    ):
        _invoke(store)
    http.assert_not_called()
    assert _read_records(tmp_path) == [{"event": "skip", "stage": "i", "reason": "no_history"}]


def test_capture_history_cannot_enable_summary(store: ContextStore, tmp_path: Path) -> None:
    _seed(store)
    with (
        use_gemma_material(False),
        patch.object(httpx.Client, "send") as http,
        patch("workbench.models.codex_model.CodexCall.invoke", return_value="回答") as cli,
    ):
        _invoke(store)
    http.assert_not_called()
    assert "private-prior" in cli.call_args.kwargs["prompt"] and not _read_records(tmp_path)


@pytest.mark.parametrize("failure", ["service", "range", "cli", "persistence"])
def test_capture_history_never_infers_usage(
    store: ContextStore, tmp_path: Path, failure: str
) -> None:
    _seed(store)
    with (
        patch.object(httpx.Client, "send", side_effect=_respond) as http,
        patch("workbench.models.codex_model.CodexCall.invoke", return_value="回答") as cli,
        patch.object(ContextStore, "record_usage", side_effect=ValueError("private-error")),
    ):
        if failure == "service":
            http.side_effect = httpx.ReadTimeout("private-timeout")
            with pytest.raises(UnconfirmedResultError):
                _invoke(store)
        elif failure == "range":
            with pytest.raises(ContextCompressionError, match="上限"):
                _invoke(store, limit=5)
        elif failure == "cli":
            cli.side_effect = TimeoutError
            with pytest.raises(TimeoutError):
                _invoke(store)
        else:
            with pytest.raises(ContextPersistenceError):
                _invoke(store)
    _, result, *uses = _read_records(tmp_path)
    assert http.call_count == 1 and result["called"] is True
    if failure in ("service", "range"):
        assert result["status"] == "failed" and result["reason"] == failure
        assert "outputs" not in result and not uses and not store.get_summary()
        cli.assert_not_called()
    else:
        assert result["status"] == "success" and cli.call_count == 1
        assert [u["action"] for u in uses] == ["prepared"]
        summary = store.get_summary()
        assert summary and not store.usages_for_summary(summary.summary_id)
