"""当前请求内的预读片段只能来自经核验的源码候选。"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.agents import Role
from workbench.context.source_context import build_source_context
from workbench.retrieval.code_search import code_guidance
from workbench.retrieval.project_ranking import retrieval_session

_PATH = "workbench/monitor/backend/invoice.py"
_QUERY = f"修改 {_PATH} 中的 calculate_total，保留原有校验。"
_CODE = (
    "def adjust(value):\n    return value + 1\n\n"
    "def calculate_total(value):\n"
    "    '''private paragraph\n    private second line'''\n"
    "    # private comment\n"
    "    api_key = value\n"
    "    sample = 'private literal'\n"
    "    return adjust(value)\n"
)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    file = tmp_path / _PATH
    file.parent.mkdir(parents=True)
    file.write_text(_CODE, encoding="utf8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", _PATH], cwd=tmp_path, check=True)
    return tmp_path


def test_snapshot_is_scoped_sanitized_and_refreshed(repo: Path) -> None:
    with (
        retrieval_session(_QUERY, "gemma_code"),
        patch("workbench.retrieval.code_search.select_candidates", return_value=(1,)) as select,
    ):
        assert "return adjust" not in (code_guidance(repo, "task") or "")
        text = build_source_context(repo, "task")
        assert "10:     return adjust(value)" in text and "def adjust(value)" in text
        assert "… 省略 L5-9\n10:     return adjust(value)" in text
        assert "private" not in text and "api_key" not in text
        assert not build_source_context(repo, "task")
        assert code_guidance(repo, "test")
        (repo / _PATH).write_text(_CODE.replace("+ 1", "+ 2"), encoding="utf8")
        assert not build_source_context(repo, "test")
        assert code_guidance(repo, "review")
        refreshed = build_source_context(repo, "review")
        assert "value + 2" in refreshed and "value + 1" not in refreshed
        select.assert_called_once()
        assert "private" not in str(select.call_args)
    assert not build_source_context(repo, "review")


def test_edit_restriction_does_not_prevent_authorized_read(repo: Path) -> None:
    bounds = "不得改其他测试、配置或源码。不要启动服务、访问工作区外的文件。"
    with retrieval_session(_QUERY + bounds, "static"):
        assert code_guidance(repo, "task")
        assert "return adjust(value)" in build_source_context(repo, "task")


def test_shift_only_refreshes_coordinates_without_promoting_related_code(repo: Path) -> None:
    target = "def calculate_total(value): return adjust(value)\n"
    related = "def adjust(value): return value + 1\n"
    source = repo / _PATH
    source.write_text(target + related, encoding="utf8")
    with retrieval_session(_QUERY, "static"):
        assert code_guidance(repo, "task")
        assert "2: def adjust" in build_source_context(repo, "task", role=Role.BACKEND_DEVELOPER)
        source.write_text(target + "\n" + related, encoding="utf8")
        for phase, role in (
            ("test", Role.TEST_ENGINEER),
            ("review", Role.CODE_REVIEWER),
            ("repair", Role.BACKEND_DEVELOPER),
        ):
            assert code_guidance(repo, phase)
            text = build_source_context(repo, phase, role=role)
            assert text.index("1: def calculate_total") < text.index("3: def adjust")
            assert "变动线索" not in text and "较开发前快照" not in text


def test_changed_body_is_visible_across_roles_within_original_budget(repo: Path) -> None:
    source = repo / _PATH
    head = "def calculate_total(value):\n" + "    value += 1\n" * 140
    source.write_text(head + "    return value + 2\n", encoding="utf8")
    with retrieval_session(_QUERY, "static"):
        assert code_guidance(repo, "task")
        assert "变动线索" not in build_source_context(repo, "task")
        source.write_text(head + "    return value + 4\n", encoding="utf8")
        for phase in ("test", "review", "repair"):
            assert code_guidance(repo, phase)
            text = build_source_context(repo, phase, locations=(f"{_PATH}:calculate_total",))
            assert "变动线索 L142" in text and "142:     return value + 4" in text
            assert "1: def calculate_total" in text and "… 省略 L2-138" in text
            assert "read_batch读1" in text and len(text) <= 1800
        source.write_text(head + "    return 'private literal'\n", encoding="utf8")
        assert code_guidance(repo, "review")
        text = build_source_context(repo, "review")
        assert "private" not in text and "省略 L142-142" in text
    with retrieval_session(_QUERY, "static"):
        assert code_guidance(repo, "test")
        assert "变动线索" not in build_source_context(repo, "test")


def test_plan_uses_coverage_and_never_opens_handoff_paths(repo: Path) -> None:
    locations = (f"{_PATH}:adjust@42", f"{_PATH}:calculate_total", "frontend/page.ts:render")
    with retrieval_session(_QUERY, "static"):
        assert code_guidance(repo, "task")
        text = build_source_context(repo, "task", locations=locations)
        assert "inspect_code读2，非Python无行号3" in text and "frontend" not in text
    with patch("workbench.context.source_context.require_source", side_effect=AssertionError):
        hint = build_source_context(repo, "review", locations=locations)
        assert "inspect_code读1,2" in hint and _PATH not in hint


def test_initial_context_reserves_space_for_related_definitions(repo: Path) -> None:
    (repo / _PATH).write_text(
        "def calculate_total(value):\n"
        + "    value += 1\n" * 120
        + "    return adjust(value)\n\n"
        + "def adjust(value):\n"
        + "    value -= 1\n" * 120
        + "    return value\n\n"
        + "def invoice(value):\n    return calculate_total(value)\n",
        encoding="utf8",
    )
    with retrieval_session(_QUERY, "static"):
        assert code_guidance(repo, "task")
        text = build_source_context(repo, "task")
        assert len(text) <= 1800 and "变动线索" not in text
        assert "def calculate_total" in text and "def adjust" in text
        assert "def invoice" in text and "return calculate_total(value)" in text


def test_complete_class_covers_only_unique_methods_from_same_snapshot(repo: Path) -> None:
    source = repo / _PATH
    source.write_text(
        "class Bill:\n    def total(self): return 1\n"
        "    def duplicate(self): return 2\n    def duplicate(self): return 3\n",
        encoding="utf8",
    )
    locations = tuple(f"{_PATH}:Bill.{name}" for name in ("total", "duplicate", "missing"))
    with retrieval_session(f"修改 {_PATH} 中的 Bill 类", "static"):
        assert code_guidance(repo, "test")
        text = build_source_context(repo, "test", locations=locations)
        assert "class Bill" in text and "read_batch读2,3" in text
        source.write_text("class Bill:\n    def total(self): return 'hidden'\n", encoding="utf8")
        assert code_guidance(repo, "review")
        text = build_source_context(repo, "review", locations=locations)
        assert "hidden" not in text and "read_batch读1,2,3" in text


def test_no_cross_phase_or_disallowed_excerpts(repo: Path) -> None:
    for query in (
        _QUERY + "不要展示源码",
        _QUERY + "不要贴源码",
        _QUERY + "禁止输出代码",
        _QUERY + "不得修改或分享源码",
        _QUERY + "不得改动或附上源码",
        _QUERY + "禁止改动其他文件，不要贴代码",
        _QUERY + "请勿附上源代码",
        _QUERY + "Don't include source code",
        _QUERY + "Do not include snippets",
        "仅提供坐标。" + _QUERY,
        f"禁止读取 {_PATH}",
    ):
        with retrieval_session(query, "static"):
            code_guidance(repo, "document")
            assert not build_source_context(repo, "document")
    for limit in (
        "不得修改或读取源码",
        "不得修改或查看源码",
        "不得修改或直接读取该文件",
        "不得修改或 读取该文件",
    ):
        with retrieval_session(_QUERY + limit, "static"):
            assert not code_guidance(repo, "document")
            assert not build_source_context(repo, "document")
    with retrieval_session(_QUERY, "static"):
        assert code_guidance(repo, "task")
        assert not build_source_context(repo, "test")
        assert code_guidance(repo, "review")
        assert not build_source_context(repo.parent, "review")
        assert code_guidance(repo, "review")
        (repo / "link.py").hardlink_to(repo / _PATH)
        assert not build_source_context(repo, "review")


def test_excerpts_obey_tool_scope_and_total_limit(repo: Path) -> None:
    hidden = "workbench/evaluation/swe_checks.py.txt"
    (repo / hidden).parent.mkdir(parents=True)
    (repo / hidden).write_text(_CODE, encoding="utf8")
    subprocess.run(["git", "add", hidden], cwd=repo, check=True)
    with retrieval_session(_QUERY.replace(_PATH, hidden), "static"):
        code_guidance(repo, "review")
        assert not build_source_context(repo, "review")
    with retrieval_session(_QUERY, "static"):
        (repo / _PATH).write_text(_CODE + "    value += 3\n" * 200, encoding="utf8")
        assert code_guidance(repo, "task")
        text = build_source_context(repo, "task")
        assert 0 < len(text) <= 1800
        assert "value += 3" in text
        assert "… 省略 L" in text and "-210" in text.split("… 省略 L")[-1]
        (repo / _PATH).write_text(_CODE + "# -----BEGIN PRIVATE KEY-----\n", encoding="utf8")
        assert code_guidance(repo, "task")
        assert not build_source_context(repo, "task")
