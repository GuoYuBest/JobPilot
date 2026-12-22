"""按任务依赖选择可见交接，生成单次角色参考材料。"""

import re

from .execution_report import CodeLocation, DevelopmentHandoff, ExecutionReport
from .task_state import TaskState
from .work_plan import DEVELOPERS, RequirementDocument, TaskBreakdown

type _Kinds = dict[tuple[str, str], str]

# 只认整段纯规划状态。含用户限制、额外条件或未知表述时原样交接。
_PLANNING_STATUS = re.compile(
    r"(?:用户要求实际修改并验证，但)?本次宿主仅授权需求分析"
    r"(?:。(?:需求可定稿，)?本轮未修改文件、未运行测试，也未交付补丁)?。?"
)
_READ_ONLY_PROGRESS = "本轮仅完成只读需求核实，未生成补丁或运行测试。"


def _latest_handoffs(state: TaskState, plan: TaskBreakdown) -> dict[int, DevelopmentHandoff]:
    """按原调度顺序覆盖同一开发项，修复未给定位时也不沿用旧位置。"""
    developers = set(plan.developer_ids)
    latest: dict[int, DevelopmentHandoff] = {}
    for number, report in state.saved_reports():
        if number is None or number not in developers or not isinstance(report, ExecutionReport):
            continue
        if report.status == "completed" and report.handoff and report.handoff.passed:
            latest[number] = report.handoff
        else:
            latest.pop(number, None)
    return latest


def _location_hint(location: CodeLocation) -> dict[str, object]:
    """只交接定位凭据。由接收角色决定是否在本轮工具权限内核对。"""
    item = f"{location.path}:{location.symbol}"
    if location.line is not None:
        item += f"@{location.line}"
    hint: dict[str, object] = {"item": item}
    if location.end_line is not None:
        hint["end_line"] = location.end_line
    if location.interface is not None:
        hint["interface"] = location.interface
    return hint


def _add_locations(
    detail: dict[str, object],
    note: DevelopmentHandoff | None,
    state: TaskState,
    number: int,
    kinds: _Kinds | None = None,
) -> None:
    """仅投递结构化定位线索，禁止混入结论、自检结果或复用记录。"""
    proof = state.development_evidence(number)
    if proof and proof.changed_paths:
        detail["changed_paths"] = proof.changed_paths
        if proof.head_hunks:
            detail["head_hunks"] = proof.head_hunks
    if not note or not note.locations:
        return
    # 同一开发项内仅合并完全相同的记录。不同坐标和接口仍可分别作为调用端点。
    unique = list(dict.fromkeys(note.locations))
    hints = []
    for location in unique:
        hint = _location_hint(location)
        if kinds and (kind := kinds.get((location.path, location.symbol))):
            hint["kind"] = kind
        hints.append(hint)
    detail["locations"] = hints
    if note.calls:
        indices = [unique.index(location) + 1 for location in note.locations]
        calls = dict.fromkeys(
            (indices[c.caller - 1], indices[c.callee - 1], c.line) for c in note.calls
        )
        detail["calls"] = tuple(
            {"caller": caller, "callee": callee, "line": line} for caller, callee, line in calls
        )


def _add_development_context(
    material: dict[str, object],
    state: TaskState,
    plan: TaskBreakdown,
    number: int,
    latest: dict[int, DevelopmentHandoff],
) -> None:
    """只引用同一任务已确认的直接前置结果和本项历次修复，当前缺陷单独完整传递。"""
    dependencies = plan.tasks[number - 1].depends_on
    if dependencies:
        sources = []
        # 只引用本次交接中已出现的同名字段，始终指向原文，不跨角色或轮次查找。
        originals: dict[tuple[str, str], str] = {}
        for i in dependencies:
            if note := latest.get(i):
                source: dict[str, object] = {"id": i}
                for field, text in (("change", note.change), ("verification", note.verification)):
                    ref = originals.get((field, text))
                    if ref and len(text) > len(ref) + len("_ref"):
                        source[field + "_ref"] = ref
                    else:
                        source[field] = text
                        originals.setdefault((field, text), f"T{i}.{field}")
                _add_locations(source, note, state, i)
                sources.append(source)
        material["dependencies"] = sources
    history = []
    for index, batch in enumerate(state.batches, 1):
        targets = batch.finding.repair_ids(plan)
        for target, fix in zip(targets, batch.fixes, strict=False):
            if fix.status != "completed":
                continue
            if target == number:
                problems = [d.problem for d in batch.finding.defects if d.task_id == number]
                # 历史只供比对。保留完整问题，不把 32 条长描述再次全部塞进当前输入。
                shown: list[str] = []
                remaining = 1024
                for problem in problems:
                    if len(problem) > remaining:
                        break
                    shown.append(problem)
                    remaining -= len(problem)
                history.append(
                    {
                        "round": index,
                        "problems": shown,
                        "omitted": len(problems) - len(shown),
                        "fix": fix.handoff.model_dump(exclude={"locations", "calls"})
                        if fix.handoff
                        else None,
                    }
                )
    if history:
        material["repair_history"] = history


def _reference_goal(detail: dict[str, object], goal: str) -> None:
    """单项交付常将完整目标作为标题。仅在引用更短时替换完全相同的原文。"""
    if detail["title"] == goal and len(goal) > len("document.goal") + len("_ref"):
        del detail["title"]
        detail["title_ref"] = "document.goal"


def _project_feasibility(prose: str) -> str:
    """旧定位未能完整分离时保留原文。工作区说明单独出现时可能是前置条件。"""
    if "|" in prose or not prose.endswith(_READ_ONLY_PROGRESS):
        return prose
    body = prose.removesuffix(_READ_ONLY_PROGRESS).rstrip()
    body = body.removesuffix("当前工作区状态无改动。").rstrip()
    # 两句作为一个整体判断边界，避免从引用、风险或限制中拆出第二句。
    return body if not body or body.endswith("。") else prose


def _execution_document(
    document: RequirementDocument,
    latest: dict[int, DevelopmentHandoff],
    selected: tuple[int, ...] = (),
) -> tuple[dict[str, object], _Kinds]:
    """按计划原编号选取，再按接收者实际可见的最新交接去重。"""
    result = document.model_dump(exclude={"verdict", "questions", "cases", "locations"})
    conflict = document.conflict.removesuffix("。")
    if conflict in {"无", "无冲突", "无规则冲突"} or _PLANNING_STATUS.fullmatch(document.conflict):
        del result["conflict"]
    if document.reverse in (document.goal, document.scope, document.acceptance):
        del result["reverse"]
    prose, hints = document.location_hints()
    result["feasibility"] = _project_feasibility(prose)
    if not hints:
        return result, {}
    # 开发后行号可能变化，只对本角色实际获准接收的交接去重。
    developed = {(loc.path, loc.symbol) for note in latest.values() for loc in note.locations}
    locations: dict[tuple[str, str], dict[str, object]] = {}
    categories: dict[tuple[str, str], set[str]] = {}
    for index, loc in enumerate(hints, 1):
        if selected and index not in selected:
            continue
        key = (loc.path, loc.symbol)
        if key in developed:
            categories.setdefault(key, set()).add(loc.kind)
        elif key not in locations:
            locations[key] = {"kind": loc.kind, **_location_hint(loc)}
    if locations:
        result["locations"] = list(locations.values())
    # 只补本角色选中、类别唯一的线索，不用旧坐标或旧接口覆盖最新交接。
    kinds = {key: next(iter(values)) for key, values in categories.items() if len(values) == 1}
    return result, kinds


def project_material(state: TaskState) -> dict[str, object]:
    """只从已经校验的当前版本取材，不接受调用方补充或替换执行材料。"""
    plan = state.breakdown
    assert plan and state.document
    number = state.task_id
    # TaskState 仅允许 ready 且 questions 为空的文档进入执行。
    is_independent_test = number in plan.test_ids and bool(plan.developer_ids)
    visible = (
        plan.developer_ids
        if number is None or is_independent_test
        else plan.tasks[number - 1].depends_on
    )
    latest = (
        {i: note for i, note in _latest_handoffs(state, plan).items() if i in visible}
        if visible
        else {}
    )
    selected = plan.dispatch.assignment(number).locations
    document, kinds = _execution_document(state.document, latest, selected)
    material: dict[str, object] = {"document": document}
    if number is None or is_independent_test:
        criteria = {state.document.acceptance: "document.acceptance"}
        if number is not None:
            criteria.setdefault(plan.tasks[number - 1].acceptance, "task.acceptance")
        development = []
        for i in plan.developer_ids:
            item = plan.tasks[i - 1]
            detail: dict[str, object] = {"id": i, "title": item.title, "role": item.role}
            _reference_goal(detail, state.document.goal)
            _add_locations(detail, latest.get(i), state, i, kinds)
            if item.case_ids:
                detail["case_ids"] = item.case_ids
            if item.acceptance in criteria:
                detail["acceptance_ref"] = criteria[item.acceptance]
            else:
                detail["acceptance"] = item.acceptance
                criteria[item.acceptance] = f"T{i}.acceptance"
            development.append(detail)
        material["development"] = development
    if number is None:
        if verification := state.test_evidence():
            material["verification"] = verification
        return material
    task = plan.tasks[number - 1]
    task_data = task.model_dump(by_alias=True)
    _reference_goal(task_data, state.document.goal)
    if task.acceptance == state.document.acceptance:
        del task_data["acceptance"]
        task_data["acceptance_ref"] = "document.acceptance"
    material.update(id=number, task=task_data)
    if task.role in DEVELOPERS:
        _add_development_context(material, state, plan, number, latest)
        if not state.pending_fixes and state.requires_preflight(number):
            material["requires_preflight"] = True
    if state.pending_fixes:
        material["round"] = state.repair_rounds + 1
        material["defects"] = [
            item.model_dump()
            for item in state.batches[-1].finding.defects
            if item.task_id == number
        ]
    return material
