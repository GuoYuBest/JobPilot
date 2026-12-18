"""口语需求先形成文档，再拆分并按依赖、优先级调度。"""

import json

import pytest
from pydantic import ValidationError

from workbench.workflow.intent import RequirementDocument, TaskBreakdown
from workbench.workflow.intent.execution_report import DevelopmentHandoff, ExecutionReport
from workbench.workflow.intent.plan_execution import _execution_document
from workbench.workflow.intent.work_plan import RequirementAnalysis

_TASK: dict[str, object] = {
    "title": "检查演示页面",
    "role": "test_engineer",
    "priority": "P1",
    "dependsOn": [],
    "acceptance": "列出越界修改",
}

_HANDOFF = {
    "change": "增加筛选",
    "verification": "边界检查通过",
    "passed": True,
    "root_cause": None,
}
_LOCATION = {"path": "src/query/list.py", "symbol": "Query.find", "line": 1, "interface": None}


def test_handoff_locations_are_required_in_cli_schema_and_optional_in_old_snapshots() -> None:
    schema = ExecutionReport.model_json_schema(mode="serialization")
    for item in (schema, *schema["$defs"].values()):
        assert item["additionalProperties"] is False
        assert set(item["required"]) == set(item["properties"])
    locations = schema["$defs"]["DevelopmentHandoff"]["properties"]["locations"]
    assert locations["maxItems"] == 3 and "default" not in locations
    assert locations["items"] == {"$ref": "#/$defs/CodeLocation"}
    assert set(schema["$defs"]["CodeLocation"]["required"]) == {
        "path",
        "symbol",
        "line",
        "interface",
    }
    previous = DevelopmentHandoff.model_validate_json(json.dumps(_HANDOFF))
    assert previous.locations == ()
    hints = [
        _LOCATION,
        dict(path="ui/list-view.tsx", symbol="ListView", line=None, interface="筛选值可为空"),
        dict(path="a" * 160, symbol="_" * 96, line=100, interface="甲" * 160),
    ]
    current = DevelopmentHandoff.model_validate_json(json.dumps({**_HANDOFF, "locations": hints}))
    assert current.model_dump(mode="json")["locations"] == hints
    assert current.model_dump(exclude={"locations"}) == previous.model_dump(exclude={"locations"})
    assert DevelopmentHandoff.model_validate_json(current.model_dump_json()) == current


@pytest.mark.parametrize(
    "change",
    [
        *(
            {"path": path}
            for path in (
                "",
                "/src/a",
                "C:/a",
                "C:a",
                r"src\a",
                "//host/a",
                "src/../a",
                "./a",
                ".env",
                "src/.git/a",
                "src//a",
                "src/",
                "src/a.",
                "src/nul.txt",
                "a:stream",
                "a\n",
                "-flag",
                "a;run",
                "a" * 161,
            )
        ),
        *({"symbol": symbol} for symbol in ("", "A..b", "A()", "a\tb", "a" * 97)),
        *({"line": line} for line in (0, -1, True, 1.0, "1")),
        *(
            {"interface": text}
            for text in (
                "",
                " ",
                "todo",
                "a\nb",
                "\ta",
                "a\x00",
                "a\u2028b",
                "a\u202e",
                "甲" * 161,
            )
        ),
        {"execute": True},
    ],
)
def test_handoff_rejects_unsafe_or_invalid_locations(change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        DevelopmentHandoff.model_validate_json(
            json.dumps({**_HANDOFF, "locations": [{**_LOCATION, **change}]})
        )


def test_handoff_rejects_missing_location_fields_and_excess_entries() -> None:
    for invalid in (
        None,
        [_LOCATION] * 4,
        *([{k: v for k, v in _LOCATION.items() if k != name}] for name in _LOCATION),
    ):
        with pytest.raises(ValidationError):
            DevelopmentHandoff.model_validate_json(json.dumps({**_HANDOFF, "locations": invalid}))


def _document(**changes: object) -> str:
    return json.dumps(
        {
            "verdict": "ready",
            "goal": "演示页面增加筛选",
            "scope": "保留原列表",
            "acceptance": "清空条件还原",
            "questions": "",
            "reverse": "当前需逐项查找",
            "counterexample": "匹配为空",
            "conflict": "不可修改存储",
            "feasibility": "已有演示数据",
            **changes,
        }
    )


@pytest.mark.parametrize(
    "suffix",
    [
        "现有文字中提到 实现|src/filter.py|Filter",
        "实现|../escape.py|Filter",
        "实现|src/filter.py|Filter|0",
        "实现|src/filter.py|Filter|5|extra",
        "用例|tests/test_filter.py|test();",
        "执行|src/filter.py|Filter",
        "调用|src/filter.py|Filter|+5",
    ],
)
def test_invalid_location_stays_in_reference_text(suffix: str) -> None:
    doc = RequirementDocument.model_validate_json(_document(feasibility="已查证\n" + suffix))
    assert _execution_document(doc, {}) == doc.model_dump(exclude={"questions", "verdict"})


def test_plan_location_deduplication_keeps_caller_and_other_paths() -> None:
    text = "不修改存储\n实现|a.py|find|14\n实现|a.py|find|14\n调用|b.py|find"
    doc = RequirementDocument.model_validate_json(_document(feasibility=text))
    data = _execution_document(doc, {})
    assert data["feasibility"] == "不修改存储"
    assert data["locations"] == [
        {"kind": "实现", "item": "a.py:find@14"},
        {"kind": "调用", "item": "b.py:find"},
    ]
    assert doc.feasibility == text


def test_priority_evaluated_after_each_dependency_and_identity_preserved() -> None:
    tasks: list[dict[str, object]] = [
        {**_TASK, "priority": "P0", "dependsOn": [2, 3]},
        {**_TASK, "priority": "P2"},
        _TASK,
        _TASK,
        {**_TASK, "priority": "P2"},
    ]
    tasks = [{**row, "title": f"检查第{i}个页面"} for i, row in enumerate(tasks, 1)]
    plan = TaskBreakdown.model_validate_json(json.dumps({"tasks": tasks}))
    assert plan.task_order == (3, 4, 2, 1, 5)
    assert plan.model_dump(mode="json", by_alias=True)["tasks"] == tasks


def test_document_precedes_plan_and_retains_constraints() -> None:
    document = RequirementDocument.model_validate_json(_document())
    assert document.conflict == "不可修改存储"
    assert RequirementDocument.model_validate_json(
        _document(verdict="clarify", goal="", questions="哪个页面？")
    ).questions
    with pytest.raises(ValidationError):
        RequirementDocument.model_validate_json(_document()[:-1])
    with pytest.raises(ValidationError):
        TaskBreakdown.model_validate_json(json.dumps({"tasks": [_TASK]})[:-1])


@pytest.mark.parametrize(
    "changes",
    [
        {"execute": True},
        {"confirmed": True},
        {"status": "completed"},
        {"original": "覆盖"},
        {"questions": "哪个页面？"},
        {"reverse": "  "},
        {"goal": None},
        {"scope": "x" * 1024 + "不能写入"},
        {"feasibility": ""},
        {"acceptance": "todo"},
        {"verdict": "blocked"},
        {"verdict": "clarify"},
        {"tasks": [_TASK]},
    ],
)
def test_rejects_invalid_document(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        RequirementDocument.model_validate_json(_document(**changes))


_NORMAL = {"kind": "normal", "when": "排除乙", "expected": "只保留甲"}
_BOUNDARY = {"kind": "boundary", "when": "不得排除乙", "expected": "甲乙均保留"}


def test_analysis_schema_requires_every_field_and_rejects_unknown_keys() -> None:
    schema = RequirementAnalysis.model_json_schema(mode="serialization")
    for item in (schema, *schema["$defs"].values()):
        assert item["additionalProperties"] is False
        assert set(item["properties"]) == set(item["required"])
    assert schema["properties"]["acceptance"]["type"] == "array"
    assert RequirementDocument.model_json_schema()["properties"]["acceptance"]["type"] == "string"


@pytest.mark.parametrize(
    "suggestion",
    [
        {"role": "test_engineer", "priority": "P1"},
        {"role": "backend_developer", "priority": "P3"},
        {"role": "frontend_developer", "priority": "P0", "execute": True},
    ],
)
def test_single_delivery_rejects_invalid_scope(suggestion: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        RequirementAnalysis.model_validate_json(
            _document(acceptance=[_NORMAL, _BOUNDARY], single_delivery=suggestion)
        )


def test_new_analysis_retains_equivalent_cases_and_opposite_intent() -> None:
    cases = [_NORMAL, {**_NORMAL, "when": "乙不应被加入"}, _BOUNDARY]
    request = _document(
        goal="按需选取章节",
        scope="保留明确要求的章节",
        acceptance=cases,
        counterexample="不得排除乙与排除乙的预期相反",
    )
    document = RequirementAnalysis.model_validate_json(request).to_document()
    assert document.acceptance == (
        "1. [正常] 排除乙 → 只保留甲\n"
        "2. [正常] 乙不应被加入 → 只保留甲\n"
        "3. [边界] 不得排除乙 → 甲乙均保留"
    )
    assert document.counterexample == "不得排除乙与排除乙的预期相反"
    assert RequirementDocument.model_validate_json(document.model_dump_json()) == document
    # 旧任务仍可恢复，但新分析不能绕过案例校验。
    assert RequirementDocument.model_validate_json(_document()).acceptance == "清空条件还原"
    with pytest.raises(ValidationError):
        RequirementAnalysis.model_validate_json(_document())


@pytest.mark.parametrize(
    "cases",
    [
        [],
        [_NORMAL],
        [_BOUNDARY],
        [_NORMAL, {**_BOUNDARY, "when": " 排除乙 "}],
        [_NORMAL, {**_BOUNDARY, "expected": "待补充"}],
        [_NORMAL, {**_BOUNDARY, "when": " "}],
        [_NORMAL, {**_BOUNDARY, "kind": "review"}],
        [_NORMAL, {**_BOUNDARY, "execute": True}],
        [_NORMAL, {"kind": "failure", "when": "private-case"}],
    ],
)
def test_rejects_incomplete_or_unsafe_cases(cases: object) -> None:
    with pytest.raises(ValidationError) as exc:
        RequirementAnalysis.model_validate_json(_document(acceptance=cases))
    assert "private-case" not in str(exc.value)


def test_analysis_limits_include_labels_and_do_not_truncate() -> None:
    def build_document(padding: int) -> RequirementDocument:
        failure = {"kind": "failure", "when": "不可读", "expected": "报告失败" + "甲" * padding}
        data = _document(acceptance=[_NORMAL, failure])
        return RequirementAnalysis.model_validate_json(data).to_document()

    remaining = 1024 - len(build_document(0).acceptance)
    assert len(build_document(remaining).acceptance) == 1024
    with pytest.raises(ValidationError):
        build_document(remaining + 1)


@pytest.mark.parametrize("verdict", ["clarify", "blocked"])
def test_incomplete_analysis_can_ask_before_defining_cases(verdict: str) -> None:
    data = _document(verdict=verdict, questions="哪个页面？", acceptance=[], goal="")
    document = RequirementAnalysis.model_validate_json(data).to_document()
    assert document.verdict == verdict and document.questions == "哪个页面？"
    assert not document.acceptance
    with pytest.raises(ValidationError):
        RequirementAnalysis.model_validate_json(
            _document(verdict=verdict, acceptance=[])
        ).to_document()


@pytest.mark.parametrize(
    "changes",
    [
        {"role": "unknown"},
        {"priority": "P3"},
        {"title": " "},
        {"acceptance": ""},
        {"request_id": "fake"},
        {"execute": True},
        {"id": 2},
        {"dependsOn": [0]},
        {"dependsOn": [1]},
        {"dependsOn": [3]},
        {"dependsOn": [2, 2]},
        {"dependsOn": ["2"]},
        {"dependsOn": [False]},
        {"dependsOn": [2.0]},
    ],
)
def test_rejects_invalid_task(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        TaskBreakdown.model_validate_json(
            json.dumps({"tasks": [{**_TASK, **changes}, {**_TASK, "title": "另一项"}]})
        )


@pytest.mark.parametrize(
    "tasks",
    [
        [],
        [_TASK, _TASK],
        [{**_TASK, "title": str(i)} for i in range(17)],
        [{**_TASK, "dependsOn": [2]}, {**_TASK, "title": "另一项", "dependsOn": [1]}],
    ],
)
def test_rejects_empty_duplicate_oversized_or_cyclic_plan(tasks: object) -> None:
    with pytest.raises(ValidationError):
        TaskBreakdown.model_validate_json(json.dumps({"tasks": tasks}))
