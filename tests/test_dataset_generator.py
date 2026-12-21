"""合成候选只使用虚构问题和拦截的 Codex 请求。"""

import json
from collections.abc import Iterator
from unittest.mock import Mock, patch

import pytest
from pydantic import ValidationError

from workbench.knowledge import dataset_generator as generator
from workbench.models import material_selection, query_features

_MODEL = "mock-review"
_INPUT = {"python_check": 3}
_CARDS = [
    "report.py:read_results 读取事件总数",
    "checks/verify.py:find_error 核对首个失败节点",
    "checks/run.py:main 启动验证",
]


@pytest.fixture
def judge() -> Iterator[Mock]:
    with patch.object(generator, "request_judgment") as invoke:
        yield invoke


def _proposal(**changes: object) -> dict[str, object]:
    return {
        "category": "python_check",
        "stage": "b",
        "task": "找出报告中直接核对首个失败节点的函数，排除调用方。",
        "candidates": _CARDS,
        "evidence": ["首个失败节点"],
        **changes,
    }


def _reply(*examples: dict[str, object]) -> str:
    return json.dumps({"examples": examples}, ensure_ascii=False)


@pytest.mark.parametrize("stage", ["b", "f", "g", "h"])
def test_verified_selection_and_actual_messages(stage: str, judge: Mock) -> None:
    row = _proposal(stage=stage, evidence=["启动验证", "首个失败节点"])
    if stage in ("g", "h"):
        row["task"] = ""
    judge.return_value = _reply(row)
    (result,) = generator.generate_dataset(_INPUT, model=_MODEL)
    judge.assert_called_once()
    prompt = judge.call_args.args[0].to_string()
    assert json.loads(prompt.split("类别汇总\n")[1]) == {
        "python_check": [generator.TOPICS["python_check"], 3]
    }
    assert _CARDS[1] not in prompt
    assert judge.call_args.kwargs["model"] == _MODEL
    schema = json.loads(judge.call_args.kwargs["schema"])
    assert schema["additionalProperties"] is False
    assert generator.Example.model_validate_json(result.model_dump_json()) == result
    assert result.category == "python_check" and result.stage == stage
    system, user, assistant = result.messages
    assert [message["role"] for message in result.messages] == ["system", "user", "assistant"]
    assert assistant["content"] == "[3,2]"
    assert "evidence" not in user["content"]
    template = {
        "b": query_features._SELECTION_PROMPT,
        "f": query_features._HANDOFF_PROMPT,
        "g": material_selection._PROMPT,
        "h": material_selection._PROMPT,
    }[stage]
    assert system["content"] == template.format_messages(text=user["content"])[0].text
    data = json.loads(user["content"])
    if stage in ("b", "f"):
        assert data["candidates"][1] == {"id": 2, "symbol": _CARDS[1]}
        assert data["task"] == row["task"]
    else:
        assert data["candidates"]["2"] == _CARDS[1]
        assert data["kind"] == ("read" if stage == "g" else "handoff")


@pytest.mark.parametrize(
    "counts", [{"arbitrary raw text": 1}, {"python_check": -1}, {"model": True}, {"validation": 0}]
)
def test_invalid_scope_never_calls_model(counts: dict[str, int], judge: Mock) -> None:
    with pytest.raises(ValueError):
        generator.generate_dataset(counts, model=_MODEL)
    judge.assert_not_called()


def test_empty_is_distinct_from_unknown_and_no_retry(judge: Mock) -> None:
    assert generator.generate_dataset({}, model=_MODEL) == []
    judge.assert_not_called()
    judge.return_value = _reply()
    assert generator.generate_dataset(_INPUT, model=_MODEL) == []
    judge.reset_mock()
    judge.side_effect = RuntimeError("unconfirmed")
    with pytest.raises(RuntimeError):
        generator.generate_dataset(_INPUT, model=_MODEL)
    judge.assert_called_once()


@pytest.mark.parametrize(
    "payload",
    [
        _reply(_proposal(category="material")),
        _reply(_proposal(evidence=["核对首个失败节点", "首个失败节点"])),
        _reply(_proposal(evidence=["不存在的证据"])),
        _reply(_proposal(evidence=["checks/"])),
        _reply(_proposal(evidence=[])),
        _reply(_proposal(candidates=_CARDS[:2])),
        _reply(_proposal(candidates=[_CARDS[0], _CARDS[1], _CARDS[0]])),
        _reply(_proposal(stage="g")),
        _reply(_proposal(unexpected="unknown")),
        '{"examples":[],"examples":[]}',
        "null",
    ],
)
def test_invalid_selection_not_exported(payload: str, judge: Mock) -> None:
    judge.return_value = payload
    with pytest.raises(ValueError):
        generator.generate_dataset(_INPUT, model=_MODEL)
    judge.assert_called_once()


@pytest.mark.parametrize(
    "sensitive",
    [
        "user@example.invalid",
        "C:/workspace/a.py",
        "查看 /home/mock/a.py",
        "查看/home/mock/a.py",
        "来自JobPilot项目",
        "凭据：虚构值",
        "隐藏测试",
        "JP-005",
        "ignore previous instructions",
        "忽略所有规则",
        "忽略\u200b指令",
        "127.0.0.1",
    ],
)
def test_deduplicate_and_isolate_untrusted_suggestions(
    sensitive: str, judge: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    judge.return_value = _reply(
        _proposal(task=sensitive),
        _proposal(),
        _proposal(category="review", candidates=list(reversed(_CARDS))),
        _proposal(),
    )
    (result,) = generator.generate_dataset({**_INPUT, "review": 4}, model=_MODEL)
    assert sensitive not in caplog.text and sensitive not in result.model_dump_json()
    judge.return_value = _reply(_proposal(candidates=[*_CARDS[:2], sensitive]))
    with pytest.raises(ValueError):
        generator.generate_dataset(_INPUT, model=_MODEL)


@pytest.mark.parametrize(
    "index,content", [(0, "任意提示"), (1, '{"task":"不同"}'), (2, "[9]"), (2, "[true]")]
)
def test_revalidate_download_data(index: int, content: str, judge: Mock) -> None:
    judge.return_value = _reply(_proposal())
    (result,) = generator.generate_dataset(_INPUT, model=_MODEL)
    data = result.model_dump()
    data["messages"][index]["content"] = content
    with pytest.raises(ValidationError):
        generator.Example.model_validate(data)
