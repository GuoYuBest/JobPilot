"""离线验证只读定位工具。只读取临时项目，不导入被分析的代码。"""

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from core.development import source_tools as tools
from core.development.tool_scope import ToolError, source_scope

_MODEL = "core/models.py"
_API = "core/api.py"
_DOC = "core/README.md"


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    (tmp_path / "core").mkdir()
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
    for args in (("init", "-q"), ("add", "core")):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    with source_scope():
        yield tmp_path


def test_literal_search_and_file_glob(root: Path) -> None:
    assert tools.search_files(root, "CORE/*els.py") == _MODEL
    assert tools.search_files(root, "api") == _API
    assert tools.search_files(root, "nothing") == ""
    assert tools.search_code(root, "count + 1") == f"{_MODEL}:3:     return count + 1"
    assert tools.search_code(root, "count + 1", _API) == ""
    assert not tools.search_code(root, ".*", _MODEL)
    with pytest.raises(ToolError, match="invalid_arguments"):
        tools.search_code(root, "")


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
