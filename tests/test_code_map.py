"""只使用虚构项目和模型，验证梳理结果的角色分发、隔离和过期。"""

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from workbench.agents import Role
from workbench.context.code_map import CodeMap, prepare_code_map
from workbench.context.source_context import build_source_context
from workbench.retrieval.project_ranking import retrieval_session
from workbench.tools import retrieval_scope

_PATH = "workbench/context/cards.py"
_SHOP = "workbench/context/shop.py"
_TASK = "定位 charge 函数"
_PROMPT = f"{_TASK}，修改 {_PATH}。不得改其他源码。"


@contextmanager
def _evaluation(root: Path) -> Iterator[dict[str, str]]:
    sources = {
        _PATH: 'def charge():\n    secret = "not_for_survey"\n    return 1',
        _SHOP: "from .cards import charge\ndef buy(): charge()\ndef sell(): charge()",
        "tests/test_shop.py": (
            "from workbench.context.cards import charge\ndef test_buy(): charge()"
        ),
    }
    with (
        retrieval_session(_PROMPT, "static"),
        retrieval_scope.public_task_scope(root, _PROMPT, _TASK, (_PATH,)),
        patch.object(retrieval_scope, "_catalog", return_value=list(sources)),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch.object(retrieval_scope, "log_event"),
    ):
        yield sources


def test_standard_map_keeps_original_role_schema_and_budget() -> None:
    schema = CodeMap.model_json_schema()
    assert "description" not in schema
    for field in schema["properties"].values():
        assert (field["minItems"], field["maxItems"]) == (1, 3)
        assert field["items"] == {"type": "integer"}


def test_code_map_is_role_scoped_and_only_reuses_current_files(tmp_path: Path) -> None:
    def respond(prompt: str) -> str:
        assert "not_for_survey" not in prompt and "不得改其他源码" not in prompt
        assert "def charge()" in prompt and "def sell()" in prompt
        ids = {name: int(i) for i, name in re.findall(r"(\d+) \w+ [^\s:]+:(\w+) L", prompt)}
        return json.dumps(
            dict(
                planning=[ids["sell"]],
                development=[ids["buy"]],
                testing=[ids["test_buy"]],
                review=[ids["sell"]],
            )
        )

    invoke = Mock(side_effect=respond)
    with _evaluation(tmp_path) as sources:
        prepare_code_map(tmp_path, 10000, invoke)
        planning = build_source_context(tmp_path, "document", role=Role.PROJECT_MANAGER)
        dev = build_source_context(tmp_path, "task", role=Role.BACKEND_DEVELOPER)
        assert "def sell()" in planning and "含本角色" in planning
        assert "def buy()" in dev and "def sell()" not in dev
        assert max(len(dev), len(planning)) <= 1800
        with pytest.raises(ValueError):
            prepare_code_map(tmp_path, 10000, invoke)
        sources[_PATH] = "def charge(): return 2"
        test = build_source_context(tmp_path, "test", role=Role.TEST_ENGINEER)
        assert "含本角色" in test and "def test_buy" in test and "return 2" in test
        sources[_SHOP] = sources[_SHOP].replace("sell", "refund")
        review = build_source_context(tmp_path, "review", role=Role.CODE_REVIEWER)
        assert "含本角色" not in review and "sell" not in review
    with _evaluation(tmp_path):
        assert "含本角色" not in build_source_context(
            tmp_path, "document", role=Role.PROJECT_MANAGER
        )
    invoke.assert_called_once()


@pytest.mark.parametrize("ids", [[], [0], [99], [1, 1], [True], ["1"], [1, 2, 3, 4]])
def test_invalid_map_does_not_publish_partial_choices(tmp_path: Path, ids: list[object]) -> None:
    reply = json.dumps(dict(planning=[1], development=[1], testing=[1], review=ids))
    with _evaluation(tmp_path):
        with pytest.raises(ValueError):
            prepare_code_map(tmp_path, 10000, lambda _: reply)
        scope = retrieval_scope._public_task.get()
        assert scope and not scope.priorities
    assert retrieval_scope._public_task.get() is None


def test_no_model_outside_authorized_scope_or_budget(tmp_path: Path) -> None:
    invoke = Mock(side_effect=AssertionError)
    with pytest.raises(ValueError):
        prepare_code_map(tmp_path, 10000, invoke)
    with _evaluation(tmp_path):
        with pytest.raises(ValueError):
            prepare_code_map(tmp_path / "other", 10000, invoke)
        with pytest.raises(ValueError, match="预算"):
            prepare_code_map(tmp_path, 1, invoke)
    invoke.assert_not_called()
