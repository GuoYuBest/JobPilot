"""按任务依赖选择可见交接，生成单次角色参考材料。"""

from .execution_report import CodeLocation, DevelopmentHandoff, ExecutionReport
from .task_state import TaskState
from .work_plan import DEVELOPERS, RequirementDocument, TaskBreakdown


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
    detail: dict[str, object], note: DevelopmentHandoff | None, state: TaskState, number: int
) -> None:
    """仅投递结构化定位线索，禁止混入结论、自检结果或复用记录。"""
    proof = state.development_evidence(number)
    if proof and proof.changed_paths:
        detail["changed_paths"] = proof.changed_paths
        if proof.head_hunks:
            detail["head_hunks"] = proof.head_hunks
    if note and note.locations:
        detail["locations"] = [_location_hint(item) for item in note.locations]
        if note.calls:
            detail["calls"] = tuple(call.model_dump() for call in note.calls)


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


def _execution_document(
    document: RequirementDocument,
    latest: dict[int, DevelopmentHandoff],
    selected: tuple[int, ...] = (),
) -> dict[str, object]:
    """按计划原编号选取，再按接收者实际可见的最新交接去重。"""
    result = document.model_dump(exclude={"verdict", "questions", "cases", "locations"})
    prose, hints = document.location_hints()
    if not hints:
        return result
    # 开发后行号可能变化，只对本角色实际获准接收的交接去重。
    seen = {(loc.path, loc.symbol) for note in latest.values() for loc in note.locations}
    locations = []
    for index, loc in enumerate(hints, 1):
        if selected and index not in selected:
            continue
        key = (loc.path, loc.symbol)
        if key not in seen:
            locations.append({"kind": loc.kind, **_location_hint(loc)})
            seen.add(key)
    result["feasibility"] = prose
    if locations:
        result["locations"] = locations
    return result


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
    material: dict[str, object] = {
        "document": _execution_document(state.document, latest, selected)
    }
    if number is None or is_independent_test:
        criteria = {state.document.acceptance: "document.acceptance"}
        if number is not None:
            criteria.setdefault(plan.tasks[number - 1].acceptance, "task.acceptance")
        development = []
        for i in plan.developer_ids:
            item = plan.tasks[i - 1]
            detail: dict[str, object] = {"id": i, "title": item.title, "role": item.role}
            _reference_goal(detail, state.document.goal)
            _add_locations(detail, latest.get(i), state, i)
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
    if state.pending_fixes:
        material["round"] = state.repair_rounds + 1
        material["defects"] = [
            item.model_dump()
            for item in state.batches[-1].finding.defects
            if item.task_id == number
        ]
    return material
