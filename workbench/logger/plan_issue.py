"""项目经理回执的固定诊断标签。仅接受已知结构，不转发模型字段名和异常正文。"""

import re
from typing import Literal, get_args

from pydantic import ValidationError

type PlanCheck = Literal["需求分析", "文档定稿", "任务拆分"]
_TYPES = frozenset(
    "json_invalid missing extra_forbidden string_type string_too_short string_too_long "
    "literal_error enum int_type tuple_type too_short too_long greater_than_equal "
    "less_than_equal model_type value_error acceptance_coverage duplicate_condition invalid".split()
)
_LOCATION_TYPES = frozenset(
    {"location_range", "location_path", "location_symbol", "location_interface"}
)
_INDEX = r"\[(?:0|[1-9][0-9]{0,2})\]"
_FIELD = re.compile(
    r"整体|未知字段|verdict|goal|scope|questions|reverse|counterexample|conflict|feasibility|"
    rf"(?:acceptance|cases)(?:{_INDEX}(?:\.(?:kind|when|expected))?)?|"
    rf"locations(?:{_INDEX}(?:\.(?:path|symbol|line|end_line|interface|kind))?)?|"
    rf"tasks(?:{_INDEX}(?:\.(?:title|role|priority|acceptance|(?:dependsOn|case_ids)(?:{_INDEX})?))?)?|"
    r"single_delivery(?:\.(?:role|priority))?|"
    r"(?:single_delivery\.)?dispatch(?:\.(?:difficulty|risk|reason|strategy|"
    rf"assignments(?:{_INDEX}(?:\.(?:task_id|effort|locations(?:{_INDEX})?))?)?))?"
)


def _is_allowed_type(check: str, path: str, kind: str) -> bool:
    return kind in _TYPES or (
        kind in _LOCATION_TYPES
        and check in ("需求分析", "文档定稿")
        and re.fullmatch(rf"locations{_INDEX}", path) is not None
    )


def is_plan_issue(value: str) -> bool:
    parts = value.split(" · ")
    return (
        len(parts) == 3
        and parts[0] in get_args(PlanCheck.__value__)
        and _FIELD.fullmatch(parts[1]) is not None
        and _is_allowed_type(*parts)
    )


def plan_issue(check: PlanCheck, error: ValidationError) -> str:
    """下标从零开始。额外字段和不认识的路径一律隐藏。"""
    errors = error.errors(include_input=False, include_context=False, include_url=False)
    if not errors:
        return f"{check} · 整体 · invalid"
    first = errors[0]
    kind = first["type"]
    path = ""
    for part in first["loc"]:
        if isinstance(part, int):
            path += f"[{part}]"
        elif part.isidentifier():
            path += ("." if path else "") + part
        else:
            path = "未知字段"
            break
    if kind == "extra_forbidden" or (path and not _FIELD.fullmatch(path)):
        path = "未知字段"
    if not path and kind in ("acceptance_coverage", "duplicate_condition"):
        path = "acceptance"
    if not _is_allowed_type(check, path, kind):
        kind = "invalid"
    return f"{check} · {path or '整体'} · {kind}"
