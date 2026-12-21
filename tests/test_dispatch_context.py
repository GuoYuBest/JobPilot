"""虚构调度的首轮证据、位置优先级和重复搜读计量。"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.agents import Role
from workbench.context.source_context import build_source_context, can_plan_reads, plan_change_reads
from workbench.retrieval import index
from workbench.retrieval.code_index import parse_symbols
from workbench.retrieval.project_ranking import _scope, retrieval_session
from workbench.tools import agent_tools, retrieval_scope, tool_cache
from workbench.tools.execution_evidence import VerificationEvidence
from workbench.tools.source_tools import read_batch
from workbench.tools.tool_scope import ToolError


def test_change_reads_require_current_authorized_task_and_public_path(tmp_path: Path) -> None:
    path = "workbench/context/cards.py"
    file = tmp_path / path
    file.parent.mkdir(parents=True)
    file.write_text("class Card: pass\n", encoding="utf8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    request = f"修改 {path}，核对 Card"
    with retrieval_session(request, "static"):
        assert not can_plan_reads(tmp_path)
        subprocess.run(["git", "add", "--", path], cwd=tmp_path, check=True)
        assert can_plan_reads(tmp_path)
        assert not can_plan_reads(tmp_path / "other")
    assert not can_plan_reads(tmp_path)
    with retrieval_session(request, "rules"):
        assert not can_plan_reads(tmp_path)
    for extra in ("，禁止读测试", "，只给路径", "。以下是示例", "，切勿再看代码"):
        with retrieval_session(request + extra, "static"):
            assert not can_plan_reads(tmp_path)
    with retrieval_session("核对 Card 的用例", "static"):
        assert can_plan_reads(tmp_path)
    requirement = "修改 Card，标识只接受正整数并能往返。"
    prompt = f"{requirement} 生产修改仅限 {path}。不得改已有测试。"
    with retrieval_session(prompt, "static"):
        assert not can_plan_reads(tmp_path)
        for root, text, expected in (
            (tmp_path, prompt, True),
            (tmp_path.parent, prompt, False),
            (tmp_path, prompt + " 补充", False),
        ):
            with retrieval_scope.public_task_scope(root, text, requirement, (path,)):
                assert can_plan_reads(tmp_path) is expected


def test_change_reads_use_current_untracked_test_and_targeted_hunk(tmp_path: Path) -> None:
    path = "workbench/context/cards.py"
    test = "tests/test_cards.py"
    for name, body in ((path, "class Card:\n    size = 10\n"), (test, "def test_new(): pass")):
        file = tmp_path / name
        file.parent.mkdir(parents=True)
        file.write_text(body, encoding="utf8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "--", path], cwd=tmp_path, check=True)
    hunk = path + ":2-2"
    proof = VerificationEvidence(
        changes=1,
        diff_read=True,
        changed_paths=(path, test, "tests/README.md", "tests/test_hidden_cards.py"),
        head_hunks=(hunk, "tests/README.md:1-2"),
        tests_passed=1,
        verified_targets=(test,),
    )
    proofs = (proof, proof)
    items = plan_change_reads(proofs, Role.TEST_ENGINEER, "test")
    assert items == (test, hunk)
    assert plan_change_reads(proofs, Role.CODE_REVIEWER, "review") == (hunk, test)
    assert plan_change_reads(proofs, Role.CODE_REVIEWER, "test") == ()
    assert plan_change_reads(proofs, Role.BACKEND_DEVELOPER, "task") == ()
    assert plan_change_reads((VerificationEvidence(),), Role.TEST_ENGINEER, "test") == ()
    assert test not in retrieval_scope.load_sources(tmp_path)
    task = f"修改 {path} 并新增 {test}"
    with retrieval_session(task, "static"):
        assert can_plan_reads(tmp_path, items)
        assert not can_plan_reads(tmp_path, (hunk,))
        assert not can_plan_reads(tmp_path)
    with retrieval_session(task + "，不得读取测试", "static"):
        assert not can_plan_reads(tmp_path, items)
    with retrieval_session("新增 tests/test_missing.py", "static"):
        assert not can_plan_reads(tmp_path, ("tests/test_missing.py",))
    batch = read_batch(tmp_path, list(items))
    assert "def test_new" in batch and "size = 10" in batch and "class Card" not in batch
    (tmp_path / test).write_text("def test_update(): pass", encoding="utf8")
    (tmp_path / path).write_text("class Card: pass\n", encoding="utf8")
    with pytest.raises(ToolError, match="out_of_range") as invalid:
        read_batch(tmp_path, list(items))
    updated = invalid.value.detail
    assert "def test_update" in updated and "test_new" not in updated and "size" not in updated
    changed_again = proof.model_copy(update={"changed_paths": (path,), "head_hunks": ()})
    assert plan_change_reads((*proofs, changed_again), Role.TEST_ENGINEER, "test") == (test,)
    assert plan_change_reads((changed_again, *proofs), Role.TEST_ENGINEER, "test") == (test,)


def test_change_reads_reserve_room_for_both_test_and_production() -> None:
    path = "workbench/monitor/frontend/src/cards.ts"
    tests = tuple(f"workbench/monitor/frontend/src/cards{i}.test.ts" for i in range(5))
    hunk = path + ":1-8"
    proof = VerificationEvidence(
        changes=1,
        diff_read=True,
        changed_paths=(*tests, path),
        head_hunks=(hunk,),
    )
    assert not proof.has_verified
    items = plan_change_reads((proof,), Role.TEST_ENGINEER, "test")
    assert items == (tests[0], hunk, tests[1], tests[2])
    for blocked in (
        VerificationEvidence(changes=1, changed_paths=tests),
        VerificationEvidence(changes=1, changed_paths=tests, diff_read=True, failed=1),
        VerificationEvidence(changes=1, changed_paths=tests, diff_read=True, is_confirmed=False),
    ):
        assert not plan_change_reads((blocked,), Role.TEST_ENGINEER, "test")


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


def test_backend_first_context_includes_guard_and_case_assertions(tmp_path: Path) -> None:
    caller = "workbench/context/shop.py"
    sources = {
        "workbench/context/cards.py": "def charge(n): return n + 1",
        caller: (
            "from .cards import charge as apply_fee\ndef sell(n):\n"
            + "    n += 1\n" * 100
            + "    if n > 0:\n        return apply_fee(n)\n"
        ),
        "tests/test_cards.py": (
            "from workbench.context.cards import charge\ndef test_card():\n    n = 0\n"
            + "    n += 1\n" * 100
            + "    assert n == 100\n    assert 'private fixture'\n    total = charge(n)\n"
            + "    total += 1\n" * 100
            + "    assert total == 201\n"
        ),
    }
    with (
        retrieval_session("定位 charge 函数", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event"),
    ):
        text = build_source_context(tmp_path, "task", role=Role.BACKEND_DEVELOPER)
        assert len(text) <= 1800 and "省略 L" in text and "private fixture" not in text
        assert "def charge(n)" in text and "104:         return apply_fee(n)" in text
        assert "106:     total = charge(n)" in text
        expected = (
            "103:     if n > 0:",
            "104:     assert n == 100",
            "207:     assert total == 201",
        )
        assert [row for row in expected if row not in text] == []
        sources[caller] = sources[caller].replace("n += 1", "n += 5", 1)
        review = build_source_context(tmp_path, "review", role=Role.CODE_REVIEWER)
        assert "较开发前快照" in review and "3:     n += 5" in review
        assert len(review) <= 1800 and "private fixture" not in review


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


def test_manager_expands_only_complete_direct_caller_and_reserves_next_case(tmp_path: Path) -> None:
    path = "workbench/context/shop.py"
    sources = {
        "workbench/context/cards.py": "def charge(n):\n    n += 1\n\n    return n\n",
        path: "from .cards import charge as apply_fee\ndef sell(n):\n"
        + "    n += 1\n" * 19
        + "    return apply_fee(n)\n",
        "tests/test_cards.py": (
            "from workbench.context.cards import charge\ndef test_card(): assert charge(2) == 3"
        ),
    }
    with (
        retrieval_session("定位 charge 函数", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event"),
    ):
        full = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
        assert "caller workbench/context/shop.py:sell L2-22" in full
        assert full.count("n += 1") == 20 and "22:     return apply_fee(n)" in full
        assert "省略 L" not in full and "read_batch" not in full and len(full) <= 1800
        limited = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER, limit=840)
        assert "省略 L" in limited and "22:     return apply_fee(n)" in limited
        assert "assert charge(2)" in limited and len(limited) <= 840
        original = sources[path]
        sources[path] = original.replace(
            "return apply_fee(n)", "api_key = n\n    return apply_fee(n)"
        )
        masked = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
        assert "api_key" not in masked and "23:     return apply_fee(n)" in masked
        assert masked.count("n += 1") == 1 and "省略 L" in masked
        sources[path] = original.replace("apply_fee(n)", "apply_fee")
        reference = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
        assert "def sell(n)" in reference and "省略 L" in reference
        assert "return apply_fee(n)" not in reference


def test_planning_keeps_short_field_block_without_claiming_complete_class(tmp_path: Path) -> None:
    path = "workbench/context/quote.py"
    fields = "".join(f"    amount_{i}: int = 0\n" for i in range(10))
    code = (
        "@model\nclass Quote:\n" + fields + "    tax: int = (\n        123\n    )\n"
        "    def validate(self):\n        raise ValueError('private')\n"
    )
    sources = {
        path: code,
        "workbench/context/cart.py": "from .quote import Quote\ndef sell(): return Quote()",
        "tests/test_q.py": (
            "from workbench.context.quote import Quote\ndef test_quote(): assert Quote()"
        ),
    }
    with (
        retrieval_session("定位 Quote 类", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event"),
    ):

        def plan(limit: int = 1800) -> str:
            return build_source_context(
                tmp_path, "document", role=Role.PROJECT_MANAGER, limit=limit
            )

        text = plan()
        assert "13:     tax: int = (\n14:         123\n15:     )\n… 省略 L16-17" in text
        assert "read_batch" in text and "private" not in text and "validate" not in text
        assert "return Quote()" in text and "assert Quote()" in text and len(text) <= 1800
        small = plan(760)
        assert "14:         123" not in small and len(small) <= 760
        for unsafe in ("# hidden", "'private'", "12345678", "api_key = 0"):
            sources[path] = code.replace("amount_0: int = 0", "amount_0: int = 0\n    " + unsafe)
            limited = plan()
            assert unsafe not in limited and "tax: int" not in limited


@pytest.mark.parametrize("method_fits", [True, False])
def test_planning_never_spends_extra_budget_on_empty_lines_alone(
    tmp_path: Path, method_fits: bool
) -> None:
    method = "    def settle(self):" if method_fits else "    def settle(self, flag='hidden'):"
    sources = {
        "workbench/context/quote.py": (
            "class Quote:\n    price: int\n"
            + "\n" * 12
            + f"    tax: int\n{method}\n        return 'hidden'\n"
        )
    }
    with (
        retrieval_session("定位 Quote 类", "static"),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event"),
    ):
        text = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
    assert "15:     tax: int" in text and "… 省略 L3-14" in text
    assert ("16:     def settle(self):" in text) == method_fits
    assert "hidden" not in text and "read_batch" in text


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
