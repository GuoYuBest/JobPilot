"""在模型客户端边界核对经验、原始资料和样本契约。不访问真实模型、案例库或索引。"""

import json
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from test_candidate_answers import _candidate, _reject
from test_capture_history import _invoke, _read_records, _respond, _seed
from test_capture_history import store as store
from test_capture_material import Records, _answer
from test_capture_material import client as client
from test_capture_material import records as records

from backend.config.settings import GemmaStages
from workbench.agents import Role
from workbench.capture import decisions, session
from workbench.capture.candidate_answers import validate_answer
from workbench.context.context_store import ContextStore
from workbench.knowledge import gemma, sources
from workbench.models import material_selection, query_features
from workbench.models.codex_workspace import CHILD_MARKER
from workbench.models.gemma_client import _request_gemma

_QUERY = "核对 pytest 失败节点与异常位置"
_PREFIX = "【Gemma 经验 v1/K11】"


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> Mock:
    entries = list(sources._procedures(Counter({"K11": 1, "K12": 1}), Counter()))
    read = Mock(return_value=(entries, 0))
    monkeypatch.setattr(sources, "catalog", read)
    monkeypatch.setattr(gemma, "is_request_tracked", lambda _: True)
    return read


def test_lookup_sends_real_messages_once(records: Records, client: Mock, catalog: Mock) -> None:
    client.return_value = _answer("[1]")
    assert query_features.select_candidates(_QUERY, ["alpha", "beta"]) == (1,)
    sent = client.call_args.args[0]
    assert len(sent) == 2 and sent[0].text.startswith(_PREFIX)
    assert _QUERY not in sent[0].text and "alpha" not in sent[0].text
    assert json.loads(sent[1].text)["task"] == _QUERY
    item = _candidate(records)
    assert item.result["messages"][0]["content"] == sent[0].text
    validate_answer(item, "[2]")
    _reject(item, "[3]")
    # 撤回后同一请求也不能沿用，查询失败不会重发。
    catalog.return_value = ([], 0)
    query_features.select_candidates(_QUERY, ["alpha"])
    assert not client.call_args.args[0][0].text.startswith(_PREFIX)
    catalog.side_effect = OSError("unavailable")
    query_features.select_candidates(_QUERY, ["alpha"])
    assert not client.call_args.args[0][0].text.startswith(_PREFIX)
    assert client.call_count == 3


def test_timeout_does_not_claim_answer_or_retry(
    records: Records, client: Mock, catalog: Mock
) -> None:
    client.side_effect = TimeoutError
    with pytest.raises(RuntimeError):
        query_features.select_candidates(_QUERY, ["alpha"])
    item = _candidate(records)
    assert client.call_count == 1 and item.original is None
    assert item.result["status"] == "failed" and item.result["called"]
    assert item.result["messages"][0]["content"].startswith(_PREFIX)


def test_only_reviewed_guide_and_never_raw_content(
    records: Records, client: Mock, catalog: Mock
) -> None:
    guides, skipped = sources._guides()
    assert not skipped
    catalog.return_value = (guides, 0)
    query_features.select_candidates("浏览器 SSE 连接占满超时", ["alpha"], for_search=True)
    prompt = client.call_args.args[0][0].text
    assert prompt.startswith("【Gemma 经验 v1/G1】")
    assert not any(entry.text in prompt or entry.source in prompt for entry in guides)
    catalog.return_value = ([e.model_copy(update={"origin": "case"}) for e in guides], 0)
    query_features.select_candidates("浏览器 SSE 连接占满超时", ["alpha"], for_search=True)
    assert "【Gemma 经验" not in client.call_args.args[0][0].text


@pytest.mark.parametrize("kind", ["read", "diff", "test", "handoff"])
def test_material(
    records: Records, client: Mock, catalog: Mock, kind: material_selection.MaterialKind
) -> None:
    client.return_value = _answer("[2]")
    assert material_selection.select_material(kind, ["other", _QUERY], Mock()) == (2,)
    system, data = client.call_args.args[0]
    assert system.text.startswith(_PREFIX) and "本轮选材" in system.text
    assert _QUERY in data.text and _QUERY not in system.text
    validate_answer(_candidate(records), "[1]")


def test_role_selection(records: Records, client: Mock, catalog: Mock) -> None:
    client.return_value = _answer('{"planning":[],"development":[2],"testing":[],"review":[]}')
    with material_selection.use_gemma_material(True, GemmaStages.all_enabled()):
        query_features.select_role_cards(_QUERY, [("definition", "alpha"), ("caller", "beta")])
    assert records[0]["stage"] == "de"
    assert client.call_args.args[0][0].text.startswith(_PREFIX)
    _reject(_candidate(records), '{"planning":[],"development":[1],"testing":[],"review":[]}')


def test_summary_uses_approved_prefix_only(
    store: ContextStore, tmp_path: Path, catalog: Mock
) -> None:
    _seed(store, text=_QUERY + " 不超过 9900 个估算 Token。")
    with (
        patch.object(httpx.Client, "send", side_effect=_respond) as sent,
        patch("workbench.models.codex_model.CodexCall.invoke", return_value="回答"),
    ):
        _invoke(store, calls=2)
    assert sent.call_count == 1 and catalog.call_count == 1
    system = json.loads(sent.call_args.args[0].content)["messages"][0]["content"]
    assert system.startswith(_PREFIX) and "历史原文" in system and _QUERY not in system
    item = _candidate(_read_records(tmp_path))
    assert item.result["messages"][0]["content"] == system
    validate_answer(item, "甲" * 500)
    _reject(item, "甲" * 501)
    item.result["messages"][0]["content"] = system.replace("历史原文", "任意案例")
    _reject(item, "甲")


def test_no_injection_without_room_or_on_reentry(records: Records, catalog: Mock) -> None:
    original = [SystemMessage("约束"), HumanMessage(_QUERY)]
    client = Mock()
    client.invoke.return_value = _answer("[]")
    with decisions.decision("b", ["alpha"], subject=_QUERY):
        decisions.isolated(_request_gemma, client, original, 384, None, 48)
        assert client.invoke.call_args.args[0] == original
        decisions.isolated(_request_gemma, client, original, 8192, None, 48)
        assert client.invoke.call_args.args[0] == original
    assert records[1]["messages"][0]["content"] == "约束"


def test_exclusions_and_desktop(
    records: Records, client: Mock, catalog: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def select(text: str) -> str:
        query_features.select_candidates(text, ["alpha"])
        return str(client.call_args.args[0][0].text)

    plain = select("无关的普通检索")
    assert select("读取参数说明") == select(_QUERY + " read_batch 参数") == plain
    with patch.object(gemma, "in_evaluation", return_value=True):
        assert select(_QUERY) == plain
    for role in (Role.TEST_ENGINEER, Role.CODE_REVIEWER):
        with patch.object(gemma, "current_call", return_value=(role, "x")):
            assert select(_QUERY) == plain
    with patch.object(gemma, "is_request_tracked", return_value=False):
        assert select(_QUERY) == plain
        scope = session.current()
        assert scope
        monkeypatch.setattr(scope, "desktop", True)
        monkeypatch.setenv(CHILD_MARKER, "1")
        assert select(_QUERY) == plain
        catalog.assert_not_called()
        monkeypatch.delenv(CHILD_MARKER)
        assert select("核对 read_batch 参数").startswith("【Gemma 经验 v1/K12】")
        assert gemma.select_reference("i", "", [_QUERY], scope.request_id, desktop=True) == ""
        catalog.assert_called_once()
