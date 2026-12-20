"""普通工作台的默认选材。使用虚构源码和本机模型替身，不启动 CLI。"""

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from backend.config import GemmaStages
from workbench.agents import Role
from workbench.context.source_context import build_source_context
from workbench.models.material_selection import use_gemma_material
from workbench.retrieval.project_ranking import _scope, retrieval_session
from workbench.tools import retrieval_scope
from workbench.workflow.intent.task_state import (
    MonitoringInterruptedError,
    TaskCancelledError,
    UnconfirmedResultError,
)

_TASK = "定位 charge 函数"
_FILE = "workbench/context/cards.py"
_SHOP = "workbench/context/shop.py"
_TEST = "tests/test_cards.py"
_DEV = Role.BACKEND_DEVELOPER
_INPUT = (_SHOP + ":sell@999", _TEST + ":test_card@90", _FILE + ":other")
_CHOICES = '{"planning":[2],"development":[4],"testing":[3],"review":[]}'


def _only(keys: str) -> GemmaStages:
    return GemmaStages.all_disabled().model_copy(update=dict.fromkeys(keys, True))


@pytest.fixture
def sources() -> dict[str, str]:
    return {
        _FILE: (
            "def adjust(): return 2\ndef other(): return 5\n"
            'def charge():\n    """private detail"""\n    return adjust()\n'
        ),
        _SHOP: "from .cards import charge\ndef sell(): return charge()",
        _TEST: "from workbench.context.cards import charge\ndef test_card(): assert charge() == 2",
    }


@pytest.fixture
def gemma(sources: dict[str, str]) -> Iterator[Mock]:
    with (
        patch.object(retrieval_scope, "load_sources", side_effect=lambda root: sources.copy()),
        patch("workbench.context.role_evidence.is_request_tracked", return_value=True),
        patch("workbench.context.role_evidence.check_cancellation"),
        patch("workbench.models.query_features._invoke_gemma", return_value=_CHOICES) as model,
        retrieval_session(_TASK, "gemma_code"),
        use_gemma_material(True),
    ):
        yield model


def test_restricted_scope_never_builds_role_cards(tmp_path: Path, gemma: Mock) -> None:
    with (
        retrieval_session("定位 charge 函数，禁止读取源码", "gemma_code"),
        patch.object(retrieval_scope, "load_sources") as load,
    ):
        text = build_source_context(tmp_path, "task", role=_DEV, locations=_INPUT)
    assert "def charge" not in text
    load.assert_not_called()
    gemma.assert_not_called()


@pytest.mark.parametrize("keys", ["", "a", "b", "ab", "ghi"])
def test_keyword_and_definition_switches(
    keys: str, tmp_path: Path, sources: dict[str, str], gemma: Mock
) -> None:
    sources[_FILE] = 'def charge():\n    """扣款登记"""\n    return 1'
    sources["workbench/context/ledger.py"] = 'def refund():\n    """扣款登记撤销"""\n    pass'
    stages = _only(keys)
    with (
        retrieval_session("定位扣款登记的实现", "gemma_code", stages),
        use_gemma_material(True, stages),
        patch("workbench.models.gemma.extract_features", return_value=("charge",)) as terms,
        patch("workbench.models.gemma.select_candidates", return_value=(1,)) as select,
    ):
        text = build_source_context(tmp_path, "task", role=_DEV)
    assert "charge" in text
    assert terms.call_count == int(stages.a) and select.call_count == int(stages.b)
    gemma.assert_not_called()


@pytest.mark.parametrize("keys", ["d", "e", "f", "de", "ef", "df", "def", "g", ""])
def test_independent_role_and_handoff_choices(
    keys: str, tmp_path: Path, gemma: Mock, sources: dict[str, str]
) -> None:
    # 无断言的用例不会被静态选材作为第四项附加，确保单开 F 也有真实缺口。
    sources[_TEST] = "from workbench.context.cards import charge\ndef test_card(): charge()"
    stages = _only(keys)
    prompts: list[str] = []

    def answer(prompt: object, text: str, *args: object) -> str:
        data = json.loads(text)
        if "provided" in data:
            prompts.append("roles")
            return '{"planning":[],"development":[2],"testing":[],"review":[]}'
        is_shared = "关联目标" in text
        prompts.append("related" if is_shared else "handoff")
        return "[1]"

    gemma.side_effect = answer
    with retrieval_session(_TASK, "gemma_code", stages), use_gemma_material(True, stages):
        text = build_source_context(tmp_path, "task", role=_DEV, locations=(_TEST + ":test_card",))
    expected = ["roles"] if stages.e else ["related"] if stages.d else []
    if stages.f:
        expected.append("handoff")
    assert prompts == expected
    assert "def charge(" in text
    if stages.f:
        assert "def test_card(" in text


@pytest.mark.parametrize("keys", ["d", "df"])
def test_default_role_order_keeps_selected_dependency(
    keys: str, tmp_path: Path, gemma: Mock
) -> None:
    stages = _only(keys)
    gemma.side_effect = ["[]", "[1]"] if stages.f else ["[3]"]
    locations = (_FILE + ":adjust",) if stages.f else ()
    with retrieval_session(_TASK, "gemma_code", stages), use_gemma_material(True, stages):
        text = build_source_context(tmp_path, "test", role=Role.TEST_ENGINEER, locations=locations)
    assert gemma.call_count == 1 + int(stages.f)
    assert "def adjust(" in text and "def charge(" in text


def test_role_only_uses_static_associations(
    tmp_path: Path, gemma: Mock, sources: dict[str, str]
) -> None:
    sources[_SHOP] += "\ndef extra(): return charge()"
    gemma.return_value = '{"planning":[],"development":[2],"testing":[],"review":[]}'
    for keys in ("e", "de"):
        stages = _only(keys)
        with retrieval_session(_TASK, "gemma_code", stages), use_gemma_material(True, stages):
            text = build_source_context(tmp_path, "task", role=_DEV)
        assert "def sell(" in text
        assert (":extra " in gemma.call_args.args[1]) == stages.d


def test_role_choices_are_used_once_across_roles(tmp_path: Path, gemma: Mock) -> None:
    for phase, role, expected in (
        ("document", Role.PROJECT_MANAGER, "sell"),
        ("task", _DEV, "adjust"),
        ("task", Role.FRONTEND_DEVELOPER, "adjust"),
        ("test", Role.TEST_ENGINEER, "test_card"),
        ("review", Role.CODE_REVIEWER, ""),
    ):
        text = build_source_context(tmp_path, phase, role=role)
        assert "def charge(" in text and "按角色选材" in text and len(text) <= 1800
        for name in ("sell", "test_card", "adjust"):
            assert (f"def {name}(" in text) == (name == expected)
    assert gemma.call_count == 1
    data = json.loads(gemma.call_args.args[1])
    assert [row["relation"] for row in data["candidates"]] == ["caller", "test_case", "dependency"]
    assert "引用" in data["provided"][0]["symbol"]
    assert "private detail" not in str(data) and "return" not in str(data)
    ranking = _scope.get()
    assert ranking and "private detail" not in repr(ranking.role_selection)


@pytest.mark.parametrize("frontend", [True, False])
def test_handoff_only_keeps_static_coordinates_and_extra_case(
    tmp_path: Path, gemma: Mock, sources: dict[str, str], frontend: bool
) -> None:
    if frontend:
        path = "workbench/monitor/frontend/src/bill.ts"
        sources.clear()
        sources[path] = (
            "export function charge() { return 1 }\nexport function checkout() { return charge() }"
        )
        location, expected = path + ":checkout", ":checkout L2-2"
    else:
        location, expected = _TEST + ":test_card", "def test_card("
    gemma.return_value = "[]"
    stages = _only("f")
    with retrieval_session(_TASK, "gemma_code", stages), use_gemma_material(True, stages):
        text = build_source_context(tmp_path, "task", role=_DEV, locations=(location,))
    assert expected in text
    gemma.assert_not_called()


def test_typescript_only_sends_verified_coordinates(
    tmp_path: Path, gemma: Mock, sources: dict[str, str]
) -> None:
    sources.clear()
    sources["workbench/monitor/frontend/src/bill.ts"] = (
        "export function charge() { return `private text` }\n"
        "export function checkout() { return charge() }\n"
    )
    gemma.return_value = '{"planning":[],"development":[2],"testing":[],"review":[]}'
    text = build_source_context(tmp_path, "task", role=Role.FRONTEND_DEVELOPER)
    assert gemma.call_count == 1 and "按角色选材" in text
    assert ":charge L1-1" in text and ":checkout L2-2" in text
    assert "private text" not in str(gemma.call_args) + text
    assert "return charge" not in text


@pytest.mark.parametrize("answer", ["[]", "[2]"])
def test_handoff_is_limited_to_visible_gaps(tmp_path: Path, gemma: Mock, answer: str) -> None:
    gemma.side_effect = [_CHOICES, answer]
    build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
    for _ in range(2):
        text = build_source_context(tmp_path, "task", role=_DEV, locations=_INPUT)
        assert "def sell(" not in text and "other" not in text and "999" not in text
        assert ("def test_card(" in text) == (answer == "[2]")
        assert "def adjust(" in text
    assert gemma.call_count == 2
    rows = json.loads(gemma.call_args.args[1])["candidates"]
    assert len(rows) == 2 and ":test_card " in rows[1]["symbol"]


def test_changed_source_discards_cached_handoff(
    tmp_path: Path, gemma: Mock, sources: dict[str, str]
) -> None:
    build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)

    def change(*args: object) -> str:
        sources[_SHOP] = "\n" + sources[_SHOP]
        return "[1]"

    gemma.side_effect = change
    text = build_source_context(tmp_path, "task", role=_DEV, locations=_INPUT)
    assert "def sell(" not in text and "未能核实" in text
    gemma.side_effect = None
    text = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
    assert "sell L3-3" in text and gemma.call_count == 3


@pytest.mark.parametrize(
    "error", [TaskCancelledError, MonitoringInterruptedError, UnconfirmedResultError]
)
def test_stop_signals_are_not_static_fallback(
    tmp_path: Path, gemma: Mock, error: type[Exception]
) -> None:
    with (
        patch("workbench.context.role_evidence.check_cancellation", side_effect=[None, error()]),
        pytest.raises(error),
    ):
        build_source_context(tmp_path, "task", role=_DEV, locations=_INPUT)
    assert gemma.call_count == 1


def test_invalid_choices_fall_back_once_and_disable_skips(tmp_path: Path, gemma: Mock) -> None:
    gemma.return_value = _CHOICES.replace("[4]", "[99]")
    for _ in range(2):
        text = build_source_context(tmp_path, "task", role=_DEV)
        assert "def charge(" in text and "按角色选材" not in text
    with retrieval_session(_TASK, "static"):
        assert "def charge(" in build_source_context(tmp_path, "task", role=_DEV)
    with retrieval_session(_TASK, "gemma_code"), use_gemma_material(False):
        assert "def charge(" in build_source_context(tmp_path, "task", role=_DEV)
    assert gemma.call_count == 1
