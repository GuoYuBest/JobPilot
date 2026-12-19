"""当前请求内的预读片段只能来自经核验的源码候选。"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.agents import Role
from workbench.context.source_context import build_source_context
from workbench.retrieval.code_index import parse_symbols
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
        select.assert_not_called()
    assert not build_source_context(repo, "review")


def test_edit_restriction_does_not_prevent_authorized_read(repo: Path) -> None:
    bounds = "不得改其他测试、配置或源码。不要启动服务、访问工作区外的文件。"
    with retrieval_session(_QUERY + bounds, "static"):
        assert code_guidance(repo, "task")
        assert "return adjust(value)" in build_source_context(repo, "task")


@pytest.mark.parametrize(
    ("phase", "role", "complete"),
    [
        ("document", Role.PROJECT_MANAGER, True),
        ("task", Role.BACKEND_DEVELOPER, True),
        ("repair", Role.FRONTEND_DEVELOPER, True),
        ("test", Role.TEST_ENGINEER, False),
        ("review", Role.CODE_REVIEWER, False),
        ("task", None, False),
    ],
)
def test_safe_blank_lines_keep_coordinates_only_for_planning_and_development(
    repo: Path, phase: str, role: Role | None, complete: bool
) -> None:
    (repo / _PATH).write_text(
        "def calculate_total(value):\n    value += 1\n\n    \n    return value\n", encoding="utf8"
    )
    with retrieval_session(_QUERY, "static"):
        assert code_guidance(repo, phase)
        text = build_source_context(
            repo, phase, role=role, locations=(f"{_PATH}:calculate_total@99",)
        )
    assert "5:     return value" in text
    assert ("3: \n4:     \n5:" in text) == complete
    assert ("省略 L3-4" in text) != complete
    assert ("read_batch" in text) != complete


@pytest.mark.parametrize("line", ["# private", "s = 'private'", "n = 12345678", "api_key = value"])
def test_blank_lines_cannot_make_filtered_excerpts_complete(repo: Path, line: str) -> None:
    (repo / _PATH).write_text(
        f"def calculate_total(value):\n\n    {line}\n    return value\n", encoding="utf8"
    )
    with retrieval_session(_QUERY, "static"):
        assert code_guidance(repo, "task")
        text = build_source_context(
            repo, "task", role=Role.BACKEND_DEVELOPER, locations=(f"{_PATH}:calculate_total",)
        )
    assert line not in text and "省略 L2-3" in text and "read_batch读1" in text


@pytest.mark.parametrize("strict", [True, False])
def test_hidden_strict_literal_keeps_line_gap_and_read_plan(repo: Path, strict: bool) -> None:
    source = repo / _PATH
    source.write_text(
        "\n" * 20 + "class _Record(BaseModel):\n    model_config = ConfigDict(\n"
        f'        strict={strict}, extra="forbid", str_strip_whitespace=True  # private\n'
        "    )\n\nclass Invoice(_Record):\n    amount: int\n",
        encoding="utf8",
    )
    with retrieval_session(f"修改 {_PATH} 中的 Invoice 类", "static"):

        def snapshot(limit: int = 1800) -> str:
            assert code_guidance(repo, "task")
            return build_source_context(
                repo,
                "task",
                role=Role.BACKEND_DEVELOPER,
                locations=(f"{_PATH}:_Record",),
                limit=limit,
            )

        text = snapshot()
        hint = f"静态声明 L23 model_config.strict={strict}"
        assert text.count(hint) == 1
        assert "… 省略 L23-23\n24:     )" in text and "read_batch读1" in text
        assert "forbid" not in text and "private" not in text and "str_strip" not in text
        assert len(text) <= 1800
        # 余额能容纳原片段与预留补查额度，但不足以追加线索。
        budget = 480
        limited = snapshot(budget)
        assert len(limited) <= budget and hint not in limited and "read_batch读1" in limited
        assert "… 省略 L23-23\n24:     )" in limited
        assert code_guidance(repo, "task")
        source.write_text("class Invoice: pass\n", encoding="utf8")
        assert hint not in build_source_context(repo, "task", role=Role.BACKEND_DEVELOPER)


@pytest.mark.parametrize(
    "statement",
    [
        "model_config = ConfigDict(strict=1)",
        "model_config = ConfigDict(strict=setting)",
        "model_config = ConfigDict(strict=False, frozen=flag)",
        "model_config = ConfigDict(strict=True, **other)",
        "model_config = ConfigDict(other, strict=True)",
        "model_config = ConfigDict(strict=True, strict=False)",
        "model_config = ConfigDict(strict=True)\n    model_config = other",
        "model_config = ConfigDict(strict=True)\n    if flag: model_config = other",
        "if flag: model_config = ConfigDict(strict=True)",
        "def configure(): model_config = ConfigDict(strict=True)",
        "model_config = other.ConfigDict(strict=True)",
        "model_config = ConfigDict(strict=True, api_key=0)",
        "message = 'model_config = ConfigDict(strict=True)'",
    ],
)
def test_unconfirmed_config_does_not_produce_hint(repo: Path, statement: str) -> None:
    (repo / _PATH).write_text(f"class Invoice:\n    {statement}  # private\n", encoding="utf8")
    with retrieval_session(f"修改 {_PATH} 中的 Invoice 类", "static"):
        assert code_guidance(repo, "task")
        text = build_source_context(repo, "task", role=Role.BACKEND_DEVELOPER)
    assert "class Invoice" in text and "静态声明" not in text and "private" not in text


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


def test_review_reserves_space_for_changed_line_before_neighbors(repo: Path) -> None:
    source = repo / _PATH
    head = "def calculate_total(value):\n" + "    value += 1\n" * 80
    source.write_text(head + "    return value\n", encoding="utf8")
    with retrieval_session(_QUERY, "static"):
        assert code_guidance(repo, "task")
        build_source_context(repo, "task", role=Role.BACKEND_DEVELOPER)
        changed = "    return " + " + ".join(["value"] * 66)
        source.write_text(head + changed + "\n", encoding="utf8")
        assert code_guidance(repo, "review")
        text = build_source_context(
            repo, "review", role=Role.CODE_REVIEWER, locations=(f"{_PATH}:calculate_total@1",)
        )
        assert f"82: {changed}" in text and len(text) <= 1800
        assert "1优先L79-82" in text


def test_plan_uses_coverage_and_never_opens_handoff_paths(repo: Path) -> None:
    locations = (f"{_PATH}:adjust@42", f"{_PATH}:calculate_total", "frontend/page.ts:render")
    with retrieval_session(_QUERY, "static"):
        assert code_guidance(repo, "task")
        coverage: list[tuple[str, int, int, str]] = []
        text = build_source_context(repo, "task", locations=locations, coverage=coverage)
        assert "inspect_code读2，非Python无行号3" in text and "frontend" not in text
        assert any(key == f"{_PATH}:adjust" and state == "full" for key, _, _, state in coverage)
        assert all(key in text for key, *_ in coverage)
    with patch("workbench.context.source_context.require_source", side_effect=AssertionError):
        hint = build_source_context(repo, "review", locations=locations)
        assert "inspect_code读1,2" in hint and _PATH not in hint


def test_review_prioritizes_change_constructor_and_deserialization(repo: Path) -> None:
    model = repo / _PATH
    source = (
        "from pydantic import BaseModel\n"
        "class Item(BaseModel):\n    price: int\n"
        "class Invoice(BaseModel):\n    items: list[Item]\n"
        "def calculate_total(items): return sum(row.price for row in items)\n"
    )
    model.write_text(source, encoding="utf8")
    path = "workbench/monitor/backend/store.py"
    padding = "    prepare()\n" * 80
    (repo / path).write_text(
        "from .invoice import Invoice as Bill\n"
        "def issue(items) -> Bill:\n" + padding + "    return Bill(items=items)\n"
        "def load(data) -> Bill:\n" + padding + "    return Bill.from_row(data)\n",
        encoding="utf8",
    )
    subprocess.run(["git", "add", path], cwd=repo, check=True)
    with retrieval_session(f"修改 {_PATH} 中的 Invoice 类", "static"):
        assert code_guidance(repo, "task")
        build_source_context(repo, "task", role=Role.BACKEND_DEVELOPER)
        model.write_text(
            source.replace("def calculate", "    version: int = 1\ndef calculate"), encoding="utf8"
        )
        for locations in (
            (f"{_PATH}:Invoice", f"{path}:load@2", "tests/test_cache.py:test_load"),
            (),
        ):
            assert code_guidance(repo, "review")
            text = build_source_context(
                repo, "review", role=Role.CODE_REVIEWER, locations=locations
            )
            assert len(text) <= 1800 and "6:     version: int = 1" in text
            assert (
                "83:     return Bill(items=items)" in text
                and "165:     return Bill.from_row(data)" in text
            )
            assert "def calculate_total" not in text and "class Item" not in text
            if locations:
                assert "2优先L162-165" in text


def test_member_focus_requires_bound_owner_and_preserves_call_classification() -> None:
    symbols = parse_symbols(
        _PATH,
        "class Invoice: pass\n"
        "def save(item: Invoice): return item.serialize()\n"
        "def load(data): return Invoice.from_row(data)\n"
        "def rebound(item: Invoice):\n    item = replace()\n    return item.serialize()\n"
        "def annotate(item: Invoice): return item\n"
        "def both(data):\n    Invoice.from_row(data)\n    return Invoice()\n",
    )
    target = f"{_PATH}:Invoice"
    for name, line in (("save", 2), ("load", 3), ("rebound", None), ("annotate", None)):
        symbol = symbols[f"{_PATH}:{name}"]
        assert symbol.call_line(target) == line and target not in symbol.calls
    assert symbols[f"{_PATH}:both"].call_line(target) == 10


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
