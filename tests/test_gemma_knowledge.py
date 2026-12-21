"""在模型客户端边界核对经验、原始资料和样本契约。不访问真实模型、案例库或索引。"""

import json
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import httpx
import pytest
import test_candidate_review as cli
import test_capture_desktop as desk
import test_development as dev
from langchain_core.messages import HumanMessage, SystemMessage
from test_candidate_answers import _candidate, _reject
from test_capture_desktop import model as model
from test_capture_history import _invoke, _read_records, _respond, _seed
from test_capture_history import store as store
from test_capture_material import Records, _answer
from test_capture_material import client as client
from test_capture_material import records as records
from test_capture_retrieval import _reply
from test_capture_workflow import cli_fixture as cli_fixture
from test_capture_workflow import samples as samples

from backend.config import get_assist_llm
from backend.config.settings import GemmaStages
from workbench.agents import Role
from workbench.agents.role_agents import invoke_role
from workbench.capture import decisions, desktop, session
from workbench.capture.candidate_answers import validate_answer
from workbench.context.context_store import ContextStore
from workbench.knowledge import corrections, gemma, procedures, sources
from workbench.models import material_selection, query_features
from workbench.models.codex_workspace import CHILD_MARKER
from workbench.models.gemma_client import _request_gemma
from workbench.workflow.confirm_delivery import confirm_delivery
from workbench.workflow.delivery import DeliveryReceipt
from workbench.workflow.entry import ChatRequest, get_development_task, run_development
from workbench.workflow.intent import role_dispatch

_QUERY = "核对 pytest 失败节点与异常位置"
_PREFIX = "【Gemma 经验 v1/K11】"


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> Mock:
    entries = list(sources._procedures(Counter({"K11": 1, "K12": 1}), Counter()))
    read = Mock(return_value=(entries, 0))
    monkeypatch.setattr(sources, "catalog", read)
    monkeypatch.setattr(gemma, "is_request_tracked", lambda _: True)
    return read


@pytest.mark.parametrize(
    ("query", "code"),
    [
        ("pytest 交叉调用出现断言异常", "G6"),
        ("pytest 参数化失败没有行号", "G7"),
        ("测试辅助函数异常未定位", "G8"),
        ("跨组件定位漏掉主定义", "G9"),
    ],
)
def test_guide_precedence_and_withdrawal(
    records: Records, client: Mock, catalog: Mock, query: str, code: str
) -> None:
    guides, skipped = sources._guides()
    assert not skipped
    client.return_value = _answer("[1]")
    catalog.return_value[0].extend(guides)
    query_features.select_candidates(query, ["alpha", "beta"])
    sent = client.call_args.args[0][0].text
    assert sent.startswith(f"【Gemma 经验 v1/{code}】")
    catalog.return_value = ([], 0)
    query_features.select_candidates(query, ["alpha", "beta"])
    assert not client.call_args.args[0][0].text.startswith("【Gemma 经验")


@pytest.mark.parametrize(
    "query",
    [
        "辅助函数异常未定位",
        "参数化页面定位",
        "相互调用的回溯",
        "不涉及测试，辅助函数异常未定位",
        "参数化行号，不涉及 pytest",
    ],
)
def test_empty_topic_does_not_match_unrelated_code(
    records: Records, client: Mock, catalog: Mock, query: str
) -> None:
    catalog.return_value[0].extend(sources._guides()[0])
    client.return_value = _answer("[1]")
    query_features.select_candidates(query, ["alpha", "beta"])
    assert not client.call_args.args[0][0].text.startswith("【Gemma 经验")


def test_expansion_uses_only_current_terms_and_keeps_schema(
    records: Records, client: Mock, catalog: Mock
) -> None:
    query = _QUERY + "，排除私有入口"
    client.return_value = _answer('["traceback","Traceback"]')
    assert query_features.extract_features(query, for_code=True) == ("traceback",)
    system, user = client.call_args.args[0]
    base = query_features._CODE_PROMPT.format_messages(text=query)
    assert system.text == gemma._prefix("K11", "expand") + base[0].text
    assert "扩词" in system.text and query not in system.text
    assert user.text == query
    item = _candidate(records)
    assert item.candidate["stage"] == "a" and item.result["lookup"] == "provided"
    assert item.result["schema"] == query_features._CODE_TERMS.json_schema()
    assert item.result["messages"][0]["content"] == system.text
    validate_answer(item, '["traceback","error_line"]')
    _reject(item, '["git"]', '["foo.py"]', "[1]")
    client.return_value = _answer("[1]")
    with pytest.raises(RuntimeError):
        query_features.extract_features(query, for_code=True)
    assert records[-1]["reason"] == "schema" and client.call_count == 2


def test_expansion_skips_unapproved_and_falls_back_without_retry(
    records: Records, client: Mock, catalog: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = query_features._CODE_PROMPT.format_messages(text=_QUERY)

    def expand(text: str = _QUERY) -> None:
        assert query_features.extract_features(text, for_code=True) == ()
        assert client.call_args.args[0][0].text == base[0].text

    expand("核实购物车重复扣款")
    assert records[-1]["lookup"] == "miss"
    with patch.object(gemma, "in_evaluation", return_value=True):
        expand()
    with patch.object(gemma, "current_call", return_value=(Role.CODE_REVIEWER, "x")):
        expand()
    with patch.object(gemma, "is_request_tracked", return_value=False):
        expand()
    scope = session.current()
    assert scope
    with patch.object(scope, "desktop", True):
        expand()
    assert all(event["lookup"] == "skipped" for event in records[3::2])
    catalog.assert_not_called()
    catalog.side_effect = OSError
    expand()
    assert records[-1]["lookup"] == "error"
    stages = scope.settings.stages.model_copy(update={"a": False})
    monkeypatch.setattr(scope, "settings", scope.settings.model_copy(update={"stages": stages}))
    expand()
    client.return_value = _answer('["traceback","line","error"]')
    assert query_features.extract_features(_QUERY) == ("traceback", "line", "error")
    assert client.call_args.args[0] == query_features._PROMPT.format_messages(text=_QUERY)
    assert len(records) == 12 and client.call_count == 8
    catalog.assert_called_once()


def test_expansion_budget_preserves_whole_task(
    records: Records, client: Mock, catalog: Mock
) -> None:
    base = query_features._CODE_PROMPT.format_messages(text=_QUERY)
    size = sum(len(m.text.encode()) for m in base) + 256 + query_features._OUTPUT_TOKENS
    settings = get_assist_llm("retrieval").model_copy(update={"num_ctx": size})
    with patch.object(query_features, "get_assist_llm", return_value=settings):
        query_features.extract_features(_QUERY, for_code=True)
    client.assert_called_once()
    assert client.call_args.args[0] == base and records[-1]["lookup"] == "matched"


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


@pytest.mark.parametrize("original", ["[]", "[1]", "invalid"])
def test_desktop_correction_scope_and_revoke(model: Mock, original: str) -> None:
    model.return_value = _reply(original)
    batch = desk._start()
    key = desk._call("finish", batch)["id"]
    [row] = cli._call("list")["items"]
    if original == "[1]":
        cli._call(
            "propose",
            key,
            body={**cli._PROPOSE, "version": row["version"], "answer": "[ 1 ]"},
            deny=True,
        )
    pending = cli._call("propose", key, body={**cli._PROPOSE, "version": row["version"]})

    def lookup(task: str = "核查扣款登记 charge_card 的重复扣款", request: str = "f" * 32) -> str:
        return gemma.select_reference("b", task, [], request, desktop=True)

    assert not lookup()
    approved = cli._call("verify", key, body={**cli._PASS, "version": pending["version"]})
    if original == "[1]":
        assert not lookup()
        return
    code = "R1" if original == "[]" else "R4"
    prompt = lookup()
    assert prompt.startswith(f"【Gemma 经验 v1/{code}】") and "charge_card" not in prompt
    if original == "[]":
        followup = {**desk._TASK, "task": "核查扣款登记 charge_card 的重复扣款"}
        desk._call("start", followup)
        system, user = model.call_args.args[0]
        assert system.text.startswith(prompt) and "charge_card" not in system.text
        assert json.loads(user.text)["task"] == followup["task"]
    assert not lookup(request=batch["request_id"])
    assert not lookup("核查日志异常")
    assert not lookup("核查日志异常，排除扣款登记 charge_card 的重复扣款")
    with patch.object(gemma, "is_request_tracked", return_value=True):
        assert not gemma.select_reference("c", str(desk._TASK["task"]), [], "f" * 32, desktop=False)
    with patch.object(gemma, "in_evaluation", return_value=True):
        assert not lookup()
    with patch.object(procedures, "evaluation_counts", return_value=(Counter(), 0)):
        [lesson] = [e for e in sources.catalog()[0] if key in e.source]
        assert lesson.origin == "procedure" and code in lesson.title
        assert "charge_card" not in lesson.model_dump_json() and "T-01" not in lesson.evidence
        cli._call(
            "reject",
            key,
            body={"version": approved["version"], "reviewer": "丙", "reason": "证据变更"},
        )
        assert not lookup() and not any(key in e.source for e in sources.catalog()[0])


@pytest.mark.parametrize(
    ("stage", "answer", "code"), [("g", "[1]", "R1"), ("a", '["cart_fee"]', "R6")]
)
def test_workbench_requires_delivery_and_current_verification(
    samples: Path, cli_fixture: Mock, client: Mock, stage: str, answer: str, code: str
) -> None:
    dev._set_replies(
        cli_fixture,
        dev._decision("execution", Role.BACKEND_DEVELOPER),
        json.dumps(dev._DOCUMENT),
        dev._development_plan(dev._BACKEND_TASK),
        dev._completed("完成"),
        dev._PASSED,
        dev._AUDIT,
    )
    topic = "购物车重复扣款处理"

    def simulate(*args: Any, **kwargs: Any) -> str:
        if kwargs.get("phase") == "task":
            if stage == "a":
                query_features.extract_features(topic, for_code=True)
            else:
                material_selection.select_material("read", [topic], Mock())
        return invoke_role(*args, **kwargs)

    with (
        session.development_cli(),
        patch.object(role_dispatch, "invoke_role", side_effect=simulate),
    ):
        result = run_development(ChatRequest(text=topic), execute=True)
    assert result.status == "routed" and result.request_id
    task = get_development_task(result.request_id)
    assert task and not task.delivery

    def lookup(request: str = "f" * 32) -> str:
        with patch.object(gemma, "is_request_tracked", return_value=True):
            return gemma.select_reference(
                stage, topic, [topic] if stage == "g" else [], request, desktop=False
            )

    def verify() -> dict[str, Any]:
        [row] = cli._call("list", "--stage", stage, "--state", "pending")["items"]
        draft = cli._call(
            "propose", row["id"], body={**cli._PROPOSE, "version": row["version"], "answer": answer}
        )
        return cli._call("verify", draft["id"], body={**cli._PASS, "version": draft["version"]})

    verify()
    assert not lookup()
    receipt = DeliveryReceipt(revision=task.revision, commit_id="b" * 40, checked_ids=(1, 2))
    with patch("workbench.workflow.confirm_delivery._check_commit"):
        confirm_delivery(result.request_id, receipt)
    assert not lookup()
    approved = verify()
    hint = lookup()
    assert hint.startswith(f"【Gemma 经验 v1/{code}】")
    assert topic not in hint and "cart_fee" not in hint
    assert not lookup(result.request_id)
    with patch("workbench.workflow.task_store.read_task_snapshot", return_value=None):
        assert not lookup()
    cli._call(
        "reject",
        approved["id"],
        body={"version": approved["version"], "reviewer": "丙", "reason": "证据变更"},
    )
    assert not lookup()


@pytest.mark.parametrize(
    ("original", "reason", "code"),
    [
        ('["CART","fee","Fee"]', None, None),
        ('["Cart"]', None, "R6"),
        ("[1]", "schema", "R6"),
        ("broken", "json", "R6"),
        ("broken", "response", None),
        ("[", "truncated", None),
        (None, "service", None),
    ],
)
def test_classify_expansion(original: str | None, reason: str | None, code: str | None) -> None:
    review = Mock()
    review.item.candidate = {"stage": "a"}
    review.item.result = {"status": "failed" if reason else "success", "reason": reason}
    review.item.original = original
    review.proposal.answer = '["fee","cart"]'
    assert corrections.classify(review) == code


@pytest.mark.parametrize(
    ("original", "corrected", "code"),
    [
        ("[1,2]", "[2, 1]", None),
        ("[1,2]", "[1]", "R2"),
        ("[1]", "[2]", "R3"),
        ('{"planning":[1],"review":[]}', '{"planning":[],"review":[1]}', "R3"),
    ],
)
def test_classify_selection(original: str, corrected: str, code: str | None) -> None:
    review = Mock()
    review.item.candidate = {"stage": "de"}
    review.item.result = {"status": "success"}
    review.item.original = original
    review.proposal.answer = corrected
    assert corrections.classify(review) == code


def test_conflicting_corrections_and_allowed_summary_template() -> None:
    with (
        patch.object(gemma, "is_request_tracked", return_value=True),
        patch.object(sources, "match_corrections", return_value={"R1", "R2"}) as matches,
    ):
        assert not gemma.select_reference("b", _QUERY, [], "a" * 32, desktop=False)
        matches.return_value = {"R5"}
        prefix = gemma.select_reference("i", "", [_QUERY], "a" * 32, desktop=False)
    assert prefix.startswith("【Gemma 经验 v1/R5】")
    assert gemma.matches_summary(prefix + "原文", "原文")
    assert not gemma.matches_summary(gemma._prefix("R1", "summary") + "原文", "原文")


_ENTRY = "新增库存预警中心页面，设置导航入口并挂载页面。"
_ENTRY_CARDS = [
    "ui/Routes.tsx:routes variable 引用[3]",
    "ui/Shell.tsx:Shell function 引用[4]",
    "ui/Routes.tsx:other variable",
    "ui/Shell.tsx:Help function",
]
_DISPLAY = "调整库存预警中心页面与卡片，合并重复提醒。"
_DISPLAY_CARDS = [
    "ui/Board.tsx:Board function 引用[2]",
    "ui/Badge.tsx:Badge function",
    "ui/Board.tsx:Filter function",
]


@pytest.mark.parametrize(
    ("subject", "cards", "method", "words"),
    [
        (_ENTRY, _ENTRY_CARDS, "R3:entry", ("导航", "挂载")),
        (_DISPLAY, _DISPLAY_CARDS, "R1:display", ("共享组件",)),
    ],
)
def test_definition_cue_only_in_system_message(
    records: Records,
    client: Mock,
    catalog: Mock,
    subject: str,
    cards: list[str],
    method: str,
    words: tuple[str, ...],
) -> None:
    def match(*args: object, **kwargs: Any) -> set[str]:
        return {method} if kwargs["definitions"] else set()

    with patch.object(sources, "match_corrections", side_effect=match) as lookup:
        assert not query_features.select_candidates(subject, cards, for_definitions=True)
    assert lookup.call_args.kwargs["subject"] == subject
    assert lookup.call_args.kwargs["candidates"] == cards
    system, user = client.call_args.args[0]
    cue = system.text.removesuffix(
        query_features._DEFINITION_PROMPT.format_messages(text="")[0].text
    )
    assert cue == gemma._prefix(method, "locate")
    assert cue.startswith(f"【Gemma 经验 v1/{method.split(':')[0]}】")
    assert all(word in cue for word in words)
    assert not any(s in cue for s in ("库存预警中心", "ui/", "[1,2]", "[1, 2]", "引用["))
    assert json.loads(user.text) == {
        "task": subject,
        "candidates": [{"id": i, "symbol": card} for i, card in enumerate(cards, 1)],
    }
    assert _candidate(records).result["messages"][0]["content"] == system.text
    assert client.call_count == 1


def test_plain_named_and_conflicting_methods_keep_original_prompt(
    records: Records, client: Mock, catalog: Mock
) -> None:
    cards = [_ENTRY_CARDS[0], "ui/Shell.tsx:Layout.Shell function 引用[3]", _ENTRY_CARDS[2]]
    with patch.object(sources, "match_corrections", return_value=set()) as lookup:
        query_features.select_candidates(_ENTRY, cards)
        assert lookup.call_args.kwargs["definitions"] is False
        query_features.select_candidates(_ENTRY + "定位 Layout.Shell", cards, for_definitions=True)
        assert lookup.call_args.kwargs["definitions"] is False
        lookup.return_value = {"R3:entry", "R3:display"}
        query_features.select_candidates(_ENTRY, _ENTRY_CARDS, for_definitions=True)
        assert lookup.call_args.kwargs["definitions"] is True
    prompts = (
        query_features._SELECTION_PROMPT,
        query_features._NAMED_PROMPT,
        query_features._DEFINITION_PROMPT,
    )
    assert [call.args[0][0].text for call in client.call_args_list] == [
        prompt.format_messages(text="")[0].text for prompt in prompts
    ]


def test_definition_history_requires_exact_template_and_known_prefix() -> None:
    base = query_features._DEFINITION_PROMPT.format_messages(text="")[0].text
    assert gemma.is_definition_message(base)
    for code in ("R1", "R3", "R1:entry", "R3:entry", "R1:display", "R3:display"):
        cue = gemma._prefix(code, "locate")
        assert gemma.is_definition_message(cue + base)
        assert not gemma.is_definition_message(cue + "任意历史附言" + base)
    for prompt in (query_features._SELECTION_PROMPT, query_features._NAMED_PROMPT):
        system = prompt.format_messages(text="")[0].text
        assert not gemma.is_definition_message(system)
        assert not gemma.is_definition_message(gemma._prefix("R1", "locate") + system)


def test_entry_rewrite_requires_business_and_both_definitions() -> None:
    pattern = corrections.pattern_for(_ENTRY, _ENTRY_CARDS, [1, 2])
    assert pattern and pattern.kind == "entry"
    rewrite = "为库存预警中心新增页面，定位菜单配置和页面挂载。"
    assert pattern.matches(rewrite, list(reversed(_ENTRY_CARDS[:2])) + _ENTRY_CARDS[2:])
    assert not pattern.matches(rewrite.replace("库存预警中心", "物流账单审计"), _ENTRY_CARDS)
    assert not pattern.matches("库存预警中心只新增导航入口，页面挂载已有。", _ENTRY_CARDS)
    assert not pattern.matches("新增库存预警中心页面入口，定位导航配置", _ENTRY_CARDS)
    assert not pattern.matches("库存预警中心页面新增一列，展示更新时间。", _ENTRY_CARDS)
    assert not pattern.matches("库存预警中心页面增加导出按钮，展示记录。", _ENTRY_CARDS)
    assert not pattern.matches("新增库存预警中心页面的导出按钮，展示记录。", _ENTRY_CARDS)
    admin = corrections.pattern_for("在管理后台" + _ENTRY, _ENTRY_CARDS, [1, 2])
    assert admin and not admin.matches("在管理后台添加合同签署页面，展示付款信息。", _ENTRY_CARDS)
    assert not pattern.matches("不要新增库存预警中心页面，排除导航与挂载。", _ENTRY_CARDS)
    assert not pattern.matches(rewrite, _ENTRY_CARDS + [_ENTRY_CARDS[0]])
    assert not pattern.matches(rewrite, [_ENTRY_CARDS[0], _ENTRY_CARDS[3]])
    assert not corrections.pattern_for(_ENTRY, _ENTRY_CARDS, [1, 3])


def test_display_rewrite_tracks_reference_after_reordering() -> None:
    pattern = corrections.pattern_for(_DISPLAY, _DISPLAY_CARDS, [1, 2])
    assert pattern and pattern.kind == "display"
    rewrite = "库存预警中心合并重复警告，核对主页面和共享组件。"
    changed = [_DISPLAY_CARDS[0], _DISPLAY_CARDS[2], _DISPLAY_CARDS[1]]
    assert not pattern.matches(rewrite, changed)
    changed[0] = "ui/Board.tsx:Board function 引用[3]"
    assert pattern.matches(rewrite, changed)
    assert not pattern.matches("库存预警中心页面与卡片，订单去重并显示成功提示。", changed)
    assert not pattern.matches("库存预警中心页面与卡片，合并重复订单并显示成功提示。", changed)
    assert not pattern.matches("库存预警中心页面与卡片，合并重复订单且弹出成功提示。", changed)
    assert not pattern.matches("库存预警中心合并重复订单时提示冲突，页面及组件处理。", changed)
    assert not pattern.matches(
        "库存预警中心需要统一告警级别的配色，页面与组件采用相同样式。", changed
    )
    assert not pattern.matches("库存预警中心仅改主页面，排除共享组件的重复提醒。", changed)
    assert not corrections.pattern_for(_DISPLAY, _DISPLAY_CARDS, [1, 3])


def test_reviewed_display_across_requests_end_to_end(model: Mock) -> None:
    """低词重合时，只有两次调用的目标、组件、引用和当前审核都符合才发送。"""
    files = ["workbench/monitor/frontend/src/" + s for s in ("Board.tsx", "Badge.tsx")]
    cards = [card.replace("ui/", "workbench/monitor/frontend/src/") for card in _DISPLAY_CARDS]
    for path in files:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"export function {target.stem}() {{ return null }}", encoding="utf8")
    subprocess.run(["git", "add", "--", *files], check=True)
    original = {**desk._TASK, "task": _DISPLAY, "files": files}
    changed = "库存预警中心合并重复警告，核对主页面和共享组件。"
    x, y = map(corrections.topic_terms, (_DISPLAY, changed))
    assert 3 * len(x & y) < len(x) + len(y)

    def lookup(text: str, pool: list[str]) -> str:
        return gemma.select_reference("b", text, pool, "f" * 32, desktop=True, definitions=True)

    with patch.object(desktop, "build_candidate_cards", return_value=cards):
        batch = desk._call("start", original)
        key = desk._call(
            "finish",
            {"run": batch["run"], "request_id": batch["request_id"], "evidence": desk._EVIDENCE},
        )["id"]
        [row] = cli._call("list")["items"]
        pending = cli._call(
            "propose", key, body={**cli._PROPOSE, "version": row["version"], "answer": "[1,2]"}
        )
        assert not lookup(changed, cards)
        approved = cli._call("verify", key, body={**cli._PASS, "version": pending["version"]})
        assert not lookup(changed.replace("库存预警中心", "订货计划中心"), cards)
        assert not lookup(changed, [cards[0].split(" 引用")[0], *cards[1:]])
        desk._call("start", {**original, "task": changed})
        system, user = model.call_args.args[0]
        assert system.text.startswith(gemma._prefix("R1:display", "locate"))
        assert json.loads(user.text)["task"] == changed
        assert model.call_count == 2
        cli._call(
            "reject",
            key,
            body={"version": approved["version"], "reviewer": "丙", "reason": "证据变更"},
        )
        assert not lookup(changed, cards)
