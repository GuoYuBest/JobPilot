"""静态定位只提供坐标，缺少可靠证据时保留原检索流程。"""

import sqlite3
import subprocess
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from workbench.agents import Role, role_agents
from workbench.context.project_context import ProjectContext
from workbench.context.source_context import build_source_context
from workbench.retrieval import code_search
from workbench.retrieval.code_index import parse_symbols
from workbench.retrieval.code_search import (
    code_guidance,
    current_source_plan,
    rank_symbols,
)
from workbench.retrieval.project_ranking import retrieval_session, select_sections
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.read_pages import capture_pages
from workbench.tools.retrieval_scope import discover_code, public_task_scope
from workbench.tools.source_tools import inspect_code, read_batch

_PATH = "workbench/monitor/backend/invoices.py"
_QUERY = f"修改 {_PATH}，核对 Invoice.amount"
_SOURCE = "class Invoice:\n    def amount(self):\n        return 'private-source'\n"
_MULTIPLE = _SOURCE + "\ndef invoice_sum(): return 1\n"
_BUSINESS = f"修改 {_PATH}，核对 invoice_total invoice_amount"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    source = tmp_path / _PATH
    source.parent.mkdir(parents=True)
    source.write_text(_SOURCE, encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("示例规则", encoding="utf-8")
    for args in (("init", "-q"), ("add", "--", _PATH)):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    return tmp_path


def test_module_outline_and_targeted_reads_follow_current_role_snapshot(workspace: Path) -> None:
    doc = (workspace / _PATH).with_name("README.md")
    path = doc.relative_to(workspace).as_posix()
    doc.write_text(
        "# 计费\n## 通用约束\n先校验\n## 无关\n"
        + "文本\n" * 3000
        + "## 费率\n当前费率\n## 重复\n### 重复\n~~~\n## 假标题\n~~~\n## api_key=private\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "--", path], cwd=workspace, check=True)
    with retrieval_session(_QUERY + "，核对相关目录 README.md。", "static"):
        for phase, role in (("document", Role.PROJECT_MANAGER), ("task", Role.BACKEND_DEVELOPER)):
            assert code_guidance(workspace, phase)
            prompt = build_source_context(workspace, phase, role=role)
            assert path in prompt and "通用约束｜无关｜费率" in prompt and len(prompt) <= 1800
            assert not any(s in prompt for s in ("当前费率", "假标题", "重复", "api_key"))
        with capture_pages() as gaps:
            read_batch(workspace, [path, _PATH])
            assert gaps
        items = [path + "#通用约束", path + "#费率", _PATH + ":Invoice.amount"]
        with capture_pages() as gaps:
            reply = inspect_code(workspace, "Invoice", items, path=_PATH)
            assert "当前费率" in reply and "先校验" in reply and "def amount" in reply
            assert not gaps and "文本" not in reply
        doc.write_text("# 计费\n## 新规则\n新费率\n", encoding="utf-8")
        assert code_guidance(workspace, "review")
        prompt = build_source_context(workspace, "review", role=Role.CODE_REVIEWER)
        assert "新规则" in prompt and "费率" not in prompt
        assert read_batch(workspace, [path + "#费率"]) == ""
        assert "新费率" in read_batch(workspace, [path + "#新规则"])


def test_public_outline_is_bound_to_original_prompt_and_root(workspace: Path) -> None:
    doc = (workspace / _PATH).with_name("README.md")
    doc.write_text("## 金额校验\n", encoding="utf-8")
    subprocess.run(["git", "add", "--", str(doc)], cwd=workspace, check=True)
    query = _QUERY + "。可补测试及更新相关目录 README.md。不得改已有测试。"
    with retrieval_session(query, "static"):
        for root, prompt, expected in (
            (workspace, query, True),
            (workspace.parent, query, False),
            (workspace, query + " 补充", False),
        ):
            with public_task_scope(root, prompt, "核对 Invoice.amount", (_PATH,)):
                assert code_guidance(workspace, "task")
                text = build_source_context(workspace, "task", role=Role.BACKEND_DEVELOPER)
                assert ("金额校验" in text) is expected


def test_optional_outline_never_uses_untracked_or_handoff_only_sources(workspace: Path) -> None:
    doc = (workspace / _PATH).with_name("README.md")
    doc.write_text("## 不可见\n", encoding="utf-8")
    with retrieval_session(_QUERY + "，参考同目录 README.md", "static"):
        assert code_guidance(workspace, "task")
        text = build_source_context(workspace, "task", role=Role.BACKEND_DEVELOPER)
        assert "不可见" not in text and "Invoice.amount" in text
    subprocess.run(["git", "add", "--", str(doc)], cwd=workspace, check=True)
    with patch("workbench.context.source_context.read_text", side_effect=AssertionError):
        for query in (
            _QUERY,
            _QUERY + "，禁止更新相关目录 README.md",
            _QUERY + "。切勿执行下列操作：\n- 查看相关目录 README.md",
            _QUERY + "。以下只是示例。更新相关目录 README.md。",
            _QUERY + "，未获授权查看相关目录 README.md。",
            _QUERY + "，核对相关目录 README.md，仅作示例，不要执行。",
            _QUERY + "，核对相关目录 README.md，这个操作请忽略。",
            "参考同目录 README.md",
        ):
            with retrieval_session(query, "static"):
                code_guidance(workspace, "test")
                build_source_context(
                    workspace,
                    "test",
                    locations=(_PATH + ":Invoice.amount",),
                    role=Role.TEST_ENGINEER,
                )


def test_static_ranking_dependency_overlap_and_missing() -> None:
    source = "from .total import compute as calc\n" + _SOURCE.replace("'private-source'", "calc()")
    symbols = list(parse_symbols(_PATH, source).values())
    target = "workbench/monitor/backend/total.py"
    symbols.extend(parse_symbols(target, "def compute(): return 0").values())
    for pool in (symbols, symbols[::-1]):
        assert [s.name for s in rank_symbols(_QUERY, pool)] == [
            _PATH + ":Invoice.amount",
            target + ":compute",
        ]
        assert rank_symbols("查找缺失主题，排除 Invoice.amount", pool) == []
        assert not rank_symbols(_QUERY, pool, limit=0)
        assert len(rank_symbols(_QUERY, pool, limit=1)) == 1


def test_static_refresh_and_isolation(workspace: Path) -> None:
    path = workspace / _PATH
    with (
        patch.object(code_search, "parse_symbols", wraps=parse_symbols) as parser,
        patch("workbench.retrieval.project_ranking.extract_features", side_effect=AssertionError),
        patch("workbench.retrieval.semantic_rank.open_ranker", side_effect=AssertionError),
        retrieval_session(_QUERY, "static"),
    ):
        assert select_sections({"invoice", "amount"}, ["Invoice amount", "Other"]) == {0}
        for phase in ("document", "task", "test", "review", "repair"):
            result = code_guidance(workspace, phase)
            assert result and f"{_PATH}:Invoice.amount L2-3" in result
            assert "private-source" not in result
        assert parser.call_count == 1
        with retrieval_session("修改其他模块", "static"):
            assert code_guidance(workspace, "task") is None
        path.write_text("\n" + _SOURCE, encoding="utf-8")
        assert "L3-4" in (code_guidance(workspace, "task") or "")
        assert parser.call_count == 2
        path.write_text("def invalid(", encoding="utf-8")
        assert code_guidance(workspace, "test") is None
        path.unlink()
        assert code_guidance(workspace, "review") is None
    assert code_guidance(workspace, "test") is None


@pytest.mark.parametrize(
    "query", [_QUERY, _BUSINESS + " Invoice.amount", _BUSINESS + " GET /api/bill"]
)
def test_exact_symbols_and_routes_skip_selection(workspace: Path, query: str) -> None:
    (workspace / _PATH).write_text(_MULTIPLE, encoding="utf8")
    with (
        retrieval_session(query, "gemma_code"),
        patch.object(code_search, "select_candidates", side_effect=AssertionError),
    ):
        assert "静态定位" in (code_guidance(workspace, "task") or "")


@pytest.mark.parametrize(
    ("definition", "target"),
    [("def invoice_total(): pass", ""), ("class Wallet:\n    def pay(self): pass", " Wallet.pay")],
)
def test_duplicate_target_does_not_trigger_choice_between_unrelated_candidates(
    workspace: Path,
    definition: str,
    target: str,
) -> None:
    source = _MULTIPLE + (definition + "\n") * 2
    query = _BUSINESS + target
    (workspace / _PATH).write_text(source, encoding="utf8")
    with retrieval_session(query, "static"):
        expected = code_guidance(workspace, "document")
        assert expected and "Invoice.amount" in expected and "invoice_sum" in expected
    with (
        retrieval_session(query, "gemma_code"),
        patch.object(code_search, "select_candidates", side_effect=AssertionError),
    ):
        assert code_guidance(workspace, "document") == expected


@pytest.mark.parametrize("changed", [False, True])
def test_static_file_check_leaves_one_opportunity_for_index(workspace: Path, changed: bool) -> None:
    # 单一业务词不足以通过文件内词法评分，全库索引能在同一文件内找到两个明确候选。
    source = 'def add():\n    """payment"""\n    pass\ndef refund():\n    """payment"""\n    pass'
    path = workspace / _PATH
    path.write_text(source, encoding="utf8", newline="\n")
    with (
        retrieval_session(f"修改 {_PATH} payment", "gemma_code"),
        patch.object(code_search, "select_candidates", side_effect=AssertionError),
        patch.object(code_search, "record_skip") as skipped,
        patch("workbench.models.query_features._invoke_gemma", side_effect=RuntimeError) as invoke,
        patch("workbench.retrieval.retriever.hybrid_file_candidates", side_effect=AssertionError),
    ):
        code_guidance(workspace, "document", expand=lambda *_: [])
        skipped.assert_called_once_with("file_few")
        if changed:
            path.write_text(source + "\n", encoding="utf8")
        assert discover_code(workspace, "document", Role.PROJECT_MANAGER).rows
        assert discover_code(workspace, "task", Role.BACKEND_DEVELOPER).rows
        assert invoke.call_count == int(not changed)


@pytest.mark.parametrize("change", ["none", "modified", "untracked"])
def test_static_index_check_does_not_spend_file_choice(workspace: Path, change: str) -> None:
    path = workspace / _PATH
    # 每个定义只命中一个业务词，全库索引退回文件顺序，文件定位有两个正分候选。
    source = 'def first(): return "payment"\ndef second(): return "receipt"\n'
    path.write_text(source, encoding="utf8")
    with (
        retrieval_session(f"修改 {_PATH} payment receipt", "gemma_code"),
        patch("workbench.models.query_features._invoke_gemma", side_effect=AssertionError),
        patch("workbench.retrieval.retriever.hybrid_file_candidates", return_value=[]),
        patch.object(code_search, "select_candidates", return_value=()) as select,
    ):
        discover_code(workspace, "document", Role.PROJECT_MANAGER)
        if change == "modified":
            path.write_text(source + "\n", encoding="utf8")
        if change == "untracked":
            with patch.object(code_search, "_target_paths", return_value=[]):
                code_guidance(workspace, "document")
        code_guidance(workspace, "document")
        code_guidance(workspace, "task")
        assert select.call_count == int(change == "none")


@pytest.mark.parametrize("file_first", [False, True])
def test_exact_short_symbol_blocks_model_in_both_orders(workspace: Path, file_first: bool) -> None:
    source = 'def x(): pass\ndef a(): return "payment receipt"\ndef b(): return "payment receipt"'
    (workspace / _PATH).write_text(source, encoding="utf8")
    with (
        retrieval_session(f"修改 {_PATH} x payment receipt", "gemma_code"),
        patch("workbench.models.query_features._invoke_gemma") as invoke,
        patch("workbench.tools.retrieval_scope.record_skip") as skipped,
    ):
        if file_first:
            code_guidance(workspace, "document")
        discover_code(workspace, "document", Role.PROJECT_MANAGER)
        if not file_first:
            code_guidance(workspace, "document")
        invoke.assert_not_called()
        skipped.assert_called_once_with("index_exact", Role.PROJECT_MANAGER)


@pytest.mark.parametrize("change", ["modified", "syntax", "missing", "denied", "untracked"])
def test_changed_file_cannot_restore_unused_opportunity(workspace: Path, change: str) -> None:
    path = workspace / _PATH
    source = 'def a(): return "payment"\ndef b(): return "payment"'
    with (
        retrieval_session(f"修改 {_PATH} payment", "gemma_code"),
        patch("workbench.models.query_features._invoke_gemma") as invoke,
    ):
        path.write_text(source, encoding="utf8")
        code_guidance(workspace, "document")
        if change == "missing":
            path.unlink()
        elif change == "syntax":
            path.write_text("def broken(", encoding="utf8")
        elif change == "modified":
            path.write_text(source + "\n", encoding="utf8")
        if change == "denied":
            with patch("workbench.tools.retrieval_scope.has_public_paths", return_value=False):
                discover_code(workspace, "task", Role.BACKEND_DEVELOPER)
        elif change == "untracked":
            with patch.object(code_search, "_target_paths", return_value=[]):
                code_guidance(workspace, "task")
        else:
            code_guidance(workspace, "task")
        path.write_text(source, encoding="utf8")
        discover_code(workspace, "task", Role.BACKEND_DEVELOPER)
        invoke.assert_not_called()


def test_unavailable_file_ranking_counts_only_before_attempt(workspace: Path) -> None:
    (workspace / _PATH).write_text(_MULTIPLE, encoding="utf8")
    with (
        retrieval_session(_BUSINESS, "gemma_code"),
        patch.object(code_search, "rank_symbols", side_effect=sqlite3.Error),
        patch.object(code_search, "record_skip") as skipped,
    ):
        assert code_guidance(workspace, "document") is None
        skipped.assert_called_once_with("file_unavailable")
    with (
        retrieval_session(_BUSINESS, "gemma_code"),
        patch.object(
            code_search,
            "rank_symbols",
            side_effect=[list(parse_symbols(_PATH, _MULTIPLE).values()), sqlite3.Error],
        ),
        patch.object(code_search, "select_candidates", return_value=()) as select,
        patch.object(code_search, "record_skip") as skipped,
    ):
        assert code_guidance(workspace, "document") is None
        select.assert_called_once()
        skipped.assert_not_called()


def test_named_and_repository_search_share_one_decision(workspace: Path) -> None:
    (workspace / _PATH).write_text(_MULTIPLE, encoding="utf8")
    with (
        retrieval_session(_BUSINESS, "gemma_code"),
        patch.object(code_search, "select_candidates", return_value=(1,)) as select,
        patch("workbench.models.gemma.GemmaSession.keywords", side_effect=AssertionError),
    ):
        assert "本机定位建议" in (code_guidance(workspace, "document") or "")
        assert build_source_context(workspace, "document", role=Role.PROJECT_MANAGER)
        assert "本机定位建议" in (code_guidance(workspace, "task") or "")
        select.assert_called_once()


def test_code_selection_runs_once_and_rechecks_snapshots(workspace: Path) -> None:
    path = workspace / _PATH
    path.write_text(
        _MULTIPLE.replace("return", "'private-doc'\n        return", 1), encoding="utf8"
    )
    with (
        retrieval_session(_BUSINESS, "gemma_code"),
        patch.object(code_search, "select_candidates", return_value=(1,)) as select,
        patch.object(code_search, "log_event") as event,
        patch("workbench.retrieval.project_ranking.extract_features", side_effect=AssertionError),
        patch("workbench.retrieval.semantic_rank.open_ranker", side_effect=AssertionError),
    ):
        assert select_sections({"invoice", "amount"}, ["Invoice amount", "Other"]) == {0}
        assert code_guidance(workspace, "breakdown") is None
        select.assert_not_called()
        for phase in ("document", "task", "test", "review"):
            hint = code_guidance(workspace, phase)
            assert hint and "本机定位建议" in hint and "Invoice.amount L2-4" in hint
            assert "private" not in hint and "自行补查" in hint
        select.assert_called_once()
        assert "private" not in str(select.call_args)
        assert event.call_args.args[0] == "retrieval.code_selected"
        assert _PATH not in str(event.mock_calls)
        path.write_text("\n" + _MULTIPLE, encoding="utf8")
        refreshed = code_guidance(workspace, "repair")
        assert refreshed and "静态定位" in refreshed and "Invoice.amount L3-4" in refreshed
        path.unlink()
        assert code_guidance(workspace, "test") is None
        select.assert_called_once()


@pytest.mark.parametrize("failed", [True, False])
def test_code_fallback_preserves_static_lookup(workspace: Path, failed: bool) -> None:
    (workspace / _PATH).write_text(_MULTIPLE, encoding="utf8")
    with (
        patch.object(code_search, "select_candidates", return_value=()) as select,
        patch.object(code_search, "log_event") as event,
    ):
        if failed:
            select.side_effect = RuntimeError("private-error")
        for expected in (1, 2):
            with retrieval_session(_BUSINESS, "gemma_code"):
                for phase in ("document", "task"):
                    hint = code_guidance(workspace, phase)
                    assert hint and "静态定位" in hint and "Invoice.amount L2-3" in hint
                assert select.call_count == expected
        assert event.call_args_list[0].args[0] == (
            "retrieval.code_failed" if failed else "retrieval.code_empty"
        )
        assert "private" not in str(event.mock_calls)


def test_no_model_on_excluded_or_unmatched_targets(workspace: Path) -> None:
    with patch.object(code_search, "select_candidates", side_effect=AssertionError):
        for query in (f"禁止修改 {_PATH}", "修改缺失主题", f"修改 {_PATH}，定位 unrelated_topic"):
            with retrieval_session(query, "gemma_code"):
                assert code_guidance(workspace, "task") is None


def test_scope_and_untracked_files(workspace: Path) -> None:
    untracked = _PATH.replace("invoices", "draft")
    (workspace / untracked).write_text(_SOURCE, encoding="utf-8")
    previous = "core/monitor/backend/invoices.py"
    (workspace / previous).parent.mkdir(parents=True)
    (workspace / previous).write_text(_SOURCE, encoding="utf-8")
    subprocess.run(["git", "add", "--", previous], cwd=workspace, check=True)
    with patch.object(code_search, "read_snapshot", side_effect=AssertionError):
        for query in (
            f"禁止修改 {_PATH}",
            f"严禁修改 {_PATH}",
            f"未授权修改 {_PATH}",
            f"例如修改 {_PATH}",
            f"never edit {_PATH}",
            f"don't edit {_PATH}",
            f"禁止：\n修改 {_PATH}",
            f"示例：\n检查 {_PATH}",
            f"修改 {_PATH}，禁止读取该文件",
            f"修改 {_PATH}，不要访问上述文件",
            f"edit {_PATH}, do not read it",
            f"示例 {_PATH}",
            f"修改 ../{_PATH}",
            f"检查 D:/{_PATH}",
            f"检查 {untracked}",
            f"修改 {previous}，核对 Invoice.amount",
            _QUERY + f"，跳过 {_PATH}",
            "修改 backend/config/settings.py",
        ):
            with retrieval_session(query, "static"):
                assert code_guidance(workspace, "task") is None
        for mode in ("rules", "gemma", "hybrid", "rerank"):
            with retrieval_session(_QUERY, mode):
                assert code_guidance(workspace, "task") is None
        with retrieval_session(_QUERY, "static"):
            assert code_guidance(workspace, "breakdown") is None
            assert code_guidance(workspace, None) is None


def test_no_stale_hint_after_link_or_index_failure(workspace: Path) -> None:
    with retrieval_session(_QUERY, "static"), patch.object(code_search, "log_event") as event:
        with patch.object(code_search, "_bm25", side_effect=sqlite3.Error("private-error")):
            assert code_guidance(workspace, "task") is None
        (workspace / "link.py").hardlink_to(workspace / _PATH)
        assert code_guidance(workspace, "task") is None
        assert event.call_count == 2
        assert "private" not in str(event.mock_calls) and _PATH not in str(event.mock_calls)


def test_prompt_coordinates_only_in_workbench(workspace: Path) -> None:
    observer = BaseCallbackHandler()
    model = FakeListChatModel(responses=["完成"], callbacks=[observer])
    agent = role_agents._create_role_agent(Role.PROJECT_MANAGER, model)
    with (
        patch.object(observer, "on_chat_model_start") as started,
        retrieval_session(_QUERY, "static"),
    ):
        for active in (True, False):
            role_agents.invoke_role(
                agent,
                text=_QUERY,
                history=[],
                material=None,
                context=ProjectContext(root=workspace, workbench=active),
                request_id="a" * 32,
                phase="document",
                execution_role=None,
            )
            [[system, *_]] = started.call_args.args[1]
            assert ("Invoice.amount L2-3" in system.content) is active
            assert "private-source" not in system.content
            assert (
                "静态定位"
                not in system.content[: system.additional_kwargs[role_agents.PROJECT_PREFIX_CHARS]]
            )


def test_follow_up_uses_current_selection_and_keeps_changed_line_until_review(
    workspace: Path,
) -> None:
    path = workspace / _PATH
    key = _PATH + ":quote"
    query = f"修改 {_PATH}，检查 invoice_rate"
    original = "def quote():\n    total = 1\n    return invoice_rate\n"
    updated = original.replace("invoice_rate", "total")
    path.write_bytes(original.encode())
    with (
        retrieval_session(query, "gemma_code"),
        patch.object(code_search, "read_snapshot", wraps=read_snapshot) as read,
        patch.object(code_search, "parse_symbols", wraps=parse_symbols) as parse,
        patch.object(code_search, "select_candidates", return_value=(1,)) as select,
        patch.object(code_search, "log_event") as log,
    ):
        assert code_guidance(workspace, "task")
        assert current_source_plan(workspace, "task")[1] == {}
        path.write_bytes(updated.encode())
        for phase in ("test", "review"):
            assert f"{key} L1-3" in (code_guidance(workspace, phase) or "")
            candidates, changed = current_source_plan(workspace, phase)
            assert changed == {key: 3}
            ((symbol, digest),) = candidates
            assert symbol.name == key and "return total" in symbol.code
            assert digest == sha256(updated.encode()).digest()
            assert current_source_plan(workspace, phase) == ([], {})
        assert read.call_count == 3 and parse.call_count == 2
        path.write_bytes(("\n" + updated).encode())
        assert code_guidance(workspace, "repair")
        assert current_source_plan(workspace, "repair")[1] == {key: 4}
        path.write_bytes(b"def quote():\n    total = 1\n")
        assert code_guidance(workspace, "review")
        assert current_source_plan(workspace, "review")[1] == {key: 2}
        path.write_bytes(b"def quote(): return 1\ndef quote(): return 2\n")
        assert not code_guidance(workspace, "review")
        assert current_source_plan(workspace, "review") == ([], {})
        select.assert_not_called()
        assert _PATH not in str(log.mock_calls) and "invoice_rate" not in str(log.mock_calls)


def test_new_matching_definition_precedes_moved_candidates_within_limits(workspace: Path) -> None:
    path = workspace / _PATH
    source = "".join(f"def {name}(): return 1\n" for name in ("alpha", "beta", "gamma"))
    path.write_bytes(source.encode())
    with retrieval_session(f"修改 {_PATH}，检查 alpha beta gamma zeta", "static"):
        assert code_guidance(workspace, "task")
        path.write_bytes(("\n" + source + "def zeta(): return 2\ndef private(): return 3").encode())
        hint = code_guidance(workspace, "test")
        assert hint and len(hint.splitlines()) == 4
        assert hint.splitlines()[1] == f"{_PATH}:zeta L5-5"
        candidates, changed = current_source_plan(workspace, "test")
        assert len(candidates) == 3
        assert changed == {_PATH + ":zeta": 5}
        assert all(2 <= s.start <= 4 for s, _ in candidates[1:])
        assert code_guidance(workspace, "task")
        assert current_source_plan(workspace, "task")[1] == {}


def test_changed_caller_uses_only_existing_same_file_expansion(workspace: Path) -> None:
    path = workspace / _PATH
    source = "from .other import external\ndef total(): return external()\n" + "".join(
        f"def caller_{i}(): return total()\n" for i in range(5)
    )
    path.write_bytes(source.encode())
    other = _PATH.replace("invoices", "other")
    (workspace / other).write_bytes(b"def external(): return 10\n")
    subprocess.run(["git", "add", "--", other], cwd=workspace, check=True)
    query = f"修改 {_PATH}，检查 total"
    with (
        retrieval_session(query, "static"),
        patch.object(code_search, "read_snapshot", wraps=read_snapshot) as read,
    ):
        assert code_guidance(workspace, "task")
        path.write_bytes(source.replace("caller_4(): return", "caller_4(): return 1 +").encode())
        assert code_guidance(workspace, "review")
        picks, changed = current_source_plan(workspace, "review")
        assert len(picks) == 4 and picks[0][0].name == _PATH + ":caller_4"
        assert changed == {_PATH + ":caller_4": 7}
        assert [call.args[0] for call in read.call_args_list] == [path, path]
    with retrieval_session(query + "，不要展示源码", "static"):
        assert code_guidance(workspace, "task")
        path.write_bytes(source.encode())
        assert code_guidance(workspace, "review")
        assert current_source_plan(workspace, "review") == ([], {})


def test_source_plan_isolated_by_root_request_and_phase(workspace: Path) -> None:
    other = workspace / "second"
    (other / _PATH).parent.mkdir(parents=True)
    (other / _PATH).write_bytes(("\n" + _SOURCE).encode())
    subprocess.run(["git", "init", "-q"], cwd=other, check=True)
    subprocess.run(["git", "add", "--", _PATH], cwd=other, check=True)
    with retrieval_session(_QUERY, "static"):
        assert code_guidance(workspace, "task")
        assert code_guidance(other, "test")
        assert current_source_plan(other, "test")[1] == {}
        (workspace / _PATH).write_bytes(("\n" + _SOURCE).encode())
        assert "Invoice.amount L3-4" in (code_guidance(workspace, "test") or "")
        assert current_source_plan(workspace, "test")[1] == {}
        updated = _SOURCE.replace("'private-source'", "2")
        (workspace / _PATH).write_bytes(("\n" + updated).encode())
        assert code_guidance(workspace, "test")
        assert current_source_plan(workspace, "test")[1] == {_PATH + ":Invoice.amount": 4}
        with retrieval_session(_QUERY, "static"):
            assert code_guidance(workspace, "test")
            assert current_source_plan(workspace, "test")[1] == {}
        assert code_guidance(workspace, "review")
        assert current_source_plan(other, "review") == ([], {})
        assert not current_source_plan(workspace, "review")[0]
        assert code_guidance(workspace, "test")
        assert not current_source_plan(workspace, "review")[0]
        assert current_source_plan(workspace, "test") == ([], {})
        assert code_guidance(workspace, "review")
        assert current_source_plan(workspace, "review")[0]
        assert current_source_plan(workspace, "review") == ([], {})
    assert current_source_plan(workspace, "test") == ([], {})
