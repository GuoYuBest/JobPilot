"""在本机可信宿主核对案例并登记关联的工作台修复任务。"""

import argparse
import json
import os
import sqlite3
from typing import Final, Literal

from backend.config import get_development_settings
from workbench.capture.candidate_review import ReviewConflictError
from workbench.capture.candidates import CandidateNotFoundError
from workbench.capture.cases import CaseDetail, process_case
from workbench.models.codex_workspace import CHILD_MARKER
from workbench.monitor import get_monitor_url

from .task_decisions import DecisionDeniedError
from .task_store import (
    DevelopmentTask,
    RepairOrigin,
    TaskConflictError,
    read_repair_task,
    read_task_snapshot,
    reserve_repair_task,
    validate_repair_source,
)

_SCOPE: Final = "frontend_preflight"
_GOAL = "修复工作台前端计划要求开工签收时缺少受管前端定向测试签收的能力缺口"
_BOUNDARY = "仅限工作台后端的前端验证工具、执行证据、调度和隔离回归"
_VERIFICATION = (
    "用模拟角色和隔离任务库验证首个补丁前取得已授权的前端定向测试签收，"
    "过期、缺失或迟到的凭据仍阻止交付，独测和只读审查仍按原顺序"
)
_REPAIR_REQUEST = (
    f"请实施工作台后端修复。目标：{_GOAL}。范围：{_BOUNDARY}。"
    f"验收：{_VERIFICATION}。复用现有计划、受管工具权限和宿主签收。"
    "保留原故障任务及已有修改，禁止重新执行原任务、扩大前端验证授权、推送或变更自动分派。"
)


def _read_case(case_id: str) -> tuple[str, str]:
    try:
        case = process_case(CaseDetail(id=case_id))
    except (CandidateNotFoundError, ReviewConflictError):
        raise TaskConflictError("案例已变化或过期，请重新核对") from None
    draft = case.get("auto_draft")
    evidence = draft.get("evidence") if isinstance(draft, dict) else None
    request_id, version = case.get("request_id"), case.get("version")
    if (
        case.get("id") != case_id
        or case.get("origin") != "workbench"
        or case.get("status") == "dismissed"
        or case.get("repair_assessment") != "workbench_blocker"
        or not isinstance(evidence, dict)
        or evidence.get("event") != "capture.preflight_unsupported"
        or not isinstance(request_id, str)
        or not isinstance(version, str)
    ):
        raise DecisionDeniedError("该案例没有可派发的前端开工签收阻塞证据")
    return request_id, version


def validate_repair_case(origin: RepairOrigin) -> None:
    """复用现有案例快照版本，审批期间改版或撤销时须重新核实。"""
    try:
        request_id, version = _read_case(origin.case_id)
    except DecisionDeniedError as error:
        raise TaskConflictError("原案例已失去修复资格，请重新核对") from error
    if request_id != origin.request_id or version != origin.case_version:
        raise TaskConflictError("原案例编号或版本已变化，请重新核对")


def _source(request_id: str) -> DevelopmentTask:
    source = read_task_snapshot(request_id)
    if source is None:
        raise TaskConflictError("原任务快照不可用，请重新核对")
    return source


def _describe(origin: RepairOrigin, repair: DevelopmentTask | None) -> dict[str, object]:
    return {
        "origin": origin.model_dump(),
        "goal": _GOAL,
        "boundary": _BOUNDARY,
        "acceptance": _VERIFICATION,
        "source_monitor_url": get_monitor_url(origin.request_id),
        "repair": {
            "request_id": repair.request_id,
            "revision": repair.revision,
            "status": repair.state.status,
            "monitor_url": get_monitor_url(repair.request_id),
        }
        if repair
        else None,
    }


def preview_repair(case_id: str) -> dict[str, object]:
    """显示待确认的固定范围和版本，读取不登记任务或调用角色。"""
    request_id, version = _read_case(case_id)
    source = _source(request_id)
    origin = RepairOrigin(
        request_id=request_id,
        revision=source.revision,
        case_id=case_id,
        case_version=version,
        scope=_SCOPE,
    )
    validate_repair_source(source, origin)
    return _describe(origin, read_repair_task(request_id))


def create_repair(
    case_id: str, case_version: str, source_revision: int, scope: Literal["frontend_preflight"]
) -> tuple[DevelopmentTask, bool]:
    """由可信入口保存待规划任务。执行权由现有当前计划的人工确认授予。"""
    settings = get_development_settings()
    if CHILD_MARKER in os.environ or not settings.enabled or not settings.allow_writes:
        raise DecisionDeniedError("当前入口或开发配置不允许登记修复任务")
    request_id, version = _read_case(case_id)
    if case_version != version:
        raise TaskConflictError("原案例版本已变化，请重新预览")
    origin = RepairOrigin(
        request_id=request_id,
        revision=source_revision,
        case_id=case_id,
        case_version=case_version,
        scope=scope,
    )
    return reserve_repair_task(origin, _REPAIR_REQUEST)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    preview = commands.add_parser("preview", help="查看当前案例与固定修复范围", allow_abbrev=False)
    preview.add_argument("--case", required=True)
    create = commands.add_parser("create", help="登记已确认的修复任务", allow_abbrev=False)
    create.add_argument("--case", required=True)
    create.add_argument("--case-version", required=True)
    create.add_argument("--source-revision", required=True, type=int)
    create.add_argument("--scope", required=True, choices=(_SCOPE,))
    create.add_argument("--confirm", required=True, action="store_true")
    args = parser.parse_args()
    try:
        if args.action == "preview":
            result = {"status": "preview", **preview_repair(args.case)}
        else:
            repair, created = create_repair(
                args.case, args.case_version, args.source_revision, args.scope
            )
            assert repair.repair_origin is not None
            result = {
                "status": "created" if created else "existing",
                **_describe(repair.repair_origin, repair),
            }
    except TaskConflictError:
        result = {"status": "conflict", "message": "来源、版本或关联已变化，请先重新核对。"}
    except DecisionDeniedError:
        result = {"status": "unavailable", "message": "当前证据、入口或配置不允许登记修复。"}
    except (OSError, sqlite3.Error, RuntimeError, LookupError, ValueError):
        result = {"status": "unconfirmed", "message": "无法核实当前记录，请先回查，勿自动重发。"}
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["status"] in ("preview", "created", "existing") else 1


if __name__ == "__main__":
    raise SystemExit(main())
