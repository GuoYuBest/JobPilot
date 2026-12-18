"""组合检索仅查看临时仓库中的虚构 Python 文件。"""

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from core.development import source_tools
from core.development.agent_tools import _result
from core.development.symbol_context import search_symbol_context
from core.development.tool_scope import ToolError, read_text, source_scope


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    files = {
        "core/ledger.py": (
            "class Ledger:\n    @staticmethod\n    def debit(n):\n        return -n\n"
            "balance = Ledger.debit(1)\nextra = debit_more()\n"
        ),
        "core/client.py": "from .ledger import Ledger\ncharge = Ledger.debit(2)\n",
        "tests/test_ledger.py": "def test_debit():\n    assert Ledger.debit(3) == -3\n",
        "core/monitor/swe_checks.py": "debit = 'hidden'\n",
        "core/README.md": "debit = 'doc'\n",
        "core/credentials.py": "debit = 'blocked'\n",
        "uv.lock": "debit = 'locked'\n",
    }
    for path, text in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return tmp_path


def test_combined_lookup_uses_one_snapshot_for_each_authorized_source(repo: Path) -> None:
    with (
        source_scope(),
        patch.object(source_tools, "read_text", wraps=read_text) as read,
    ):
        result = search_symbol_context(repo, "debit")
    assert sorted(call.args[1] for call in read.call_args_list) == [
        "core/client.py",
        "core/ledger.py",
        "tests/test_ledger.py",
    ]
    assert "core/ledger.py:Ledger.debit L2-4" in result
    assert "2:     @staticmethod" in result and "4:         return -n" in result
    assert result.count("def debit(") == 1
    assert "core/client.py:2: charge = Ledger.debit(2)" in result
    assert "core/ledger.py:5: balance = Ledger.debit(1)" in result
    assert "测试线索" in result and "tests/test_ledger.py:2: " in result
    assert "debit_more" not in result and "test_debit()" not in result


def test_lookup_does_not_extend_scope_from_imports_or_unrelated_files(repo: Path) -> None:
    with source_scope():
        result = search_symbol_context(repo, "debit", ["core/client.py", "tests/*.py"])
        assert "core/ledger.py" not in result and "tests/test_ledger.py" in result
        assert search_symbol_context(repo, "unused") == ""
        assert search_symbol_context(repo, "debit", "missing.py") == ""
        for path in ("../outside", "uv.lock", r".\uv.lock", "core/monitor/swe_checks.py"):
            with pytest.raises(ToolError):
                search_symbol_context(repo, "debit", ["core", path])
        for term in ("", "debit(", "debit\n", "Ledger.debit", "class", "x" * 513):
            with pytest.raises(ToolError, match="invalid_arguments"):
                search_symbol_context(repo, term)


def test_lookup_keeps_each_group_and_truncates_at_line_boundaries(repo: Path) -> None:
    (repo / "core/ledger.py").write_text(
        "def debit():\n    password = 'fictional'\n    # long" + "x" * 6000 + "\n    return 0\n",
        encoding="utf-8",
    )
    with source_scope():
        text = search_symbol_context(repo, "debit")
    assert len(text) <= 4000 and "long" not in text
    assert "core/client.py" in text and "tests/test_ledger.py" in text
    items = _result(text)["contentItems"]
    assert isinstance(items, list)
    data = json.loads(items[0]["text"])
    assert data["truncated"] and "fictional" not in data["text"]


def test_lookup_respects_scan_and_parse_failures(repo: Path) -> None:
    with source_scope():
        with (
            patch.object(source_tools, "_MAX_FILES", 1),
            pytest.raises(ToolError, match="scan_limit"),
        ):
            search_symbol_context(repo, "debit")
        (repo / "core/ledger.py").write_text("def debit(", encoding="utf-8")
        with pytest.raises(ToolError, match="parse_failed"):
            search_symbol_context(repo, "debit")
