"""离线验证只读定位工具。只读取临时项目，不导入被分析的代码。"""

import subprocess
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.retrieval.code_index import parse_symbols
from workbench.tools import agent_tools
from workbench.tools import source_tools as tools
from workbench.tools.read_pages import capture_pages
from workbench.tools.tool_reply import decode_reply
from workbench.tools.tool_scope import ToolError, read_text, source_scope

_MODEL = "backend/models.py"
_API = "backend/api.py"
_DOC = "backend/README.md"


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    (tmp_path / "backend").mkdir()
    (tmp_path / _MODEL).write_text(
        "raise RuntimeError('never import')\n"
        "def total(count):\n    return count + 1\n"
        "class Left:\n    def process(self): return 0\n"
        "class Right:\n    def process(self): return 1\n",
        encoding="utf-8",
    )
    (tmp_path / _API).write_text(
        "from .models import total as compute\n"
        "from external import missing\n"
        "class Api:\n"
        "    @staticmethod\n"
        "    def load():\n"
        "        return compute(3) + missing()\n"
        "def shadow(compute): return compute(2)\n",
        encoding="utf-8",
    )
    (tmp_path / _DOC).write_text(
        "# 概览\n## 工具\n示例\n````py\n## 忽略\n```\n## 仍然忽略\n````\n"
        "### 参数\n说明\n## 用法 ###\n更多\n",
        encoding="utf-8",
    )
    for args in (("init", "-q"), ("add", "backend")):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    with source_scope():
        yield tmp_path


def test_literal_search_and_file_glob(root: Path) -> None:
    (root / "backend/sub").mkdir()
    (root / "backend/sub/models.py").touch()
    assert tools.search_files(root, "BACKEND/*els.py") == _MODEL
    assert tools.search_files(root, "backend/**/models.py").splitlines() == [
        _MODEL,
        "backend/sub/models.py",
    ]
    assert tools.search_files(root, "*els.py").splitlines() == [_MODEL, "backend/sub/models.py"]
    assert tools.search_files(root, "api") == _API
    assert tools.search_files(root, "nothing") == ""
    assert tools.search_code(root, "count + 1") == f"{_MODEL}:3:     return count + 1"
    assert tools.search_code(root, "count + 1", _API) == ""
    assert not tools.search_code(root, ".*", _MODEL)
    with pytest.raises(ToolError, match="invalid_arguments"):
        tools.search_code(root, "")


def test_search_context_marks_hits_and_merges_overlaps(root: Path) -> None:
    result = tools.search_code(root, ["total", "return count"], _MODEL, context_lines=1)
    assert result.splitlines() == [
        f"{_MODEL}:",
        "1- raise RuntimeError('never import')",
        "2: def total(count):",
        "3:     return count + 1",
        "4- class Left:",
    ]
    assert not tools.search_code(root, "absent", _MODEL, context_lines=5)
    for invalid in (-1, True, 6):
        with pytest.raises(ToolError, match="invalid_arguments"):
            tools.search_code(root, "total", _MODEL, context_lines=invalid)


def test_auto_read_finds_definition_and_keeps_references_from_one_scan(root: Path) -> None:
    with patch.object(tools, "read_text", wraps=read_text) as read:
        result = tools.inspect_code(root, "total", [_API + ":Api.load"], auto_read=True)
    assert read.call_count == 3
    assert result.startswith(f"[1 ok]\n{_MODEL}:\n2: def total(count):\n3-     return count + 1")
    assert f"{_API}:1: from .models import total as compute" in result
    assert "[2 ok]\n4:     @staticmethod" in result
    assert "class Left" not in result
    overlap = tools.inspect_code(root, "total", [_MODEL + ":total"], auto_read=True)
    assert overlap.count("return count + 1") == 1
    assert not tools.search_code(root, "absent", auto_read=True)


def test_auto_read_uses_nearest_python_and_markdown_scope(root: Path) -> None:
    method = tools.search_code(root, "compute(3)", auto_read=True)
    assert "4-     @staticmethod" in method and "6:         return compute(3)" in method
    assert "class Api" not in method and "def shadow" not in method
    assert tools.search_code(root, "说明", auto_read=True) == f"{_DOC}:\n9- ### 参数\n10: 说明"
    assert "## 工具" in tools.search_code(root, "仍然忽略", auto_read=True)
    assert tools.search_code(root, "tot", whole_word=True, auto_read=True) == ""
    assert "return count" not in tools.search_code(root, "total", _API, auto_read=True)
    with pytest.raises(ToolError, match="invalid_path"):
        tools.search_code(root, "total", [_MODEL, "../untrusted.py"], auto_read=True)


def test_auto_read_removes_only_visible_neighbors_across_selections(root: Path) -> None:
    partial = tools.inspect_code(root, "total", [_MODEL + ":3-3"], auto_read=True)
    assert partial.count("return count + 1") == 1 and "2: def total(" in partial
    items = [_API + ":4-4", _API + ":6-7"]
    combined = tools.inspect_code(root, "load", items, auto_read=True)
    assert combined.count("@staticmethod") == combined.count("return compute(3)") == 1
    assert "5:     def load()" in combined
    other = tools.inspect_code(root, "total", [_API + ":3-3"], auto_read=True)
    assert "3-     return count + 1" in other
    empty = tools.inspect_code(root, "not_found", [_API + ":3-3"], auto_read=True)
    assert empty.startswith("[1 empty]\n[2 ok]")


@pytest.mark.parametrize("search", [True, False])
def test_overlapping_batch_fits_before_paging(root: Path, search: bool) -> None:
    source = "def total(value):\n" + "    value += 1\n" * 260 + "    return value\n"
    (root / _MODEL).write_text(source, encoding="utf8")
    name = "inspect_code" if search else "read_batch"
    args = (
        {"query": "total", "items": [_MODEL + ":total"], "auto_read": True}
        if search
        else {"items": [_MODEL + ":total", _MODEL + ":2-240"]}
    )
    with capture_pages() as pages:
        body = decode_reply(name, agent_tools._execute(root, False, name, args))
    assert body.status == "ok" and not body.truncated and not pages
    assert len(body.text) <= 8000 and body.text.count("value += 1") == 260
    assert tools.read_symbol(root, _MODEL, "total") in body.text
    if search:
        assert f"[1 ok]\n{_MODEL}:\n1: def total(value):" in body.text
        assert f"{_API}:1: from .models import total as compute" in body.text
        assert "[2 ok]\n1: def total(value):" in body.text
    else:
        assert body.text.endswith("[2 ok]\nL2-240 见[1]")


def test_over_budget_batch_cannot_borrow_another_files_lines(root: Path) -> None:
    code = "def total(value):\n" + "    value += 1\n" * 260 + "    return value\n"
    for path in (_MODEL, _API):
        (root / path).write_text(code, encoding="utf8")
    with capture_pages() as pages:
        result = tools.read_batch(root, [_MODEL + ":total", _API + ":2-240"])
    assert "见[1]" not in result and {p.section for p in pages} == {1, 2}
    with capture_pages() as pages:
        result = tools.inspect_code(root, "total", [_API + ":total"], path=_MODEL, auto_read=True)
    assert "2-     value += 1" in result and {p.section for p in pages} == {1, 2}


def test_overlapping_batch_falls_back_for_masked_or_incomplete_evidence(root: Path) -> None:
    file = root / _MODEL
    code = "def total(value):\n" + "    value += 1\n" * 330 + "    return value\n"
    file.write_text(code + "api_key = 'FAKE_EXAMPLE'\n", encoding="utf8")
    with capture_pages() as pages:
        result = tools.inspect_code(root, "total", [_MODEL], auto_read=True)
    assert "FAKE_EXAMPLE" not in result and "[redacted]" in result
    assert "2-     value += 1" in result and {p.section for p in pages} == {1, 2}
    with pytest.raises(ToolError) as failed:
        tools.read_batch(root, [_MODEL + ":total", _MODEL + ":2-240", "../denied.py"])
    assert "[3 error=invalid_path]" in failed.value.detail and "见[1]" not in failed.value.detail
    with capture_pages() as pages:
        result = tools.read_batch(root, [_MODEL + ":missing", _MODEL + ":total", _MODEL + ":2-240"])
    assert not pages and result.startswith("[1 empty]\n[2 ok]") and result.endswith("见[2]")


def test_auto_read_truncated_and_redacted_selections_cannot_hide_neighbors(root: Path) -> None:
    (root / _MODEL).write_text(
        "# padding\n" * 1000 + "def total():\n    return 7\n" + "# after\n" * 1000,
        encoding="utf8",
    )
    with capture_pages() as pages:
        result = tools.inspect_code(root, "total", [_MODEL], auto_read=True)
    assert "1002-     return 7" in result and "[2 truncated]" in result
    assert len(pages) == 1 and pages[0].section == 2
    assert pages[0].missing_start <= 1002 <= pages[0].missing_end
    (root / _MODEL).write_text(
        "def total():\n    return 7\napi_key = 'FAKE_EXAMPLE'\n", encoding="utf8"
    )
    result = tools.inspect_code(root, "total", [_MODEL + ":2-3"], auto_read=True)
    assert "2-     return 7" in result and "[redacted]" in result and "FAKE_EXAMPLE" not in result


@pytest.mark.parametrize(
    "code",
    ["if flag:\n    def total(): pass\n", "def outer():\n    async def total(): pass\n"],
)
def test_auto_read_unindexed_definition_is_still_ambiguous(root: Path, code: str) -> None:
    (root / _API).write_text(code, encoding="utf8")
    assert tools.search_code(root, "total", auto_read=True) == tools.search_code(root, "total")


def test_auto_read_ambiguous_results_keep_candidates_without_expansion(root: Path) -> None:
    for query in ("process", "return"):
        assert tools.search_code(root, query, auto_read=True) == tools.search_code(root, query)
    for count in (1, 2):
        (root / _API).write_text("def total():\n    return 8\n" * count, encoding="utf8")
        assert tools.search_code(root, "total", auto_read=True) == tools.search_code(root, "total")
    (root / _API).write_text("def total(:\n", encoding="utf8")
    with pytest.raises(ToolError, match="parse_failed") as failure:
        tools.inspect_code(root, "total", [_MODEL + ":total"], auto_read=True)
    assert "[2 ok]\n2: def total" in failure.value.detail


def test_auto_read_long_scope_prioritizes_the_hit(root: Path) -> None:
    (root / _DOC).write_text("# Guide\n" + "General\n" * 1100 + "Specific\n", encoding="utf8")
    args = {"query": "Specific", "auto_read": True}
    body = decode_reply("search_code", agent_tools._execute(root, False, "search_code", args))
    assert body.truncated and body.text.count("1102: Specific") == 1


@pytest.mark.parametrize("name", ["search_code", "inspect_code"])
def test_auto_read_preserves_limits_and_redaction(root: Path, name: str) -> None:
    (root / _MODEL).write_text(
        "def total():\n    api_key='FAKE_EXAMPLE'\n" + "    result = 1\n" * 1000, encoding="utf8"
    )
    args = {"query": "total", "auto_read": True}
    if name == "inspect_code":
        args["items"] = [_DOC + "#参数"]
    with capture_pages() as pages:
        body = decode_reply(name, agent_tools._execute(root, False, name, args))
    assert body.status == "ok" and body.truncated
    assert "[redacted]" in body.text and "FAKE_EXAMPLE" not in body.text
    assert len(pages) == 1 and pages[0].reason == "search" and pages[0].section == 1
    if name == "inspect_code":
        assert "[2 ok]" in body.text and "说明" in body.text
    for extra in ({"query": ["total"]}, {"context_lines": 2}, {"symbol": True}, {"auto_read": 1}):
        invalid = decode_reply(name, agent_tools._execute(root, False, name, {**args, **extra}))
        assert invalid.error == "invalid_arguments"


def test_inspect_code_shares_one_snapshot_and_returns_ordered_evidence(root: Path) -> None:
    with patch.object(tools, "read_text", wraps=read_text) as read:
        text = tools.inspect_code(
            root, ["total", "compute"], [f"{_MODEL}:total", f"{_DOC}#参数"], [_API, _MODEL], 1
        )
    assert read.call_count == 3
    assert text.startswith(f"[1 ok]\n{_API}:\n1: ")
    assert (
        f"{_MODEL}:\n1- " in text
        and "\n3-     return count + 1\n[2 ok]\n2: def total(count):" in text
    )
    assert "[3 ok]\n9: ### 参数" in text
    assert tools.inspect_code(root, "absent", [f"{_MODEL}:absent"]) == ""


def test_paired_queries_share_snapshots_and_deduplicate_overlaps(root: Path) -> None:
    with patch.object(tools, "read_text", wraps=read_text) as read:
        result = tools.inspect_code(
            root,
            ["total", "compute", "total", "return"],
            [_MODEL + ":total"],
            ["backend/*.py", _API, _API, _MODEL],
            paired=True,
            whole_word=True,
        )
        assert read.call_count == 2
    assert result.count(f"{_API}:\n1:") == 1
    assert (
        "\n6:         return compute" in result and f"{_MODEL}:\n2: def total(count):\n3:" in result
    )
    assert not tools.search_code(root, ["total", "return"], [_DOC, _DOC], paired=True)
    with pytest.raises(ToolError, match="invalid_path") as failure:
        tools.inspect_code(root, ["total", "x"], [_DOC], [_API, "../hidden.py"], paired=True)
    assert failure.value.detail.startswith("[1 error=invalid_path]\n[2 ok]")
    assert "hidden.py" not in failure.value.detail


def test_whole_word_matches_escaped_literals_and_preserves_context(root: Path) -> None:
    (root / _API).write_text("RuntimeError\nRun_1\n预Run\nRun()\na.b\naxb\n", encoding="utf8")
    assert tools.search_code(root, ["Run", "a.b"], _API, 1, whole_word=True).splitlines() == [
        f"{_API}:",
        "3- 预Run",
        "4: Run()",
        "5: a.b",
        "6- axb",
    ]
    assert tools.search_code(root, "Run", _API).splitlines() == [
        f"{_API}:",
        "1: RuntimeError",
        "2: Run_1",
        "3: 预Run",
        "4: Run()",
    ]


def test_inspect_code_rechecks_handoff_on_current_snapshot(root: Path) -> None:
    with patch.object(tools, "read_text", wraps=read_text) as read:
        text = tools.inspect_code(
            root, "compute", [f"{_MODEL}:total@99", f"{_API}:compute@6", f"{_API}:moved@1"], _API
        )
    assert read.call_count == 2
    assert f"[1 ok]\n{_API}:\n1:" in text
    assert f"[2 ok]\n{_MODEL}:total L2-3\n2: def total" in text
    assert "[3 ok]\n仅同名文本" in text and "6:         return compute" in text
    assert text.endswith("[4 empty]")
    assert not tools.read_batch(root, [f"{_API}:comp@6", f"{_API}:unknown@99"])


@pytest.mark.parametrize(
    "item", ["total@0", "total@1@2", "total@-1", "total()@1", "total@99999999999"]
)
def test_invalid_handoff_is_not_a_line_read(root: Path, item: str) -> None:
    with pytest.raises(ToolError, match="invalid_arguments"):
        tools.read_batch(root, [f"{_MODEL}:{item}"])


@pytest.mark.parametrize("item", ["../other.py:total@1", "backend/config/settings.json:key@1"])
def test_handoff_cannot_grant_new_paths(root: Path, item: str) -> None:
    with pytest.raises(ToolError, match="invalid_path"):
        tools.read_batch(root, [item])


def test_inspect_code_limits_and_partial_failures(root: Path) -> None:
    items = [f"{_MODEL}:total", "../forbidden.py"]
    with pytest.raises(ToolError) as failure:
        tools.inspect_code(root, "total", items, _API)
    assert failure.value.detail.startswith(f"[1 ok]\n{_API}:1:")
    assert "[3 error=" in failure.value.detail
    with pytest.raises(ToolError) as failure:
        tools.inspect_code(root, "total", items[:1], "../forbidden.py")
    assert "[1 error=" in failure.value.detail and "[2 ok]" in failure.value.detail
    (root / _API).write_text("total()\n" * 1500, encoding="utf8")
    text = tools.inspect_code(root, "total", [f"{_MODEL}:2-3"] * 7, _API)
    assert text.startswith("[1 truncated]") and "[8 ok]" in text and len(text) <= 8000


def test_numbered_lines_and_range_validation(root: Path) -> None:
    assert tools.read_file(root, _MODEL).startswith("raise RuntimeError")
    assert tools.read_lines(root, _MODEL, 2, 3) == "2: def total(count):\n3:     return count + 1"
    assert tools.read_lines(root, _MODEL, 7, 9) == "7:     def process(self): return 1"
    for start, end in [(0, 1), (2, 1), (True, 1)]:
        with pytest.raises(ToolError, match="invalid_arguments"):
            tools.read_lines(root, _MODEL, start, end)
    with pytest.raises(ToolError, match="out_of_range"):
        tools.read_lines(root, _MODEL, 8, 9)
    with pytest.raises(ToolError):
        tools.read_file(root, "../other.py")


def test_read_nested_section_ignores_code_fences(root: Path) -> None:
    result = tools.read_docs(root, _DOC, "## 工具")
    assert result.startswith("2: ## 工具") and result.endswith("10: 说明")
    assert tools.read_docs(root, _DOC, "参数") == "9: ### 参数\n10: 说明"
    assert tools.read_docs(root, _DOC, "用法") == "11: ## 用法 ###\n12: 更多"
    assert not tools.read_docs(root, _DOC, "忽略")
    (root / _DOC).write_text("# 文档\n## 重复\n## 重复\n", encoding="utf-8")
    with pytest.raises(ToolError, match="ambiguous_heading"):
        tools.read_docs(root, _DOC, "重复")
    with pytest.raises(ToolError, match="unsupported_file"):
        tools.read_docs(root, _MODEL, "入口")


def test_exact_symbols_include_decorators_and_reject_ambiguity(root: Path) -> None:
    assert tools.find_symbol(root, "Api.load") == f"{_API}:Api.load L4-6"
    assert tools.read_symbol(root, _API, "load").startswith("4:     @staticmethod")
    assert len(tools.find_symbol(root, "process", _MODEL).splitlines()) == 2
    assert tools.read_symbol(root, _MODEL, "Left.process").startswith("5: ")
    assert not tools.read_symbol(root, _MODEL, "missing")
    with pytest.raises(ToolError, match="ambiguous_symbol"):
        tools.read_symbol(root, _MODEL, "process")
    with pytest.raises(ToolError, match="invalid_arguments"):
        tools.find_symbol(root, "../escape")
    with pytest.raises(ToolError, match="unsupported_file"):
        tools.find_symbol(root, "load", _DOC)
    assert not tools.find_symbol(root, "load", "backend/*.md")


def test_static_dependencies_are_scoped_and_never_executed(root: Path) -> None:
    assert tools.find_references(root, _MODEL, "total") == f"{_API}:Api.load L4-6"
    assert tools.get_dependencies(root, _API, "Api.load") == f"{_MODEL}:total L2-3"
    assert tools.get_dependencies(root, _API, "shadow") == ""
    assert tools.find_references(root, _API, "missing") == ""
    (root / _API).write_text("def broken(", encoding="utf-8")
    with pytest.raises(ToolError, match="parse_failed"):
        tools.find_references(root, _MODEL, "total")
    assert tools.find_symbol(root, "total", _MODEL) == f"{_MODEL}:total L2-3"


def test_exhausted_budget_never_implies_no_results(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "_MAX_FILES", 1)
    with pytest.raises(ToolError, match="scan_limit"):
        tools.search_code(root, "missing")
    monkeypatch.setattr(tools, "_MAX_CHARS", 1)
    with pytest.raises(ToolError, match="scan_limit"):
        tools.find_symbol(root, "missing", _API)


def test_wide_search_is_marked_and_untracked_tests_are_visible(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "tests/test_total.py"
    (root / "tests").mkdir()
    (root / path).write_text("def test_total():\n    assert True\n", encoding="utf-8")
    assert tools.find_symbol(root, "test_total") == f"{path}:test_total L1-2"
    monkeypatch.setattr(tools, "_MAX_MATCH_CHARS", 16)
    assert tools.search_code(root, "def").endswith("[truncated]")


def test_multiple_literals_files_and_scope_deduplication(root: Path) -> None:
    with patch.object(tools, "read_text", wraps=read_text) as read:
        found = tools.search_code(
            root, ["return", "compute(", "return"], [r".\backend\api.py", _MODEL, "backend/*.py"]
        )
        assert read.call_count == 2
    assert found.count(f"{_API}:\n6:") == 1 and found.count(f"{_MODEL}:\n3:") == 1
    assert found == tools.search_code(root, ["return", "compute("], "backend/")
    assert not tools.search_code(root, "return", ["backend/*.md", "backend/missing/*.py"])
    assert tools.search_code(root, "工具", [_DOC, "backend/missing/*.py"]) == f"{_DOC}:2: ## 工具"
    assert (
        tools.find_symbol(root, "Api.load", [r".\backend", "backend/*.py"])
        == f"{_API}:Api.load L4-6"
    )
    assert tools.find_symbol(root, "Api.load", "backend") == f"{_API}:Api.load L4-6"
    assert tools.find_references(root, r".\backend\models.py", "total") == f"{_API}:Api.load L4-6"
    assert tools.get_dependencies(root, r".\backend\api.py", "Api.load") == f"{_MODEL}:total L2-3"


def test_batch_query_rejects_invalid_items_before_any_read(root: Path) -> None:
    with patch.object(tools, "read_text", side_effect=AssertionError):
        for bad in ([], ["one", ""], ["two\nlines"], ["x" * 513], ["x"] * 9):
            with pytest.raises(ToolError, match="invalid_arguments"):
                tools.search_code(root, bad)
            with pytest.raises(ToolError, match="invalid_arguments"):
                tools.search_code(root, "a", bad)
        with pytest.raises(ToolError, match="invalid_path"):
            tools.search_code(root, "return", ["backend", "../outside"])
        for bad in ([], ["one"] * 9):
            with pytest.raises(ToolError, match="invalid_arguments"):
                tools.read_batch(root, bad)


def test_mixed_read_uses_one_snapshot_and_parse_per_file(root: Path) -> None:
    with (
        patch.object(tools, "read_text", wraps=read_text) as read,
        patch.object(tools, "parse_symbols", wraps=parse_symbols) as parse,
    ):
        results = tools.read_batch(
            root,
            [
                _MODEL + ":2-3",
                r".\backend\models.py:Left.process",
                _MODEL + ":Right.process",
                _DOC + "#参数",
                _API,
                _MODEL + ":missing",
                _MODEL + ":4-4",
            ],
        )
        assert read.call_count == 3 and parse.call_count == 1
    assert results == "\n".join(
        [
            "[1 ok]\n" + tools.read_lines(root, _MODEL, 2, 3),
            "[2 ok]\n" + tools.read_symbol(root, _MODEL, "Left.process"),
            "[3 ok]\n" + tools.read_symbol(root, _MODEL, "Right.process"),
            "[4 ok]\n" + tools.read_docs(root, _DOC, "参数"),
            "[5 ok]\n" + tools.read_file(root, _API),
            "[6 empty]",
            "[7 ok]\n" + tools.read_lines(root, _MODEL, 4, 4),
        ]
    )
    assert not tools.read_batch(root, [_MODEL + ":missing", _DOC + "#missing"])
    (root / _MODEL).write_text("class Updated: pass\n", encoding="utf8")
    assert "Updated" in tools.read_batch(root, [_MODEL + ":Updated"])


def test_batch_preserves_errors_and_successes_without_echoing_unsafe_inputs(root: Path) -> None:
    with pytest.raises(ToolError, match="invalid_path") as error:
        tools.read_batch(
            root, ["../private.txt", _MODEL + ":process", _DOC + "#用法", _MODEL + ":0-1"]
        )
    assert "private" not in error.value.detail
    assert error.value.detail.splitlines() == [
        "[1 error=invalid_path]",
        "[2 error=ambiguous_symbol]",
        "[3 ok]",
        "11: ## 用法 ###",
        "12: 更多",
        "[4 error=invalid_arguments]",
    ]
    (root / _DOC).write_bytes(b"\xff")
    with pytest.raises(ToolError, match="read_failed") as error:
        tools.read_batch(root, [_DOC, _MODEL + ":2-2"])
    assert "[2 ok]" in error.value.detail


def test_read_reference_requires_complete_matching_numbered_lines(root: Path) -> None:
    (root / _API).write_text((root / _MODEL).read_text(encoding="utf8"), encoding="utf8")
    text = tools.inspect_code(
        root, "absent", [_MODEL + ":2-5", _MODEL + ":total", _MODEL + ":3-6", _API + ":total"], _API
    )
    assert text.startswith("[1 empty]\n[2 ok]\n2: def total")
    assert "[3 ok]\nL2-3 见[2]\n[4 ok]\n3:     return count + 1" in text
    assert "[5 ok]\n2: def total" in text
    assert text.count("def total") == 2


def test_batch_never_points_to_missing_lines_or_forged_numbers(root: Path) -> None:
    (root / _DOC).write_text(
        "2: example content\nexample content\n" + "x" * 8200 + "\nlast line", encoding="utf8"
    )
    text = tools.read_batch(root, [_DOC, _DOC + ":2-2", _DOC + ":1-4", _DOC + ":4-4"])
    assert "[1 truncated]" in text and "[2 ok]\n2: example content" in text
    assert "[3 truncated]" in text and text.endswith("[4 ok]\n4: last line")


def test_batch_truncates_only_between_lines_and_reports_every_part(root: Path) -> None:
    (root / _DOC).write_text("start\n" + "x" * 9000 + "secret=value\n", encoding="utf8")
    results = tools.read_batch(root, [_DOC] * 7 + [_MODEL + ":2-3"])
    assert len(results) <= 8000 and "xxx" not in results
    assert all(f"[{n} truncated]\nstart" in results for n in range(1, 8))
    assert "[8 ok]\n2: def total" in results


@pytest.mark.parametrize("long_first", [False, True])
def test_batch_reuses_short_items_budget_in_either_order(root: Path, long_first: bool) -> None:
    long_text = "a" * 7600
    (root / _DOC).write_text(long_text, encoding="utf8")
    items = [_MODEL + ":2-3", _MODEL + ":missing", _DOC]
    if long_first:
        items.reverse()
    result = tools.read_batch(root, items)
    assert len(result) <= 8000 and "truncated" not in result
    assert f"[{items.index(_DOC) + 1} ok]\n{long_text}" in result
    assert f"[{items.index(_MODEL + ':missing') + 1} empty]" in result
    assert "2: def total" in result


def test_batch_shares_extra_budget_between_long_parts(root: Path) -> None:
    (root / _DOC).write_text("a" * 3700 + "\n" + "b" * 900, encoding="utf8")
    (root / _API).write_text("c" * 3800 + "\n" + "d" * 900, encoding="utf8")
    with capture_pages() as pages:
        result = tools.read_batch(root, [_DOC, _MODEL + ":2-2", _API])
    assert [(page.section, page.reason) for page in pages] == [(1, "batch"), (3, "batch")]
    assert result.splitlines() == [
        "[1 truncated]",
        "a" * 3700,
        "… 省略 L2-2",
        "[2 ok]",
        "2: def total(count):",
        "[3 truncated]",
        "c" * 3800,
        "… 省略 L2-2",
    ]
    assert len(result) <= 8000


@pytest.mark.parametrize("selector", ["", ":3-890", ":long", ":long@77", "#Notes"])
def test_resume_covers_missing_lines_and_only_missing_lines(root: Path, selector: str) -> None:
    path = _DOC if selector == "#Notes" else _MODEL
    header = "# title\n# unrelated\n" + ("# Notes" if path == _DOC else "def long():")
    text = header + "\n" + "".join(f"    value = {i:05d}.0\n" for i in range(4, 891))
    (root / path).write_text(text, encoding="utf8")
    item = path + selector
    with capture_pages() as pages:
        result = tools.read_batch(root, [item])
    (page,) = pages
    assert page.reason == "file" and page.first_line == (3 if selector else 1)
    assert page.last_line == 890 and "value = 00890" in result and "value = 00004" in result
    assert page.total_chars > 8000 and 0 < page.returned_chars < 8000
    assert len(result) <= 8000
    for _ in range(6):
        start, end = page.missing_start, page.missing_end
        with capture_pages() as more:
            extra = tools.read_remaining(root, item, page.snapshot, start, end)
        assert len(extra) <= 8000 and f"{start}:     value = {start:05d}" in extra
        result += "\n" + extra
        if not more:
            break
        (page,) = more
        assert (page.first_line, page.last_line) == (start, end)
        assert start < page.missing_start <= page.missing_end < end
    assert all(result.count(f"value = {i:05d}") == 1 for i in range(4, 891))


@pytest.mark.parametrize("excess", [0, 1])
@pytest.mark.parametrize("reverse", [False, True])
def test_small_overage_borrows_only_within_batch_budget(
    root: Path, excess: int, reverse: bool
) -> None:
    # 8000 字符减去段间换行，两段均额 3999，按 115% 向下取整后最多 4598。
    size = 4598 - len("[1 ok]\n") + excess
    (root / _DOC).write_text("x" * size, encoding="utf8")
    (root / _API).write_text("run()\n" * 2400, encoding="utf8")
    items = [_API, _DOC] if reverse else [_DOC, _API]
    with capture_pages() as pages:
        text = tools.read_batch(root, items)
    assert len(text) <= 8000
    assert ("x" * size in text) == (excess == 0)
    assert len(pages) == 1 + excess
    other = next(p for p in pages if p.section == items.index(_API) + 1)
    assert other.returned_chars >= 3000


def test_resume_authorizes_current_source_and_checks_selected_range(root: Path) -> None:
    text = "head\n" + "".join(f"item {i:05d}\n" for i in range(2, 1800))
    (root / _DOC).write_text(text, encoding="utf8")
    item = f"{_DOC}:100-1700"
    with capture_pages() as pages:
        tools.read_batch(root, [item])
    (page,) = pages
    with patch.object(tools, "read_text", wraps=read_text) as read:
        answer = tools.read_remaining(root, item, page.snapshot, 1001, 1002)
    assert read.call_count == 1
    assert answer == "[1 ok]\n1001: item 01001\n1002: item 01002"
    for first, last in [(True, 200), (99, 100), (300, 299), (100, 1701)]:
        with pytest.raises(ToolError, match="invalid_arguments"):
            tools.read_remaining(root, item, page.snapshot, first, last)
    (root / _DOC).write_text(text.replace("head", "next"), encoding="utf8")
    with pytest.raises(ToolError, match="invalid_arguments"):
        tools.read_remaining(root, item, page.snapshot, 1001, 1002)
    with pytest.raises(ToolError, match="invalid_path"):
        tools.read_remaining(root, "../private.py", page.snapshot, 1, 2)


def test_pages_distinguish_overlong_lines_and_search(root: Path) -> None:
    (root / _DOC).write_text("x" * 8500 + "secret=dummy", encoding="utf8")
    (root / _API).write_text("target()\n" * 900, encoding="utf8")
    with capture_pages() as outer:
        with capture_pages() as inner:
            text = tools.read_batch(root, [_DOC])
        result = tools.inspect_code(root, "target", [f"{_MODEL}:total"], _API)
    assert "dummy" not in text and "xxx" not in text and "单行过长" in text
    assert len(inner) == 1 and inner[0].reason == "line" and inner[0].returned_chars == 0
    assert len(outer) == 1 and outer[0].reason == "search" and not outer[0].snapshot
    assert outer[0].section == 1 and "缩小搜索范围" in result and "[2 ok]" in result


def test_oversized_middle_line_does_not_hide_other_readable_rows(root: Path) -> None:
    text = "header\n" + "x" * 9000 + "\n" + "item\n" * 1500 + "last\n\n"
    (root / _DOC).write_text(text, encoding="utf8")
    with capture_pages() as pages:
        body = tools.read_batch(root, [_DOC])
    (first,) = pages
    assert first.reason == "file" and first.last_line == 1504 and first.missing_start == 2
    assert body.endswith("last\n") and "xxx" not in body
    with capture_pages() as pages:
        rest = tools.read_remaining(root, _DOC, first.snapshot, 2, first.missing_end)
    assert "xxx" not in rest and "item" in rest
    while pages and pages[0].reason != "line":
        (page,) = pages
        assert page.missing_start == 2 and page.missing_end < page.last_line
        with capture_pages() as pages:
            rest += tools.read_remaining(root, _DOC, page.snapshot, 2, page.missing_end)
    (blocked,) = pages
    assert blocked.missing_start == blocked.missing_end == 2
    assert body.count("item") + rest.count("item") == 1500
    assert "单行过长" in rest


def test_search_scan_limit_has_no_file_coordinates_or_continuation(root: Path) -> None:
    (root / _DOC).write_text("find this " + "x" * 150000 + "\n", encoding="utf8")
    with capture_pages() as pages:
        body = tools.inspect_code(root, "find this", [_MODEL], path=_DOC)
    (page,) = pages
    assert page.reason == "search" and page.snapshot == ""
    assert body.startswith("[1 truncated]") and "缩小搜索范围" in body


def test_batch_out_of_range_only_reports_authorized_line_counts(root: Path) -> None:
    (root / _DOC).write_text("", encoding="utf8")
    (root / _API).write_text("v" * 7500, encoding="utf8")
    with pytest.raises(ToolError, match="out_of_range") as error:
        tools.read_batch(root, [_MODEL + ":8-8", "../private.py:3-5", _DOC + ":1-2", _API])
    assert error.value.detail.splitlines() == [
        "[1 error=out_of_range] lines=7",
        "[2 error=invalid_path]",
        "[3 error=out_of_range] lines=0",
        "[4 ok]",
        "v" * 7500,
    ]
    assert len(error.value.detail) <= 8000


def test_section_budget_counts_labels_and_separators(root: Path) -> None:
    sections = ["定义\n" + "a" * 7940, "引用", ""]
    sections[0] += "b" * (8000 - len(tools.format_sections(sections)))
    exact = tools.format_sections(sections)
    assert len(exact) == 8000 and "truncated" not in exact
    (root / _DOC).write_text(sections[0], encoding="utf8")
    assert tools.format_sections([sections[0]]) == tools.read_batch(root, [_DOC])
    sections[0] += "x"
    assert tools.format_sections(sections) == "[1 truncated]\n定义\n[2 ok]\n引用\n[3 empty]"
    assert not tools.format_sections(["", ""])
    for invalid in ([], ["a"] * 9):
        with pytest.raises(ToolError, match="invalid_arguments"):
            tools.format_sections(invalid)
