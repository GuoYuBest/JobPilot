"""虚构调度的首轮证据、位置优先级和重复搜读计量。"""

import subprocess
from pathlib import Path
from unittest.mock import patch

from workbench.agents import Role
from workbench.context.source_context import build_source_context
from workbench.retrieval import index
from workbench.retrieval.code_index import parse_symbols
from workbench.retrieval.project_ranking import _scope, retrieval_session
from workbench.tools import agent_tools, retrieval_scope, tool_cache


def test_developer_fits_dependency_caller_and_complete_case_in_first_read(tmp_path: Path) -> None:
    path = "workbench/context/cards.py"
    test_path = "tests/test_cards.py"
    sources = {
        path: (
            "class Fee: pass\n"
            "def other(): return 0\n"
            "def adjust(): return 2\n"
            "def charge(item: Fee, fallback=other): return adjust() or fallback()\n"
        ),
        "workbench/context/shop.py": ("from .cards import charge\ndef sell(): return charge(None)"),
        test_path: (
            "from workbench.context.cards import charge\n"
            "def test_card():\n    assert charge(None) == 2"
        ),
    }
    with (
        retrieval_session("定位 charge 函数", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources) as load,
        patch.object(retrieval_scope, "log_event"),
    ):
        text = build_source_context(tmp_path, "task", role=Role.BACKEND_DEVELOPER)
        assert "def charge(" in text and "def adjust(" in text and "def other(" not in text
        assert "def sell()" in text and "def test_card()" in text
        assert text.count(f"{test_path}:test_card") == 1
        assert len(text) <= 1800 and load.call_count == 2
        sources[test_path] += '\n    message = "private fixture"'
        masked = build_source_context(tmp_path, "task", role=Role.BACKEND_DEVELOPER)
        assert "private fixture" not in masked and "def test_card" not in masked
        assert f"{test_path}:test_card" in masked
        sources[test_path] = sources[test_path].split("    message")[0] + "    pass\n" * 60
        long_case = build_source_context(tmp_path, "task", role=Role.BACKEND_DEVELOPER)
        assert "def test_card" not in long_case and "def sell" in long_case
        assert len(long_case) <= 1800


def test_handoff_reuses_coordinates_and_keeps_short_target_intact(tmp_path: Path) -> None:
    path = "workbench/context/cards.py"
    sources = {
        path: "def charge():\n    n = 0\n" + "    n += 1\n" * 18 + "    return n\n",
        "workbench/context/shop.py": "from .cards import charge\ndef sell(): charge()",
        "tests/test_cards.py": (
            "from workbench.context.cards import charge\ndef test_card(): charge()"
        ),
    }
    with (
        retrieval_session("定位 charge 函数", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources) as load,
        patch.object(retrieval_scope, "log_event"),
    ):
        for phase, role in (
            ("document", Role.PROJECT_MANAGER),
            ("task", Role.BACKEND_DEVELOPER),
            ("test", Role.TEST_ENGINEER),
            ("review", Role.CODE_REVIEWER),
        ):
            text = build_source_context(
                tmp_path, phase, role=role, locations=(f"{path}:charge@99",)
            )
            assert text.count(f"{path}:charge") == 1
            assert f"definition {path}:charge L1-21\n1: def charge()" in text
            assert "21:     return n" in text and "… 省略 L" not in text
            assert "caller workbench/context/shop.py:sell L2-2\n2: def sell()" in text
            assert "test tests/test_cards.py:test_card L2-2\n2: def test_card()" in text
            assert "read_batch" not in text and len(text) < 700
        assert load.call_count == 5
        sources[path] = 'def charge(): return "masked"'
        changed = build_source_context(
            tmp_path, "review", role=Role.CODE_REVIEWER, locations=(f"{path}:charge",)
        )
        assert f"definition {path}:charge L1-1" in changed and "read_batch读1" in changed
        assert "masked" not in changed and "return n" not in changed


def test_long_caller_shows_bound_call_instead_of_return_annotation(tmp_path: Path) -> None:
    path = "workbench/context/shop.py"
    sources = {
        "workbench/context/cards.py": "class Invoice: pass",
        path: (
            "from .cards import Invoice, Invoice as Build\n"
            "def checkout(amount: int, discount: int, is_member: bool, currency: str) -> Invoice:\n"
            + "    amount += 1\n" * 100
            + "    result = Build(amount)\n    api_key = currency\n    return result\n"
        ),
    }
    with (
        retrieval_session("定位 Invoice 类", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event"),
    ):
        text = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
        assert "2: def checkout(" in text and "103:     result = Build(amount)" in text
        assert "省略 L" in text and "api_key" not in text and len(text) <= 1800
        # 变更后签名超过单项预算，仍须依据当前快照定位已移行的调用。
        sources[path] = (
            sources[path]
            .replace("is_member:", "x" * 300 + ":")
            .replace(
                "    result = Build(amount)",
                "    amount -= discount\n    result = Build(amount + 1)",
            )
        )
        updated = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
        assert "104:     result = Build(amount + 1)" in updated and "Build(amount)" not in updated
        assert "api_key" not in updated and len(updated) <= 1800
        sources[path] = (
            "from .cards import Invoice\ndef checkout() -> Invoice:\n"
            + "    prepare()\n" * 40
            + "    return Invoice("
            + "x" * 300
            + ")\n"
        )
        fallback = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
        assert "2: def checkout() -> Invoice:" in fallback and "省略 L" in fallback


def test_tester_pairs_annotated_case_with_direct_helper(tmp_path: Path) -> None:
    path = "tests/test_cards.py"
    sources = {
        "workbench/context/cards.py": "class Invoice: pass",
        path: (
            "from workbench.context.cards import Invoice as Bill\n"
            "def _make(): return Bill()\n"
            "def test_invoice(item: Bill): assert item == _make()\n"
            "def test_indirect(): assert _make()\n"
        ),
    }
    with (
        retrieval_session("定位 Invoice 类", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event"),
    ):
        text = build_source_context(tmp_path, "test", role=Role.TEST_ENGINEER)
        assert "def test_invoice(item: Bill)" in text and "def _make(): return Bill()" in text
        assert f"related_test {path}:test_indirect" in text and "def test_indirect" not in text
        assigned = build_source_context(
            tmp_path, "test", role=Role.TEST_ENGINEER, locations=(f"{path}:test_indirect",)
        )
        assert "def test_indirect" in assigned and "def test_invoice" in assigned
        sources[path] = sources[path].replace("item == _make()", "item == Bill()")
        direct = build_source_context(tmp_path, "test", role=Role.TEST_ENGINEER)
        assert "assert item == Bill()" in direct and "def test_indirect" in direct


def test_verified_locations_are_reused_without_caching_bodies(tmp_path: Path) -> None:
    path = "workbench/context/cards.py"
    sources = {
        path: "def charge():\r\n    '''hidden text'''\r\n    return 1\r\n",
        "workbench/context/shop.py": (
            "from .cards import charge\ndef sell(): charge()\ndef buy(): charge()"
        ),
        "tests/test_cards.py": (
            "from workbench.context.cards import charge\ndef test_card(): charge()"
        ),
    }
    with (
        retrieval_session("定位 charge 函数", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources) as load,
        patch.object(index, "parse_symbols", wraps=parse_symbols) as parse,
        patch.object(retrieval_scope, "log_event") as log,
    ):
        manager = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
        assert "3:     return 1" in manager and "hidden text" not in manager
        assert "def sell()" in manager and "def buy()" not in manager
        ranking = _scope.get()
        assert ranking and ranking.discovery
        assert "hidden text" not in repr(ranking.discovery)
        assert "return 1" not in repr(ranking.discovery)
        developer = build_source_context(
            tmp_path,
            "task",
            locations=("workbench/context/shop.py:buy@42", "../other.py:unknown"),
            role=Role.BACKEND_DEVELOPER,
        )
        assert developer.index("def buy()") < developer.index("def charge()")
        assert "def sell()" not in developer
        assert "other.py" not in developer and "read_batch读1" not in developer
        assert parse.call_count == len(sources) and load.call_count == 3
        sources[path] = sources[path].replace("return 1", "return 2")
        test = build_source_context(tmp_path, "test", role=Role.TEST_ENGINEER)
        assert "return 2" in test and "return 1" not in test
        assert test.index("def test_card()") < test.index("def sell()")
        assert parse.call_count == 2 * len(sources)
        del sources[path]
        review = build_source_context(tmp_path, "review", role=Role.CODE_REVIEWER)
        assert "def charge()" not in review and "return 2" not in review
        assert "hidden text" not in str(log.call_args_list)


def test_read_counts_require_valid_requests_and_confirmed_reuse(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    file = tmp_path / "README.md"
    file.write_text("before", encoding="utf8")
    read = ("read_file", {"path": "README.md"})
    assert tool_cache.read_counts() is None
    with (
        tool_cache.tool_session(),
        patch.object(
            agent_tools,
            "_sandbox",
            side_effect=lambda _, root, verify, jobs: agent_tools._run_jobs(root, verify, jobs),
        ),
    ):
        assert tool_cache.read_counts() == (0, 0)
        first = agent_tools.call_read_batch(
            "mock", tmp_path, [read, read, ("git_status", {}), ("read_file", {})]
        )
        assert first[0]["success"] and first[0] is first[1] and not first[3]["success"]
        assert tool_cache.read_counts() == (1, 2)
        agent_tools.call_read_batch("mock", tmp_path, [read, read])
        assert tool_cache.read_counts() == (3, 4)
        file.write_text("after", encoding="utf8")
        refreshed = agent_tools.call_read_batch("mock", tmp_path, [read])
        assert "after" in str(refreshed) and tool_cache.read_counts() == (3, 5)
        with tool_cache.tool_session():
            assert tool_cache.read_counts() == (0, 0)
        missing = ("read_file", {"path": "missing.py"})
        failed = agent_tools.call_read_batch("mock", tmp_path, [missing, missing])
        assert not failed[0]["success"] and tool_cache.read_counts() == (3, 7)
    assert tool_cache.read_counts() is None
