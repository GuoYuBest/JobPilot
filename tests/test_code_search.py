"""静态定位只提供坐标，缺少可靠证据时保留原检索流程。"""

import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from core.roles import ProjectContext, Role, code_search, role_agents
from core.roles.code_index import parse_symbols
from core.roles.code_search import code_guidance, rank_symbols
from core.roles.project_ranking import retrieval_session, select_sections

_PATH = "core/monitor/backend/invoices.py"
_QUERY = f"修改 {_PATH}，核对 Invoice.amount"
_SOURCE = "class Invoice:\n    def amount(self):\n        return 'private-source'\n"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    source = tmp_path / _PATH
    source.parent.mkdir(parents=True)
    source.write_text(_SOURCE, encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("示例规则", encoding="utf-8")
    for args in (("init", "-q"), ("add", "--", _PATH)):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    return tmp_path


def test_static_ranking_dependency_overlap_and_missing() -> None:
    source = "from .total import compute as calc\n" + _SOURCE.replace("'private-source'", "calc()")
    symbols = list(parse_symbols(_PATH, source).values())
    target = "core/monitor/backend/total.py"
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
        patch("core.roles.project_ranking.extract_features", side_effect=AssertionError),
        patch("core.roles.semantic_rank.open_ranker", side_effect=AssertionError),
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


def test_code_selection_runs_once_and_rechecks_snapshots(workspace: Path) -> None:
    path = workspace / _PATH
    path.write_text(_SOURCE.replace("return", "'private-doc'\n        return"), encoding="utf8")
    with (
        retrieval_session(_QUERY, "gemma_code"),
        patch.object(code_search, "select_candidates", return_value=(1,)) as select,
        patch.object(code_search, "log_event") as event,
        patch("core.roles.project_ranking.extract_features", side_effect=AssertionError),
        patch("core.roles.semantic_rank.open_ranker", side_effect=AssertionError),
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
        path.write_text("\n" + _SOURCE, encoding="utf8")
        refreshed = code_guidance(workspace, "repair")
        assert refreshed and "静态定位" in refreshed and "Invoice.amount L3-4" in refreshed
        path.unlink()
        assert code_guidance(workspace, "test") is None
        select.assert_called_once()


@pytest.mark.parametrize("failed", [True, False])
def test_code_fallback_preserves_static_lookup(workspace: Path, failed: bool) -> None:
    with (
        patch.object(code_search, "select_candidates", return_value=()) as select,
        patch.object(code_search, "log_event") as event,
    ):
        if failed:
            select.side_effect = RuntimeError("private-error")
        for expected in (1, 2):
            with retrieval_session(_QUERY, "gemma_code"):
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
