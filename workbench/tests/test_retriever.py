"""虚构源码覆盖检索契约、模型降级及工作台首轮补查。"""

import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from workbench.agents import Role
from workbench.context.source_context import build_source_context
from workbench.models.gemma import GemmaSession
from workbench.retrieval import CodeRetriever, RetrievalRequest
from workbench.retrieval.project_ranking import _words, retrieval_session
from workbench.retrieval.query import can_discover
from workbench.retrieval.search import search
from workbench.tools import retrieval_scope

_SOURCE = {
    "workbench/context/cards.py": 'def charge():\n    """扣款登记"""\n    return "private-source"',
    "workbench/context/shop.py": "from .cards import charge\ndef sell(): charge()",
    "tests/test_cards.py": "from workbench.context.cards import charge\ndef test_card(): charge()",
}
_TASK = "定位扣款登记的实现"
_MULTIPLE = {
    **_SOURCE,
    "workbench/context/ledger.py": 'def refund():\n    """扣款登记撤销"""\n    pass',
}
_ROLE = Role.BACKEND_DEVELOPER


def _request(task: str = _TASK, limit: int = 10, *, multiple: bool = False) -> RetrievalRequest:
    return RetrievalRequest(
        task=task,
        role="backend_developer",
        scope=tuple(_MULTIPLE if multiple else _SOURCE),
        use_gemma=True,
        max_results=limit,
    )


def test_scope_budget_and_exact_symbol() -> None:
    retriever = CodeRetriever(_SOURCE)
    with pytest.raises(ValueError):
        retriever.retrieve(_request().model_copy(update={"scope": ("workbench/context/cards.py",)}))
    with pytest.raises(ValidationError):
        _request(limit=0)
    with patch.object(GemmaSession, "keywords", side_effect=AssertionError):
        result = retriever.retrieve(_request("定位 charge 函数"))
        assert result.status == "found" and not result.needs_codex
        assert {m.relation for m in result.matches} == {"definition", "caller", "test"}
        assert result.model_calls == 0 and "private-source" not in repr(result)
        partial = retriever.retrieve(_request("定位 charge 函数", limit=1))
        assert partial.needs_codex and partial.missing == ("caller", "test")
        incomplete = retriever.retrieve(_request("定位 charge 和 nonexistent_method 两个函数"))
        assert incomplete.status == "partial" and "definition" in incomplete.missing


def test_lexical_index_is_lazy_and_fallback_reuses_only_current_search() -> None:
    with (
        patch("workbench.retrieval.index._words", wraps=_words) as words,
        patch("workbench.models.gemma.extract_features", return_value=()),
        patch("workbench.models.gemma.select_candidates", side_effect=RuntimeError),
    ):
        engine = CodeRetriever(_MULTIPLE)
        assert engine.retrieve(_request("定位 charge 函数", multiple=True)).status == "found"
        # 精确查找只需给测试线索排序，不给所有定义的正文分词。
        assert not any("def charge" in call.args[0] for call in words.call_args_list)
        with patch("workbench.retrieval.retriever.search", wraps=search) as lookup:
            for count in (1, 2):
                result = engine.retrieve(_request(multiple=True))
                # 第二个静态候选没有调用方或用例，回退不得伪造完整覆盖。
                assert result.status == "partial" and result.missing == ("caller", "test")
                assert result.model_failures == 1
                assert result.model_calls == 2 and lookup.call_count == count
        assert sum("def charge" in call.args[0] for call in words.call_args_list) == 1


@pytest.mark.parametrize(
    "text",
    ["定位 charge 和 sell 函数", "定位 cards 扣款登记的实现", "定位不存在的 missing_fn 函数"],
)
def test_no_model_for_named_or_small_candidate_sets(text: str) -> None:
    engine = CodeRetriever(_MULTIPLE)
    request = _request(text, multiple=True)
    with patch.object(GemmaSession, "keywords", side_effect=AssertionError):
        result = engine.retrieve(request)
    assert result.model_calls == 0
    assert (
        result.matches == engine.retrieve(request.model_copy(update={"use_gemma": False})).matches
    )


def test_term_expansion_can_leave_a_single_candidate() -> None:
    with (
        patch.object(GemmaSession, "keywords", return_value=("charge", "cards")),
        patch.object(GemmaSession, "select", side_effect=AssertionError),
    ):
        result = CodeRetriever(_MULTIPLE).retrieve(_request(multiple=True))
    assert [m.name for m in result.matches if m.relation == "definition"] == [
        "workbench/context/cards.py:charge"
    ]


def test_selection_and_fallback() -> None:
    retriever = CodeRetriever(_MULTIPLE)
    request = _request(multiple=True)
    static = retriever.retrieve(request.model_copy(update={"use_gemma": False}))
    with (
        patch("workbench.models.gemma.extract_features", return_value=("charge",)),
        patch("workbench.models.gemma.select_candidates", return_value=()) as select,
    ):
        empty = retriever.retrieve(request)
        assert empty.status == "not_found" and empty.needs_codex
        assert empty.model_calls == 2 and not empty.model_failures
        assert "private-source" not in str(select.call_args)
        select.side_effect = RuntimeError("private-error")
        fallback = retriever.retrieve(request)
        assert fallback.matches == static.matches and fallback.model_failures == 1
        assert fallback.model_calls == 2 and "private-error" not in repr(fallback)
    with patch("workbench.models.gemma.extract_features", side_effect=RuntimeError):
        fallback = retriever.retrieve(request)
        assert fallback.model_calls == fallback.model_failures == 1
        assert fallback.matches[0].name == "workbench/context/cards.py:charge"


def test_test_helper_and_missing_third_target_are_gaps() -> None:
    sources = dict(_SOURCE)
    sources["tests/test_cards.py"] = (
        "from workbench.context.cards import charge\ndef helper(): charge()"
    )
    result = CodeRetriever(sources).retrieve(_request("定位 charge 函数"))
    assert result.status == "partial" and "test" in result.missing
    query = _request("定位 charge、sell、missing_method").model_copy(update={"use_gemma": False})
    assert "definition" in CodeRetriever(_SOURCE).retrieve(query).missing


def test_bad_index_is_not_empty() -> None:
    invalid = CodeRetriever(dict.fromkeys(_SOURCE, "def bad("))
    assert invalid.retrieve(_request()).status == "failed"
    with patch("workbench.retrieval.search._bm25", side_effect=sqlite3.Error):
        result = CodeRetriever(_SOURCE).retrieve(_request().model_copy(update={"use_gemma": False}))
        assert result.status == "failed" and result.needs_codex


def test_first_turn_rechecks_tracked_sources(tmp_path: Path) -> None:
    for path, code in {
        **_MULTIPLE,
        "workbench/context/secrets.py": "def charge(): pass",
        "tests/test_swe_hidden.py": "def test_hidden(): pass",
        "backend/cards.py": "def charge(): pass",
        "workbench/context/model.py": "# -----BEGIN PRIVATE KEY-----",
    }.items():
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(code, encoding="utf-8", newline="\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    (tmp_path / "workbench/context/new.py").write_text("def charge(): pass", encoding="utf-8")
    assert retrieval_scope.load_sources(tmp_path) == _MULTIPLE
    with (
        retrieval_session(_TASK, "gemma_code"),
        patch("workbench.models.gemma.extract_features", return_value=("charge",)) as keywords,
        patch("workbench.models.gemma.select_candidates", return_value=(1,)),
        patch.object(retrieval_scope, "log_event") as log,
    ):
        text = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
        assert "workbench/context/cards.py:charge L1" in text and "test_card" in text
        assert "1: def charge()" in text and "… 省略 L2-3" in text
        assert "2: def sell(): charge()" in text and "2: def test_card(): charge()" in text
        assert "private-source" not in text and "hidden" not in text
        development = build_source_context(tmp_path, "task", role=_ROLE)
        assert "先判断目标和影响范围" in text and "优先核实实现" in development
        assert "2: def sell(): charge()" in development and "private-source" not in development
        planned = build_source_context(
            tmp_path,
            "task",
            role=_ROLE,
            locations=("workbench/context/shop.py:sell", "workbench/context/cards.py:charge"),
        )
        assert "read_batch读2" in planned and "read_batch读1" not in planned
        (tmp_path / "workbench/context/cards.py").write_text(
            "\n" + _SOURCE["workbench/context/cards.py"], encoding="utf-8"
        )
        assert "charge L2" in build_source_context(tmp_path, "review", role=Role.CODE_REVIEWER)
        keywords.assert_called_once()
        assert _TASK not in str(log.call_args_list) and "cards.py" not in str(log.call_args_list)


def test_changed_snapshot_does_not_repeat_model_attempt(tmp_path: Path) -> None:
    with (
        retrieval_session(_TASK, "gemma_code"),
        patch.object(
            retrieval_scope, "load_sources", side_effect=[_MULTIPLE, {}, _MULTIPLE, _MULTIPLE]
        ),
        patch("workbench.models.gemma.extract_features", side_effect=RuntimeError) as keywords,
        patch.object(retrieval_scope, "log_event"),
    ):
        first = retrieval_scope.discover_code(tmp_path, "document", Role.PROJECT_MANAGER)
        assert "未能核实" in first.summary
        second = retrieval_scope.discover_code(tmp_path, "task", _ROLE)
        assert any(m.name.endswith(":charge") for m in second.rows)
        keywords.assert_called_once()


@pytest.mark.parametrize("step", ["construct", "retrieve", "evidence"])
def test_index_error_counts_a_skip_only_before_call(tmp_path: Path, step: str) -> None:
    target = {
        "construct": "CodeRetriever",
        "retrieve": "CodeRetriever.retrieve",
        "evidence": "_prepare_evidence",
    }[step]
    with (
        retrieval_session(_TASK, "gemma_code"),
        patch.object(retrieval_scope, "load_sources", return_value=_MULTIPLE),
        patch.object(retrieval_scope, "record_skip") as skipped,
        patch("workbench.tools.retrieval_scope." + target, side_effect=RuntimeError),
        patch("workbench.models.query_features._invoke_gemma", side_effect=RuntimeError) as invoke,
    ):
        assert "未能核实" in retrieval_scope.discover_code(tmp_path, "task", _ROLE).summary
        if step == "evidence":
            invoke.assert_called_once()
            skipped.assert_not_called()
        else:
            invoke.assert_not_called()
            skipped.assert_called_once_with("index_unavailable", _ROLE)


def test_invalid_index_is_not_a_static_hit(tmp_path: Path) -> None:
    with (
        retrieval_session(_TASK, "gemma_code"),
        patch.object(
            retrieval_scope, "load_sources", return_value={"workbench/tools/a.py": "def bad("}
        ),
        patch.object(retrieval_scope, "record_skip") as skipped,
    ):
        retrieval_scope.discover_code(tmp_path, "task", _ROLE)
        skipped.assert_called_once_with("index_unavailable", _ROLE)


def test_role_evidence_and_change_hints_are_request_local(tmp_path: Path) -> None:
    sources = dict(_SOURCE)
    path = "workbench/context/cards.py"
    sources[path] = (
        "def normalize(n): return abs(n)\n"
        "def charge():\n"
        "    n = 0\n" + "    n += 1\n" * 36 + "    return normalize(n)\n"
    )
    with (
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event") as log,
    ):
        with retrieval_session("定位 charge 方法", "static"):
            manager = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
            developer = build_source_context(tmp_path, "task", role=_ROLE)
            assert "def sell()" in manager and "return normalize(n)" not in manager
            assert "return normalize(n)" in developer and "def normalize(n)" in developer
            assert "def sell()" in developer and "def test_card()" not in developer
            sources[path] = sources[path].replace("normalize(n)\n", "normalize(n + 1)\n")
            test = build_source_context(tmp_path, "test", role=Role.TEST_ENGINEER)
            review = build_source_context(tmp_path, "review", role=Role.CODE_REVIEWER)
            assert "def test_card()" in test and "def sell()" in review
            assert test.index("def test_card()") < test.index("def sell()")
            assert review.index("def sell()") < review.index("def test_card()")
            for text in (test, review):
                assert "-40,1 +40,1" in text and "40:     return normalize(n + 1)" in text
            assert max(map(len, (manager, developer, test, review))) <= 1800
            other = build_source_context(tmp_path / "other", "review", role=Role.CODE_REVIEWER)
            assert "较开发前快照" not in other
        with (
            retrieval_session("定位 charge 方法", "static"),
            patch("workbench.context.source_context._line_digests", side_effect=AssertionError),
        ):
            fresh = build_source_context(tmp_path, "review", role=Role.CODE_REVIEWER)
            assert "较开发前快照" not in fresh
        assert "normalize" not in str(log.call_args_list)


def test_long_caller_focuses_on_match_and_refreshes_between_roles(tmp_path: Path) -> None:
    sources = dict(_SOURCE)
    prefix = "from .cards import charge\ndef sell():\n" + "    wait()\n" * 140
    sources["workbench/context/shop.py"] = prefix + "    charge()\n    api_key = 123\n"
    with (
        retrieval_session("定位 charge 方法", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event"),
    ):
        text = build_source_context(tmp_path, "task", role=_ROLE)
        assert len(text) <= 1800 and "143:     charge()" in text
        assert "省略 L3-142" in text and "api_key" not in text
        sources["workbench/context/shop.py"] = prefix + "    return charge()\n"
        review = build_source_context(tmp_path, "review", role=Role.CODE_REVIEWER)
        assert "143:     return charge()" in review and "143:     charge()" not in review
        assert "-143,2 +143,1" in review and "api_key" not in review
        assert "private-source" not in review


def test_ambiguous_definitions_are_coordinates_only(tmp_path: Path) -> None:
    sources = {**_SOURCE, "workbench/context/other.py": "def charge(): return 100"}
    with (
        retrieval_session("定位 charge 函数", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event"),
    ):
        text = build_source_context(tmp_path, "task", role=_ROLE)
        assert "ambiguous" in text and "def charge" not in text
        assert "当前代码快照" not in text


def test_public_scope_is_tied_to_the_exact_task_and_workspace(tmp_path: Path) -> None:
    path = "workbench/context/cards.py"
    requirement = "定位 charge，参数只接受整数，禁止读取测试。"
    prompt = f"修改 {path}。{requirement}仅在副本内。"
    with (
        patch.object(retrieval_scope, "load_sources", side_effect=AssertionError),
        patch.object(retrieval_scope, "_catalog", side_effect=AssertionError),
        retrieval_scope.public_task_scope(tmp_path, prompt, requirement, (path,)),
    ):
        with retrieval_session(prompt, "static"):
            assert not build_source_context(tmp_path, "task", role=_ROLE)
        with retrieval_session("定位 charge 函数", "static"):
            assert not build_source_context(tmp_path, "task", role=_ROLE)
        with (
            pytest.raises(ValueError),
            retrieval_scope.public_task_scope(
                tmp_path, prompt, requirement, ("workbench/context/unlisted.py",)
            ),
        ):
            pytest.fail("不应接受未列入公开题面的路径")


@pytest.mark.parametrize(
    "text",
    [
        "不要读取源码，定位扣款",
        "只看模块，定位扣款",
        "检查 core/roles/cards.py",
        "检查 core/cards.py",
        "排除 tests 后检查扣款",
        "今天天气怎么样",
        "do not read files, find charge",
        "定位 charge, no tests",
        "定位发票实现，测试目录不在授权内",
        "定位 charge，除 tests 外都可读",
        "定位 charge，限于 workbench",
        "修改扣款逻辑，跳过测试文件",
    ],
)
def test_no_scope_expansion(text: str, tmp_path: Path) -> None:
    with (
        retrieval_session(text, "gemma_code"),
        patch.object(retrieval_scope, "load_sources", side_effect=AssertionError),
    ):
        assert not build_source_context(tmp_path, "task", role=_ROLE)


@pytest.mark.parametrize("limit", ["仅修改", "只改", "生产改动限于"])
def test_edit_limits_keep_original_query_and_paths(tmp_path: Path, limit: str) -> None:
    path = "workbench/tools/orders.py"
    text = f"定位订单校验。{limit} {path}。数量只接受正整数。不得改已有测试、依赖、配置或其他源码。"
    assert retrieval_scope.resolve_discovery_query(tmp_path, text) == (text, [path])


@pytest.mark.parametrize(
    "limit",
    [
        "仅修改 workbench/tools/a.py，禁止读取测试",
        "仅修改 workbench/tools/a.py 并只看该文件",
        "只改 ../workbench/tools/a.py",
        "仅修改 workbench/tools/a.py 和 README.md",
        "仅修改 workbench/tools/a.py。不要贴出源码。",
        "不得改已有测试、配置或读取源码",
        "不得修改代码，或查看配置",
        "禁止修改代码\n或查看测试",
        "禁止修改代码；或读取源码",
        "只改 workbench/tools/a.py\n及读取配置",
        "禁止修改代码\n或把原文贴给我",
        "禁止修改代码。或查看测试",
        "只改 workbench/tools/a.py。并读取配置",
        "只接受正整数并禁止查看源码",
        "只读取 workbench/tools/a.py",
        "只在 workbench/tools/a.py 查找",
    ],
)
def test_read_limits_still_block_discovery(tmp_path: Path, limit: str) -> None:
    text = f"检查 workbench/tools/orders.py。{limit}。"
    assert retrieval_scope.resolve_discovery_query(tmp_path, text) is None


def test_method_is_not_a_file() -> None:
    assert can_discover("检查 Card.pay 方法")
    assert not can_discover("检查 card.py 的 pay 方法")


def test_unknown_and_stale_ask_same_role(tmp_path: Path) -> None:
    with (
        retrieval_session("查找 absent_method 方法", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=_SOURCE),
        patch.object(retrieval_scope, "log_event") as log,
    ):
        result = build_source_context(tmp_path, "test", role=Role.TEST_ENGINEER)
        assert "not_found" in result and "补查" in result
        assert log.call_args.args[0] == "retrieval.no_match"
    with (
        retrieval_session(_TASK, "static"),
        patch.object(retrieval_scope, "load_sources", side_effect=[_SOURCE, {}]),
        patch.object(retrieval_scope, "log_event"),
    ):
        result = build_source_context(tmp_path, "task", role=_ROLE)
        assert "补查" in result and "charge" not in result
