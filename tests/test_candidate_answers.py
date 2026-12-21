"""从实际采集消息验证纠正契约，只模拟模型和底层存储。"""

import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from test_capture_history import _invoke, _read_records, _respond, _seed
from test_capture_history import store as store
from test_capture_material import Records, _answer
from test_capture_material import client as client
from test_capture_material import records as records

from backend.config.settings import GemmaStages
from workbench.capture.candidate_answers import validate_answer
from workbench.capture.candidate_records import Candidate
from workbench.context.context_store import ContextStore
from workbench.models import material_selection, query_features

_TASK = "查找收据来源"


def _candidate(rows: Records) -> Candidate:
    candidate, result = rows[:2]
    assert candidate["decision"] == result["decision"] and result["called"]
    return Candidate(
        "1" * 32,
        candidate["decision"],
        "2" * 32,
        {},
        candidate,
        result,
        [],
        {},
        [],
    )


def _reject(item: Candidate, *answers: str) -> None:
    for answer in answers:
        with pytest.raises(ValueError, match="输出约束") as exc:
            validate_answer(item, answer)
        assert "private" not in str(exc.value)


def test_terms(records: Records, client: Mock) -> None:
    query_features.extract_features(_TASK, for_code=True)
    item = _candidate(records)
    validate_answer(item, '["receipt","来源"]')
    _reject(item, '["git"]', '["receipt","Receipt"]', json.dumps([_TASK]), '["private.txt"]', "[ ]")


@pytest.mark.parametrize("stage", ["b", "c", "d", "f"])
def test_selection(records: Records, client: Mock, stage: str) -> None:
    client.return_value = _answer("[1]")
    with query_features.related_selection() if stage == "d" else nullcontext():
        query_features.select_candidates(
            _TASK, ["alpha", "beta"], for_search=stage == "c", for_handoff=stage == "f"
        )
    item = _candidate(records)
    assert item.candidate["stage"] == stage
    validate_answer(item, "[]")
    validate_answer(item, "[2,1]")
    _reject(item, "  [ 1 ]", "[true]", "[1.0]", "[2,2]", "[3]", "private")
    item.result["schema"]["items"]["maximum"] = 3
    _reject(item, "[2]")


@pytest.mark.parametrize("stage", ["d", "e", "de"])
def test_roles(records: Records, client: Mock, stage: str) -> None:
    client.return_value = _answer('{"planning":[],"testing":[],"development":[],"review":[]}')
    stages = GemmaStages.all_disabled().model_copy(update={s: True for s in stage})
    with material_selection.use_gemma_material(True, stages):
        query_features.select_role_cards(
            _TASK, [("caller", "alpha"), ("definition", "root"), ("test", "beta")]
        )
    item = _candidate(records)
    assert item.candidate["stage"] == stage and item.candidate["provided"] == [2]
    answer = '{"planning":[1],"development":[1],"testing":[3],"review":[]}'
    validate_answer(item, answer)
    _reject(
        item,
        "[1]",
        answer.replace("[1]", "[]").replace("[3]", "[]"),
        answer.replace("[1]", "[1,1]"),
        answer.replace("[3]", "[2]"),
        answer.replace("[3]", "[4]"),
        answer.replace(',"review":[]', ""),
        answer.replace(',"review":[]', ',"review":[],"review":[]'),
    )
    item.candidate["provided"] = [3]
    _reject(item, answer.replace("[3]", "[1]"))


@pytest.mark.parametrize("kind", ["read", "diff", "test", "handoff"])
def test_material(records: Records, client: Mock, kind: material_selection.MaterialKind) -> None:
    material_selection.select_material(kind, ["first", "second"], Mock())
    item = _candidate(records)
    validate_answer(item, "[2]")
    _reject(item, "[0]", "[3]", "[1,1]", "[false]", " [ ] ")


@pytest.mark.parametrize("original", ["[true]", "[1.0]", "[", "", " \n"])
def test_invalid_answer_can_be_corrected_but_missing_cannot(
    records: Records, client: Mock, original: str
) -> None:
    client.return_value = _answer(original)
    with pytest.raises(RuntimeError):
        query_features.select_candidates(_TASK, ["alpha"])
    item = _candidate(records)
    assert item.original == original
    validate_answer(item, "[1]")
    item.result["messages"].pop()
    _reject(item, "[1]")


def test_summary_checks_system_budget_after_xml_escaping(
    store: ContextStore, tmp_path: Path
) -> None:
    _seed(store, text="private-prior 不超过 9999 个估算 Token。")
    with (
        patch.object(httpx.Client, "send", side_effect=_respond),
        patch("workbench.models.codex_model.CodexCall.invoke", return_value="回答"),
    ):
        _invoke(store)
    item = _candidate(_read_records(tmp_path))
    assert item.candidate["stage"] == "i" and item.result["schema"] is None
    validate_answer(item, "甲" * 500)
    _reject(item, "private-summary", " \n ", "&" * 101, "甲" * 501)
    item.result["messages"][0]["content"] = "任意文字，不超过 9999 个估算 Token。"
    _reject(item, "甲")
