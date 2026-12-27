"""口语需求先形成文档，再拆分并按依赖、优先级调度。"""

import json

import pytest
from dispatch_cases import make_dispatch
from pydantic import ValidationError

from workbench.agents import Role
from workbench.agents.role_agents import _evidence_fields, _location_items
from workbench.workflow.intent import RequirementDocument, TaskBreakdown
from workbench.workflow.intent.execution_report import DevelopmentHandoff, ExecutionReport
from workbench.workflow.intent.handoff import (
    _add_development_context,
    _add_locations,
    _execution_document,
)
from workbench.workflow.intent.legacy_plan_rules import REQUIREMENT_RULES
from workbench.workflow.intent.role_inputs import IndependentTestInput, ReviewInput, prepare_input
from workbench.workflow.intent.task_state import TaskState
from workbench.workflow.intent.work_plan import (
    DailyRequirementAnalysis,
    RequirementAnalysis,
    ReviewReport,
)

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
    "locations": [],
}
_LOCATION = {"path": "src/query/list.py", "symbol": "Query.find", "line": 1, "interface": None}


def test_handoff_locations_are_required_and_may_be_empty() -> None:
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
        "end_line",
        "interface",
    }
    empty = DevelopmentHandoff.model_validate_json(json.dumps(_HANDOFF))
    assert empty.locations == ()
    with pytest.raises(ValidationError, match="locations"):
        DevelopmentHandoff.model_validate_json(empty.model_dump_json(exclude={"locations"}))
    hints = [
        _LOCATION,
        dict(path="ui/list-view.tsx", symbol="ListView", line=None, interface="筛选值可为空"),
        dict(path="a" * 160, symbol="_" * 96, line=100, interface="甲" * 160),
    ]
    current = DevelopmentHandoff.model_validate_json(json.dumps({**_HANDOFF, "locations": hints}))
    assert current.model_dump(mode="json")["locations"] == hints
    assert current.model_dump(exclude={"locations"}) == empty.model_dump(exclude={"locations"})
    assert DevelopmentHandoff.model_validate_json(current.model_dump_json()) == current


def test_calls_reference_the_current_handoff_and_preserve_old_snapshots() -> None:
    old = DevelopmentHandoff.model_validate_json(json.dumps(_HANDOFF))
    assert old.calls == () and "calls" not in old.model_dump()
    caller = {**_LOCATION, "symbol": "load", "line": 6, "end_line": 12}
    call = {"caller": 2, "callee": 1, "line": 12}
    data = {**_HANDOFF, "locations": [_LOCATION, caller], "calls": [call]}
    note = DevelopmentHandoff.model_validate_json(json.dumps(data))
    assert note.model_dump(mode="json") == data
    for bad in (
        {"caller": 0},
        {"caller": 3},
        {"callee": True},
        {"callee": 3},
        {"line": "8"},
        {"line": 5},
        {"line": 13},
        {"path": "other.py"},
    ):
        with pytest.raises(ValidationError):
            DevelopmentHandoff.model_validate_json(json.dumps({**data, "calls": [{**call, **bad}]}))
    for calls in ([call, call], [{**call, "line": n} for n in range(6, 10)]):
        with pytest.raises(ValidationError):
            DevelopmentHandoff.model_validate_json(json.dumps({**data, "calls": calls}))


@pytest.mark.parametrize("field", ["reuse_review", "handoff"])
def test_blocked_report_requires_explicit_null_fields(field: str) -> None:
    data = {"status": "blocked", "message": "缺少页面", "reuse_review": None, "handoff": None}
    report = ExecutionReport.model_validate_json(json.dumps(data))
    assert report.reuse_review is None and report.handoff is None
    with pytest.raises(ValidationError, match=field):
        ExecutionReport.model_validate_json(report.model_dump_json(exclude={field}))


def test_completed_review_requires_explicit_defect_list() -> None:
    data = {"status": "completed", "message": "审查通过", "defects": []}
    report = ReviewReport.model_validate_json(json.dumps(data))
    assert report.defects == ()
    with pytest.raises(ValidationError, match="defects"):
        ReviewReport.model_validate_json(report.model_dump_json(exclude={"defects"}))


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
    "conflict",
    [
        "无",
        "无冲突。",
        "本次宿主仅授权需求分析。",
        "用户要求实际修改并验证，但本次宿主仅授权需求分析。"
        "需求可定稿，本轮未修改文件、未运行测试，也未交付补丁。",
    ],
)
def test_execution_omits_only_planning_status_and_exact_repeat(conflict: str) -> None:
    doc = RequirementDocument.model_validate_json(
        _document(conflict=conflict, reverse="保留原列表")
    )
    original = doc.model_dump()
    data, _ = _execution_document(doc, {})
    assert set(data) == {"goal", "scope", "acceptance", "counterexample", "feasibility"}
    assert all(data[key] == original[key] for key in data)
    assert doc.model_dump() == original


@pytest.mark.parametrize(
    "conflict",
    ["无冲突。不可修改存储", "本次宿主仅授权需求分析。用户要求先暂停。", "本轮用户仅授权需求分析"],
)
def test_execution_keeps_restrictions_even_with_locations(conflict: str) -> None:
    doc = RequirementDocument.model_validate_json(
        _document(conflict=conflict, reverse="保留原列表。", feasibility="限制\n实现|a.py|find|14")
    )
    data, _ = _execution_document(doc, {})
    assert data["conflict"] == conflict and data["reverse"] == doc.reverse
    assert data["feasibility"] == "限制" and data["locations"]


_READ_ONLY_PROGRESS = "本轮仅完成只读需求核实，未生成补丁或运行测试。"
_PLANNING_TAIL = "当前工作区状态无改动。" + _READ_ONLY_PROGRESS


@pytest.mark.parametrize("tail", [_READ_ONLY_PROGRESS, _PLANNING_TAIL])
@pytest.mark.parametrize("body", ["", "复用 Query.find。规范见 README.md#筛选。"])
def test_only_execution_projects_planning_tail_without_locations(body: str, tail: str) -> None:
    source = json.loads(_document(feasibility=body + tail))
    roles = (Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER)
    state = {
        "dispatch_runs": [],
        "decision": {
            "intent": "execution",
            "summary": "增加筛选",
            "targets": [{"role": "backend_developer", "capability": "backend", "optional": False}],
            "question": None,
        },
        "document": source,
    }
    planning = TaskState.model_validate_json(json.dumps(state))
    draft = prepare_input(planning, Role.PROJECT_MANAGER, "breakdown", roles, frozenset())
    assert draft and draft["document"] == source
    state["breakdown"] = {
        "tasks": [{**_TASK, "role": "backend_developer"}, {**_TASK, "dependsOn": [1]}],
        "dispatch": make_dispatch(1, 2, 0),
    }
    execution = TaskState.model_validate_json(json.dumps(state))
    original = execution.model_dump_json()
    task = prepare_input(execution, roles[0], "task", roles, frozenset())
    assert task and isinstance(task["document"], dict)
    assert task["document"]["feasibility"] == body
    assert task["document"]["conflict"] == source["conflict"]
    assert execution.model_dump_json() == original


@pytest.mark.parametrize("is_structured", [True, False])
def test_planning_tail_preserves_selected_location_numbers(is_structured: bool) -> None:
    body = "已核实调用。"
    text = body + _PLANNING_TAIL
    locations = [
        {**_LOCATION, "kind": "实现"},
        {**_LOCATION, "kind": "调用", "path": "b.py", "symbol": "find", "line": 8},
    ]
    if not is_structured:
        text += "\r\n实现|src/query/list.py|Query.find|1\r\n调用|b.py|find|8"
        locations = []
    doc = RequirementDocument.model_validate_json(_document(feasibility=text, locations=locations))
    data, _ = _execution_document(doc, {}, (2,))
    assert data["feasibility"] == body
    assert data["locations"] == [{"kind": "调用", "item": "b.py:find@8"}]
    assert doc.feasibility == text


@pytest.mark.parametrize(
    "text",
    [
        "已核实。当前工作区状态无改动。",
        "用户要求：" + _PLANNING_TAIL,
        "风险取决于" + _PLANNING_TAIL,
        "原文为“" + _PLANNING_TAIL + "”",
        "保留限制，" + _READ_ONLY_PROGRESS,
        "已核实。" + _PLANNING_TAIL + "需先取得写入权限。",
        "已核实。" + _READ_ONLY_PROGRESS[:-1] + "，禁止写入。",
        "已核实。" + _PLANNING_TAIL + "\n实现|a.py|f|9-4\n调用|b.py|find|8",
        "已核实。\n实现|a.py|f|9-4\n继续核查。" + _PLANNING_TAIL,
    ],
)
def test_execution_preserves_ambiguous_progress_and_invalid_locations(text: str) -> None:
    doc = RequirementDocument.model_validate_json(_document(feasibility=text))
    data, _ = _execution_document(doc, {})
    assert data == doc.model_dump(exclude={"questions", "verdict"})


def test_feasibility_prompt_excludes_planning_progress() -> None:
    field = REQUIREMENT_RULES.split("feasibility")[1].split("locations")[0]
    assert "不写规划阶段的工作区状态、补丁或测试进度" in field


def test_only_current_evidence_selects_reading_hints() -> None:
    material: dict[str, object] = {
        "document": {"feasibility": "calls verification head_hunks", "locations": []},
        "repair_history": [{"calls": [1]}],
        "dependencies": [{"changed_paths": ("a.py",), "verification": "自检通过"}],
    }
    assert _evidence_fields(material) == {"changed_paths"}
    assert _evidence_fields(None) == set()


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"frontend_passed": False},
        {"frontend_passed": None},
        {"frontend_passed": 1},
        {"verified_targets": ("tests/test_search.py",)},
        {"tests_passed": 1},
        {"tests_passed": 1, "frontend_passed": True},
        {"tests_passed": 1, "verified_targets": ()},
    ],
)
def test_review_rejects_incomplete_tool_evidence(invalid: dict[str, object]) -> None:
    document, _ = _execution_document(RequirementDocument.model_validate_json(_document()), {})
    with pytest.raises(ValidationError) as error:
        ReviewInput.model_validate(
            {
                "document": document,
                "development": [
                    {
                        "id": 1,
                        "title": "筛选",
                        "acceptance_ref": "document.acceptance",
                        "role": Role.FRONTEND_DEVELOPER,
                    }
                ],
                "verification": [{"id": 2, **invalid}],
            }
        )
    assert all(item["loc"][0] == "verification" for item in error.value.errors())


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
    data, kinds = _execution_document(doc, {})
    assert data == doc.model_dump(exclude={"questions", "verdict"}) and not kinds


def test_plan_location_deduplication_keeps_caller_and_other_paths() -> None:
    text = "不修改存储\n实现|a.py|find|14\n实现|a.py|find|14\n调用|b.py|find"
    doc = RequirementDocument.model_validate_json(_document(feasibility=text))
    data, kinds = _execution_document(doc, {})
    assert not kinds
    assert data["feasibility"] == "不修改存储"
    assert data["locations"] == [
        {"kind": "实现", "item": "a.py:find@14"},
        {"kind": "调用", "item": "b.py:find"},
    ]
    assert doc.feasibility == text


def test_independent_checks_keep_complementary_hints_and_remap_only_local_calls() -> None:
    impl = {**_LOCATION, "line": 22, "interface": "最新接口"}
    caller = {**_LOCATION, "path": "src/api.py", "symbol": "search", "line": 5}
    doc = RequirementDocument.model_validate_json(
        _document(
            locations=[
                {**_LOCATION, "kind": "实现", "interface": "旧接口"},
                {**caller, "kind": "调用"},
                {**_LOCATION, "kind": "用例", "path": "tests/cart.py", "symbol": "test_search"},
            ]
        )
    )
    note = DevelopmentHandoff.model_validate_json(
        json.dumps(
            {
                **_HANDOFF,
                "locations": [impl, impl, caller],
                "calls": [
                    {"caller": 3, "callee": 1, "line": 9},
                    {"caller": 3, "callee": 2, "line": 9},
                    {"caller": 3, "callee": 2, "line": 10},
                ],
            }
        )
    )
    document, kinds = _execution_document(doc, {1: note})
    dev: dict[str, object] = {
        "id": 1,
        "title": "筛选",
        "role": Role.BACKEND_DEVELOPER,
        "acceptance": "返回匹配项",
    }
    _add_locations(dev, note, TaskState(dispatch_runs=()), 1, kinds)
    material: dict[str, object] = {"document": document, "development": [dev]}
    ReviewInput.model_validate(material)
    IndependentTestInput.model_validate(
        {
            **material,
            "id": 2,
            "task": {**_TASK, "role": Role.TEST_ENGINEER, "dependsOn": (1,)},
        }
    )
    assert _evidence_fields(material) == {"locations", "calls", "conflict"}
    assert _location_items(material) == (
        "tests/cart.py:test_search@1",
        "src/query/list.py:Query.find@22",
        "src/api.py:search@5",
    )
    assert dev["locations"] == [
        {"kind": "实现", "item": "src/query/list.py:Query.find@22", "interface": "最新接口"},
        {"kind": "调用", "item": "src/api.py:search@5"},
    ]
    assert dev["calls"] == tuple({"caller": 2, "callee": 1, "line": n} for n in (9, 10))
    assert len(note.locations) == len(note.calls) == 3 and note.calls[0].caller == 3
    assert not _execution_document(doc, {1: note}, (3,))[1]


def test_ambiguous_plan_kind_does_not_merge_different_callers() -> None:
    doc = RequirementDocument.model_validate_json(
        _document(locations=[{**_LOCATION, "kind": kind} for kind in ("实现", "调用")])
    )
    note = DevelopmentHandoff.model_validate_json(
        json.dumps({**_HANDOFF, "locations": [_LOCATION, {**_LOCATION, "line": 12}]})
    )
    _, kinds = _execution_document(doc, {1: note})
    assert not kinds
    detail: dict[str, object] = {}
    _add_locations(detail, note, TaskState(dispatch_runs=()), 1, kinds)
    assert detail["locations"] == [
        {"item": "src/query/list.py:Query.find@1"},
        {"item": "src/query/list.py:Query.find@12"},
    ]


def test_dependency_references_only_reuse_visible_identical_long_fields() -> None:
    backend = {**_TASK, "role": "backend_developer"}
    tasks = [
        *({**backend, "title": title} for title in ("索引", "查询", "统计", "导出")),
        {**backend, "title": "汇总", "dependsOn": [2, 3, 4]},
        {**_TASK, "dependsOn": [1, 2, 3, 4, 5]},
    ]
    plan = TaskBreakdown.model_validate_json(
        json.dumps(
            dict(tasks=tasks, dispatch=make_dispatch(1, 2, 3, 4, 5, 6, 0, strategy="serial"))
        )
    )
    change = "只返回本次用户选中且未删除的记录，保留原分页顺序"
    checked = (
        "已验证空列表、跨页选择、重复项目和损坏记录的错误处理。"
        "导出与分页列表保持一致，未选中和已删除记录均未写入结果。"
    )
    original = DevelopmentHandoff.model_validate_json(
        json.dumps({**_HANDOFF, "change": change, "verification": checked})
    )
    location = DevelopmentHandoff.model_validate_json(
        json.dumps({**original.model_dump(), "locations": [_LOCATION]})
    )
    other = original.model_copy(update={"change": change + "，排除空项"})
    material: dict[str, object] = {}
    state = TaskState(dispatch_runs=())
    latest = {1: original, 2: original, 3: location, 4: other}
    _add_development_context(material, state, plan, 5, latest)
    sources = material["dependencies"]
    assert sources == [
        dict(id=2, change=change, verification=checked),
        dict(
            id=3,
            change_ref="T2.change",
            verification_ref="T2.verification",
            locations=[{"item": "src/query/list.py:Query.find@1"}],
        ),
        dict(id=4, change=other.change, verification_ref="T2.verification"),
    ]
    # 只使用接收方实际可见的原文字段重建，禁止从其他交接或引用链取值。
    assert isinstance(sources, list)
    visible = {f"T{row['id']}.{key}": value for row in sources for key, value in row.items()}
    expanded = [
        {k.removesuffix("_ref"): visible[v] if k.endswith("_ref") else v for k, v in row.items()}
        for row in sources
    ]
    for row in expanded:
        note = latest[row["id"]]
        assert (row["change"], row["verification"]) == (note.change, note.verification)
    assert len(json.dumps(sources, ensure_ascii=False)) < len(
        json.dumps(expanded, ensure_ascii=False)
    )
    assert location.verification == checked
    short = original.model_copy(update={"change": "短", "verification": "通过"})
    _add_development_context(material, state, plan, 5, {3: short, 4: short})
    assert material["dependencies"] == [
        dict(id=i, change="短", verification="通过") for i in (3, 4)
    ]


def _test_plan(tasks: list[dict[str, object]]) -> str:
    count = len(tasks)
    dispatch = make_dispatch(*range(1, count + 1), strategy="single" if count == 1 else "serial")
    return json.dumps({"tasks": tasks, "dispatch": dispatch})


def test_priority_evaluated_after_each_dependency_and_identity_preserved() -> None:
    tasks: list[dict[str, object]] = [
        {**_TASK, "priority": "P0", "dependsOn": [2, 3]},
        {**_TASK, "priority": "P2"},
        _TASK,
        _TASK,
        {**_TASK, "priority": "P2"},
    ]
    tasks = [{**row, "title": f"检查第{i}个页面"} for i, row in enumerate(tasks, 1)]
    plan = TaskBreakdown.model_validate_json(_test_plan(tasks))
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
        TaskBreakdown.model_validate_json(_test_plan([_TASK])[:-1])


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


def _analysis(*, acceptance: object, single_delivery: object = None, **fields: object) -> str:
    return _document(acceptance=acceptance, single_delivery=single_delivery, **fields)


def test_missing_locations_cannot_bypass_new_plan_coverage() -> None:
    document = RequirementAnalysis.model_validate_json(
        _analysis(acceptance=[_NORMAL, _BOUNDARY])
    ).to_document()
    assert document.case_ids == (1, 2)
    with pytest.raises(ValueError, match="验收案例"):
        TaskBreakdown.model_validate_json(_test_plan([_TASK])).check_coverage(document)


def test_structured_locations_and_case_boundaries_survive_round_trip() -> None:
    location = dict(_LOCATION, end_line=12, kind="实现")
    cases = [dict(_NORMAL, when="甲 → 乙", expected="保留甲\n2. [失败] 乙 → 丙"), _BOUNDARY]
    source = _analysis(acceptance=cases, locations=[location], feasibility="已核实接口")
    document = RequirementAnalysis.model_validate_json(source).to_document()
    text, hints = document.location_hints()
    assert text == "已核实接口" and len(hints) == 1
    assert hints[0].model_dump() == location
    assert document.case_ids == (1, 2) and [item.model_dump() for item in document.cases] == cases
    assert RequirementDocument.model_validate_json(document.model_dump_json()) == document
    with pytest.raises(ValidationError, match="编号"):
        RequirementDocument.model_validate({**document.model_dump(), "acceptance": "其他验收"})


def test_legacy_hint_ranges_keep_original_numbers_and_do_not_rewrite_snapshots() -> None:
    text = "已有接口\r\n实现|src/q.py|f|10-17\r\n调用|b.py|find|8\r\n用例|tests/t.py|test_f"
    original = _document(feasibility=text)
    document = RequirementDocument.model_validate_json(original)
    body, hints = document.location_hints()
    assert body == "已有接口"
    assert [(item.kind, item.line, item.end_line) for item in hints] == [
        ("实现", 10, 17),
        ("调用", 8, None),
        ("用例", None, None),
    ]
    assert document.model_dump() == json.loads(original)
    assert not document.case_ids


@pytest.mark.parametrize("bad", ["9-4", "0-1", "1-", "5|extra", "+8", "7-0", "1-2-3"])
def test_bad_legacy_range_never_renumbers_later_hints(bad: str) -> None:
    text = f"已有接口\n实现|q.py|f|{bad}\n调用|b.py|find|8"
    document = RequirementDocument.model_validate_json(_document(feasibility=text))
    assert document.location_hints() == (text, ())


@pytest.mark.parametrize(
    "change",
    [
        {"end_line": 0},
        {"end_line": False},
        {"line": 8, "end_line": 7},
        {"line": None, "end_line": 8},
        {"path": "../escape.py"},
        {"kind": "执行"},
    ],
)
def test_invalid_structured_location_cannot_shift_numbering(change: dict[str, object]) -> None:
    good = dict(_LOCATION, kind="调用", end_line=None)
    with pytest.raises(ValidationError):
        RequirementAnalysis.model_validate_json(
            _analysis(acceptance=[_NORMAL, _BOUNDARY], locations=[{**good, **change}, good])
        )


def test_single_delivery_uses_every_case_for_both_roles() -> None:
    suggestion = {"dispatch": make_dispatch(1, 2, 0), "role": "backend_developer", "priority": "P1"}
    analysis = RequirementAnalysis.model_validate_json(
        _analysis(acceptance=[_NORMAL, _BOUNDARY], single_delivery=suggestion, locations=[])
    )
    # 经过本机适配器的 JSON 回传后，明确的空定位不能使新文档退回旧计划。
    analysis = RequirementAnalysis.model_validate_json(analysis.model_dump_json())
    document = analysis.to_document()
    assert analysis.single_delivery
    plan = TaskBreakdown.from_single_delivery(
        document, analysis.single_delivery, (Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER)
    )
    assert plan and all(task.case_ids == (1, 2) for task in plan.tasks)
    plan.check_coverage(document)


def test_assignment_cannot_exceed_document_location_count() -> None:
    assignment = make_dispatch(1, 2, 0, select_locations=True)
    tasks = [
        dict(_TASK, role="backend_developer", case_ids=[1, 2]),
        dict(_TASK, dependsOn=[1], case_ids=[1, 2]),
    ]
    plan = TaskBreakdown.model_validate_json(json.dumps({"dispatch": assignment, "tasks": tasks}))
    positions = [dict(_LOCATION, kind="实现"), dict(_LOCATION, kind="调用", symbol="load")]
    for count in (0, 1, 2):
        document = RequirementAnalysis.model_validate_json(
            _analysis(acceptance=[_NORMAL, _BOUNDARY], locations=positions[:count])
        ).to_document()
        if count == 2:
            plan.check_coverage(document)
        else:
            with pytest.raises(ValueError, match="定位编号"):
                plan.check_coverage(document)


def _case_plan(development: list[int], tests: list[int]) -> TaskBreakdown:
    tasks = [
        dict(_TASK, role="backend_developer", case_ids=[1]),
        dict(_TASK, role="frontend_developer", case_ids=development),
        dict(_TASK, dependsOn=[1, 2], case_ids=tests),
    ]
    dispatch = make_dispatch(1, 2, 3, 0, strategy="serial")
    return TaskBreakdown.model_validate_json(json.dumps({"dispatch": dispatch, "tasks": tasks}))


def test_case_coverage_checked_for_each_stage_and_each_repair() -> None:
    document = RequirementAnalysis.model_validate_json(
        _analysis(acceptance=[_NORMAL, _BOUNDARY], locations=[])
    ).to_document()
    plan = _case_plan([1, 2], [2, 1])
    plan.check_coverage(document)
    for partial in (_case_plan([1], [1, 2]), _case_plan([2], [1]), _case_plan([2, 3], [1, 2])):
        with pytest.raises(ValueError, match="覆盖"):
            partial.check_coverage(document)
    legacy = TaskBreakdown.model_validate_json(_test_plan([_TASK]))
    legacy.check_coverage(RequirementDocument.model_validate_json(_document()))
    with pytest.raises(ValueError, match="缺少"):
        legacy.check_coverage(document)
    TaskBreakdown.model_validate_json(_test_plan([dict(_TASK, case_ids=[1, 2])])).check_coverage(
        document
    )
    defect = dict(
        task_id=2, problem="边界不符", evidence="运行失败", case_ids=[2], locations=[_LOCATION]
    )
    report = ReviewReport.model_validate_json(
        json.dumps(dict(status="defects", message="修复边界", defects=[defect]))
    )
    assert report.repair_ids(plan) == (2,)
    assert report.model_dump(mode="json")["defects"] == [defect]
    with pytest.raises(ValueError, match="案例"):
        report.repair_ids(_case_plan([1], [1, 2]))
    old = dict(
        status="defects",
        message="修复边界",
        defects=[dict(task_id=2, problem="边界不符", evidence="运行失败")],
    )
    legacy_report = ReviewReport.model_validate_json(json.dumps(old))
    assert legacy_report.model_dump(mode="json") == old and legacy_report.repair_ids(plan) == (2,)


@pytest.mark.parametrize("invalid", [[1, 1], [0], [False], ["1"], [1.0]])
def test_case_ids_are_unique_positive_integers(invalid: list[object]) -> None:
    with pytest.raises(ValidationError):
        TaskBreakdown.model_validate_json(_test_plan([dict(_TASK, case_ids=invalid)]))
    defect = dict(task_id=1, problem="越界", evidence="断言失败", case_ids=invalid)
    with pytest.raises(ValidationError):
        ReviewReport.model_validate_json(
            json.dumps(dict(status="defects", message="错误", defects=[defect]))
        )


def test_analysis_schema_requires_every_field_and_rejects_unknown_keys() -> None:
    schema = RequirementAnalysis.model_json_schema(mode="serialization")
    for item in (schema, *schema["$defs"].values()):
        assert item["additionalProperties"] is False
        assert set(item["properties"]) == set(item["required"])
        assert all("default" not in field for field in item["properties"].values())
    assert schema["properties"]["locations"]["maxItems"] == 3
    assert schema["$defs"]["PlanLocation"]["properties"]["end_line"]["anyOf"] == [
        {"minimum": 1, "type": "integer"},
        {"type": "null"},
    ]
    assert schema["properties"]["acceptance"]["type"] == "array"
    assert "verification_phase" not in schema["$defs"]["AcceptanceCase"]["properties"]
    daily_schema = DailyRequirementAnalysis.model_json_schema(mode="serialization")
    assert "verification_phase" in daily_schema["$defs"]["_DailyAcceptanceCase"]["required"]
    assert RequirementDocument.model_json_schema()["properties"]["acceptance"]["type"] == "string"
    with pytest.raises(ValidationError, match="single_delivery"):
        RequirementAnalysis.model_validate_json(_document(acceptance=[_NORMAL, _BOUNDARY]))


def test_default_analysis_retains_preflight_for_unexpected_host_delivery_marker() -> None:
    payload = json.loads(_document())
    payload["single_delivery"] = None
    payload["acceptance"] = [
        _NORMAL,
        {**_BOUNDARY, "requires_preflight": True, "verification_phase": "host_delivery"},
    ]
    analysis = RequirementAnalysis.model_validate_json(json.dumps(payload))
    legacy = analysis.to_document()
    corrected = analysis.to_document(allow_host_delivery=True)
    assert legacy.preflight_cases == {2}
    assert not legacy.host_delivery_cases
    assert not corrected.preflight_cases and corrected.host_delivery_cases == (2,)
    assert legacy.acceptance == corrected.acceptance
    assert analysis.acceptance[1].requires_preflight is True


@pytest.mark.parametrize("fields", [{}, {"dispatch": None}, {"dispatch": {}}])
def test_dispatch_is_mandatory_for_full_and_single_plans(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="dispatch"):
        TaskBreakdown.model_validate_json(json.dumps({"tasks": [_TASK], **fields}))
    suggestion = {"role": "backend_developer", "priority": "P1", **fields}
    with pytest.raises(ValidationError, match=r"single_delivery\.dispatch"):
        RequirementAnalysis.model_validate_json(
            _analysis(acceptance=[_NORMAL, _BOUNDARY], single_delivery=suggestion)
        )


def test_independent_test_must_depend_on_every_development_task() -> None:
    tasks = [
        {**_TASK, "role": "backend_developer", "title": "增加筛选接口"},
        {**_TASK, "role": "frontend_developer", "title": "接入筛选接口"},
        {**_TASK, "dependsOn": [1]},
    ]
    plan = {"tasks": tasks, "dispatch": make_dispatch(1, 2, 3, 0, strategy="serial")}
    with pytest.raises(ValidationError, match="依赖全部开发项"):
        TaskBreakdown.model_validate_json(json.dumps(plan))
    tasks[2]["dependsOn"] = [1, 2]
    assert TaskBreakdown.model_validate_json(json.dumps(plan)).test_ids == (3,)


@pytest.mark.parametrize(
    ("suggestion", "field"),
    [
        ({"role": "test_engineer", "priority": "P1"}, "role"),
        ({"role": "backend_developer", "priority": "P3"}, "priority"),
        ({"role": "frontend_developer", "priority": "P0", "execute": True}, "execute"),
    ],
)
def test_single_delivery_rejects_invalid_scope(suggestion: dict[str, object], field: str) -> None:
    with pytest.raises(ValidationError) as exc:
        RequirementAnalysis.model_validate_json(
            _analysis(
                acceptance=[_NORMAL, _BOUNDARY],
                single_delivery={**suggestion, "dispatch": make_dispatch(1, 2, 0)},
            )
        )
    assert [error["loc"] for error in exc.value.errors()] == [("single_delivery", field)]


def test_analysis_retains_equivalent_cases_and_opposite_intent() -> None:
    cases = [_NORMAL, {**_NORMAL, "when": "乙不应被加入"}, _BOUNDARY]
    request = _analysis(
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
    with pytest.raises(ValidationError, match="acceptance"):
        RequirementAnalysis.model_validate_json(_analysis(acceptance=document.acceptance))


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
        RequirementAnalysis.model_validate_json(_analysis(acceptance=cases))
    assert "private-case" not in str(exc.value)


def test_analysis_limits_include_labels_and_do_not_truncate() -> None:
    def build_document(padding: int) -> RequirementDocument:
        failure = {"kind": "failure", "when": "不可读", "expected": "报告失败" + "甲" * padding}
        data = _analysis(acceptance=[_NORMAL, failure])
        return RequirementAnalysis.model_validate_json(data).to_document()

    remaining = 1024 - len(build_document(0).acceptance)
    assert len(build_document(remaining).acceptance) == 1024
    with pytest.raises(ValidationError):
        build_document(remaining + 1)


@pytest.mark.parametrize("verdict", ["clarify", "blocked"])
def test_incomplete_analysis_can_ask_before_defining_cases(verdict: str) -> None:
    data = _analysis(verdict=verdict, questions="哪个页面？", acceptance=[], goal="")
    document = RequirementAnalysis.model_validate_json(data).to_document()
    assert document.verdict == verdict and document.questions == "哪个页面？"
    assert not document.acceptance
    with pytest.raises(ValidationError):
        RequirementAnalysis.model_validate_json(
            _analysis(verdict=verdict, acceptance=[])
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
    with pytest.raises(ValidationError) as exc:
        TaskBreakdown.model_validate_json(
            _test_plan([{**_TASK, **changes}, {**_TASK, "title": "另一项"}])
        )
    assert all(not error["loc"] or error["loc"][:2] == ("tasks", 0) for error in exc.value.errors())


@pytest.mark.parametrize(
    ("tasks", "error"),
    [
        ([], "too_short"),
        ([_TASK, _TASK], "不能重名"),
        ([{**_TASK, "title": str(i)} for i in range(17)], "too_long"),
        (
            [{**_TASK, "dependsOn": [2]}, {**_TASK, "title": "另一项", "dependsOn": [1]}],
            "循环依赖",
        ),
    ],
)
def test_rejects_empty_duplicate_oversized_or_cyclic_plan(
    tasks: list[dict[str, object]], error: str
) -> None:
    with pytest.raises(ValidationError, match=error) as exc:
        TaskBreakdown.model_validate_json(_test_plan(tasks))
    assert any(issue["loc"] in ((), ("tasks",)) for issue in exc.value.errors())
