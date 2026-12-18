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
from workbench.retrieval.project_ranking import retrieval_session
from workbench.retrieval.query import can_discover
from workbench.tools import retrieval_scope
from workbench.tools.file_snapshot import read_snapshot

_SOURCE = {
    "core/cards.py": 'def charge():\n    """扣款登记"""\n    return "private-source"',
    "core/shop.py": "from .cards import charge\ndef sell(): charge()",
    "tests/test_cards.py": "from core.cards import charge\ndef test_card(): charge()",
}
_TASK = "定位扣款登记的实现"
_ROLE = Role.BACKEND_DEVELOPER


def _request(task: str = _TASK, limit: int = 10) -> RetrievalRequest:
    return RetrievalRequest(
        task=task,
        role="backend_developer",
        scope=tuple(_SOURCE),
        use_gemma=True,
        max_results=limit,
    )


def test_scope_budget_and_exact_symbol() -> None:
    retriever = CodeRetriever(_SOURCE)
    with pytest.raises(ValueError):
        retriever.retrieve(_request().model_copy(update={"scope": ("core/cards.py",)}))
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


def test_selection_and_fallback() -> None:
    retriever = CodeRetriever(_SOURCE)
    with (
        patch("workbench.models.gemma.extract_features", return_value=("charge",)),
        patch("workbench.models.gemma.select_candidates", return_value=()) as select,
    ):
        empty = retriever.retrieve(_request())
        assert empty.status == "not_found" and empty.needs_codex
        assert empty.model_calls == 2 and not empty.model_failures
        assert "private-source" not in str(select.call_args)
        select.side_effect = RuntimeError("private-error")
        fallback = retriever.retrieve(_request())
        assert fallback.status == "found" and fallback.model_failures == 1
        assert fallback.model_calls == 2 and "private-error" not in repr(fallback)
    with patch("workbench.models.gemma.extract_features", side_effect=RuntimeError):
        fallback = retriever.retrieve(_request())
        assert fallback.model_calls == fallback.model_failures == 1
        assert fallback.matches[0].name == "core/cards.py:charge"


def test_test_helper_and_missing_third_target_are_gaps() -> None:
    sources = dict(_SOURCE)
    sources["tests/test_cards.py"] = "from core.cards import charge\ndef helper(): charge()"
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
        **_SOURCE,
        "core/secrets.py": "def charge(): pass",
        "tests/test_swe_hidden.py": "def test_hidden(): pass",
        "backend/cards.py": "def charge(): pass",
        "core/model.py": "# -----BEGIN PRIVATE KEY-----",
    }.items():
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(code, encoding="utf-8", newline="\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    (tmp_path / "core/new.py").write_text("def charge(): pass", encoding="utf-8")
    assert retrieval_scope.load_sources(tmp_path) == _SOURCE
    with (
        retrieval_session(_TASK, "gemma_code"),
        patch("workbench.models.gemma.extract_features", return_value=("charge",)) as keywords,
        patch("workbench.models.gemma.select_candidates", return_value=(1,)),
        patch.object(retrieval_scope, "log_event") as log,
    ):
        text = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
        assert "core/cards.py:charge L1" in text and "test_card" in text
        assert "1: def charge()" in text and "… 省略 L2-3" in text
        assert "2: def sell(): charge()" in text and "2: def test_card(): charge()" in text
        assert "private-source" not in text and "hidden" not in text
        development = build_source_context(tmp_path, "task", role=_ROLE)
        assert "先判断目标和影响范围" in text and "优先核实实现" in development
        assert "2: def sell(): charge()" in development and "private-source" not in development
        planned = build_source_context(
            tmp_path, "task", role=_ROLE, locations=("core/shop.py:sell", "core/cards.py:charge")
        )
        assert "read_batch读2" in planned and "read_batch读1" not in planned
        (tmp_path / "core/cards.py").write_text("\n" + _SOURCE["core/cards.py"], encoding="utf-8")
        assert "charge L2" in build_source_context(tmp_path, "review", role=Role.CODE_REVIEWER)
        keywords.assert_called_once()
        assert _TASK not in str(log.call_args_list) and "cards.py" not in str(log.call_args_list)


def test_role_evidence_and_change_hints_are_request_local(tmp_path: Path) -> None:
    sources = dict(_SOURCE)
    path = "core/cards.py"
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
        with retrieval_session("定位 charge 方法", "static"):
            fresh = build_source_context(tmp_path, "review", role=Role.CODE_REVIEWER)
            assert "较开发前快照" not in fresh
        assert "normalize" not in str(log.call_args_list)


def test_long_caller_focuses_on_match_and_refreshes_between_roles(tmp_path: Path) -> None:
    sources = dict(_SOURCE)
    prefix = "from .cards import charge\ndef sell():\n" + "    wait()\n" * 140
    sources["core/shop.py"] = prefix + "    charge()\n    api_key = 123\n"
    with (
        retrieval_session("定位 charge 方法", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event"),
    ):
        text = build_source_context(tmp_path, "task", role=_ROLE)
        assert len(text) <= 1800 and "143:     charge()" in text
        assert "省略 L3-142" in text and "api_key" not in text
        sources["core/shop.py"] = prefix + "    return charge()\n"
        review = build_source_context(tmp_path, "review", role=Role.CODE_REVIEWER)
        assert "143:     return charge()" in review and "143:     charge()" not in review
        assert "-143,2 +143,1" in review and "api_key" not in review
        assert "private-source" not in review


def test_handoffs_select_authorized_sources_and_new_tests(tmp_path: Path) -> None:
    path = "core/cards.py"
    model = tmp_path / path
    model.parent.mkdir()
    tests = tmp_path / "tests"
    tests.mkdir()
    model.write_text(
        "class Rules:\n"
        "    options = ConfigDict(strict=True, extra='forbid')\n"
        "class Ticket(Rules):\n"
        "    count: int = 2\n",
        encoding="utf8",
    )
    (model.parent / "billing.py").write_text(
        "from .cards import Ticket\n"
        "def sell(): return Ticket()\n"
        "def restore(data):\n"
        "    # internal note\n"
        "    return Ticket.validate(data)\n",
        encoding="utf8",
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "core"], cwd=tmp_path, check=True)
    (tests / "test_old.py").write_text("def test_old(): assert 13", encoding="utf8")
    locations = (f"{path}:Rules@99", f"{path}:Ticket", "core/billing.py:restore@40")
    test = "tests/test_new.py:test_ticket"
    other = ("tests/test_old.py:test_old", "tests/test_hidden.py:test_hidden")
    with (
        retrieval_session("修改 Ticket 类", "static"),
        patch.object(retrieval_scope, "log_event"),
    ):
        developer = build_source_context(tmp_path, "task", role=_ROLE, locations=locations)
        assert "strict=True, extra='forbid'" in developer
        assert "def restore(data)" in developer and "def sell()" not in developer
        assert "internal note" not in developer and "read_batch" not in developer
        model.write_text(model.read_text(encoding="utf8") + "    cost: int = 1\n", encoding="utf8")
        added = tests / "test_new.py"
        added.write_text(
            "def test_ticket(): assert Ticket().cost == 1\ndef test_other(): assert 7",
            encoding="utf8",
        )
        (tests / "test_hidden.py").write_text("def test_hidden(): assert 9", encoding="utf8")
        all_items = (
            *locations,
            f"{path}:Ticket.cost@5",
            test,
            *other,
            "tests/test_new.py:test_other",
        )
        for phase, role in (("test", Role.TEST_ENGINEER), ("review", Role.CODE_REVIEWER)):
            without = build_source_context(tmp_path, phase, role=role, locations=all_items)
            assert "def test_ticket" not in without
            text = build_source_context(
                tmp_path, phase, role=role, locations=all_items, development=(test, *other)
            )
            assert "def test_ticket()" in text and "cost: int = 1" in text
            assert "test_old" not in text and "test_hidden" not in text and "test_other" not in text
            assert "read_batch读6,7,8" in text and len(text) <= 1800
            if phase == "test":
                added.write_text("def test_ticket(): assert Ticket().cost > 0", encoding="utf8")
            else:
                assert "cost > 0" in text
        added.write_text("class test_ticket:\n    def helper(self): return 7", encoding="utf8")
        as_class = build_source_context(
            tmp_path, "review", role=Role.CODE_REVIEWER, locations=(test,), development=(test,)
        )
        assert "class test_ticket" not in as_class and "helper" not in as_class
        assert "read_batch读1" in as_class
        added.write_text("def test_ticket(): pass\n# -----BEGIN PRIVATE KEY-----", encoding="utf8")
        blocked = build_source_context(
            tmp_path, "review", role=Role.CODE_REVIEWER, locations=(test,), development=(test,)
        )
        assert "def test_ticket" not in blocked and "read_batch读1" in blocked
    added.write_text("def test_ticket(): pass", encoding="utf8")
    with retrieval_session("修改 Ticket 类", "static"), patch.object(retrieval_scope, "log_event"):
        fresh = build_source_context(
            tmp_path, "test", role=Role.TEST_ENGINEER, locations=(test,), development=(test,)
        )
        assert "def test_ticket" not in fresh


def test_unignoring_an_existing_test_does_not_authorize_preloading(tmp_path: Path) -> None:
    for path, text in _SOURCE.items():
        source = tmp_path / path
        source.parent.mkdir(exist_ok=True)
        source.write_text(text, encoding="utf8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    old = tmp_path / "tests/test_extra.py"
    old.write_text("def test_extra(): assert 29", encoding="utf8")
    ignore = tmp_path / ".gitignore"
    ignore.write_text("tests/test_extra.py\n", encoding="utf8")
    items = ("tests/test_extra.py:test_extra",)
    with (
        retrieval_session("修改 charge 函数", "static"),
        patch.object(retrieval_scope, "log_event"),
        patch.object(retrieval_scope, "read_snapshot", wraps=read_snapshot) as read,
    ):
        build_source_context(tmp_path, "task", role=_ROLE)
        ignore.write_text("", encoding="utf8")
        text = build_source_context(
            tmp_path, "test", role=Role.TEST_ENGINEER, locations=items, development=items
        )
        assert all(call.args[0] != old for call in read.call_args_list)
        assert "def test_extra" not in text and "read_batch读1" in text


def test_filtered_new_tests_count_towards_read_limit(tmp_path: Path) -> None:
    paths = [f"tests/test_note{i}.py" for i in range(5)]
    items = tuple(f"{p}:test_note" for p in paths)
    with (
        patch.object(retrieval_scope, "require_source", side_effect=lambda root, name: root / name),
        patch.object(
            retrieval_scope, "read_snapshot", return_value=b"# -----BEGIN PRIVATE KEY-----"
        ) as read,
    ):
        assert retrieval_scope._new_tests(tmp_path, set(paths), (items[0], *items)) == {}
        assert [call.args[0] for call in read.call_args_list] == [tmp_path / p for p in paths[:3]]


def test_only_displayed_fields_can_suppress_followup(tmp_path: Path) -> None:
    sources = {"core/cards.py": "class Ticket:\n    count: int = 2\n    note: str = 'private'\n"}
    items = tuple(
        "core/cards.py:" + name
        for name in ("Ticket.count", "Ticket.note", "Ticket", "Ticket.missing")
    )
    with (
        retrieval_session("修改 Ticket 类", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event"),
    ):
        text = build_source_context(tmp_path, "task", role=_ROLE, locations=items)
        assert "count: int = 2" in text and "private" not in text
        assert "read_batch读2,3,4" in text


def test_ambiguous_definitions_are_coordinates_only(tmp_path: Path) -> None:
    sources = {**_SOURCE, "core/other.py": "def charge(): return 100"}
    with (
        retrieval_session("定位 charge 函数", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event"),
    ):
        text = build_source_context(tmp_path, "task", role=_ROLE)
        assert "ambiguous" in text and "def charge" not in text
        assert "当前代码快照" not in text


def test_public_scope_is_tied_to_the_exact_task_and_workspace(tmp_path: Path) -> None:
    path = "core/cards.py"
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
            retrieval_scope.public_task_scope(tmp_path, prompt, requirement, ("core/unlisted.py",)),
        ):
            pytest.fail("不应接受未列入公开题面的路径")


@pytest.mark.parametrize(
    "text",
    [
        "不要读取源码，定位扣款",
        "只看模块，定位扣款",
        "检查 core/cards.py",
        "排除 tests 后检查扣款",
        "今天天气怎么样",
        "do not read files, find charge",
        "定位 charge, no tests",
        "定位发票实现，测试目录不在授权内",
        "定位 charge，除 tests 外都可读",
        "定位 charge，限于 core",
        "修改扣款逻辑，跳过测试文件",
    ],
)
def test_no_scope_expansion(text: str, tmp_path: Path) -> None:
    with (
        retrieval_session(text, "gemma_code"),
        patch.object(retrieval_scope, "load_sources", side_effect=AssertionError),
    ):
        assert not build_source_context(tmp_path, "task", role=_ROLE)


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
