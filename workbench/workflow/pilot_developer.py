"""桌面宿主认领、追踪并核验原生开发 Agent 的同号执行。"""

import hashlib
import re
import sqlite3
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from backend.config import get_development_settings
from workbench.agents.pilot import PilotDecision
from workbench.agents.pilot_developer import PilotDeveloperReport, PilotRunId
from workbench.agents.pilot_manager import PilotManagerReport
from workbench.logger import configure_llm_logging
from workbench.logger.llm_log import PILOT_REQUEST_ID, log_pilot_stage
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.tools.tool_scope import ToolError, normalize_path

from .confirm_delivery import _check_commit, _git_commit
from .intent.output_schema import parse_role_output
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .task_store import TaskConflictError, lock_task_store, read_task_store
from .workspace_write import reserve_workspace_writer, workspace_scope

_ROOT = Path(__file__).resolve().parents[2]
_PATHS = TypeAdapter(tuple[str, ...])
_COMMIT = re.compile(r"[0-9a-f]{40}")
type DeveloperStage = Literal["started", "ready", "completed", "blocked", "failed", "interrupted"]
_TRANSITIONS: dict[DeveloperStage, tuple[str, ...]] = {
    "started": ("claimed",),
    "ready": ("started",),
    "completed": ("ready",),
    "blocked": ("started",),
    "failed": ("claimed", "started", "ready"),
    "interrupted": ("claimed", "started", "ready"),
}


class PilotDeveloperRun(BaseModel):
    """宿主交给原生角色的关联编号。编号本身不授权。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    task_id: PilotRunId
    call_id: PilotRunId


def _has_runs(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pilot_developer_runs'"
        ).fetchone()
        is not None
    )


def _create_runs(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS pilot_developer_runs (
        task_id TEXT PRIMARY KEY NOT NULL REFERENCES pilot_submissions(task_id),
        decision_digest BLOB,
        manager_digest BLOB,
        state TEXT NOT NULL CHECK(state IN (
            'approved', 'direct', 'claimed', 'started', 'ready', 'completed',
            'blocked', 'failed', 'interrupted'
        )),
        call_id TEXT UNIQUE,
        allowed_paths TEXT,
        baseline_commit TEXT,
        reported_paths TEXT,
        commit_id TEXT UNIQUE
    ) STRICT""")


def _digest(record: BaseModel) -> bytes:
    return hashlib.sha256(record.model_dump_json().encode("utf-8")).digest()


def save_pilot_developer_review(
    decision: PilotDecision, manager: PilotManagerReport | None
) -> None:
    """只由校验并成功记录本轮复核的宿主入口调用。"""
    with read_task_store() as read:
        if read is None:
            return
        try:
            owner = get_pilot_owner()
        except PermissionError:
            # 部署前记录只兼容原桌面直连，不发放原生角色认领。
            return
        if not has_recorded_submission(read, decision.task_id, owner):
            return
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not has_recorded_submission(db, decision.task_id, owner):
            raise TaskConflictError("无法核实本轮 Pilot 提交")
        _create_runs(db)
        if decision.action == "finish" and manager is not None and manager.status == "ready":
            db.execute(
                "INSERT INTO pilot_developer_runs(task_id, decision_digest, manager_digest, state) "
                "VALUES (?, ?, ?, 'approved') ON CONFLICT(task_id) DO UPDATE "
                "SET decision_digest=excluded.decision_digest, "
                "manager_digest=excluded.manager_digest "
                "WHERE pilot_developer_runs.state='approved'",
                (decision.task_id, _digest(decision), _digest(manager)),
            )
        else:
            db.execute(
                "DELETE FROM pilot_developer_runs WHERE task_id=? AND state='approved'",
                (decision.task_id,),
            )


def reserve_direct_route(task_id: str, *, starts: bool) -> None:
    """延续原直连状态记录，避免在已认领原生开发的任务上混写阶段。"""
    with read_task_store() as read:
        if read is None:
            return
        try:
            owner = get_pilot_owner()
        except PermissionError:
            return
        if not has_recorded_submission(read, task_id, owner):
            return
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not has_recorded_submission(db, task_id, owner):
            raise TaskConflictError("无法核实本轮 Pilot 提交")
        _create_runs(db)
        row = db.execute(
            "SELECT state FROM pilot_developer_runs WHERE task_id=?", (task_id,)
        ).fetchone()
        if row is not None and row[0] not in ("approved", "direct"):
            raise TaskConflictError("原任务已认领原生开发 Agent")
        if starts:
            db.execute(
                "INSERT INTO pilot_developer_runs(task_id, state) VALUES (?, 'direct') "
                "ON CONFLICT(task_id) DO UPDATE SET state='direct'",
                (task_id,),
            )


def _checked_paths(paths: tuple[str, ...]) -> frozenset[str]:
    if not isinstance(paths, tuple) or len(paths) > 32:
        raise ValueError("须提供最多 32 个经核准的仓库相对路径")
    normalized = set()
    for path in paths:
        if (
            not isinstance(path, str)
            or not path
            or any(c in path for c in "*?[]")
            or path == "."
            or path != path.strip()
        ):
            raise ValueError("开发路径须为明确的仓库相对文件")
        try:
            if normalize_path(_ROOT, path) != path:
                raise ValueError("开发路径须为明确的仓库相对文件")
        except ToolError:
            raise ValueError("开发路径须为明确的仓库相对文件") from None
        normalized.add(path.casefold())
    if len(normalized) != len(paths):
        raise ValueError("开发范围中的文件路径重复")
    return frozenset(paths)


def _current_commit() -> str:
    head = _git_commit("rev-parse", "--verify", "HEAD^{commit}", root=_ROOT)
    if head.returncode or not (value := _COMMIT.fullmatch(head.stdout.strip().decode("ascii"))):
        raise ValueError("无法核实当前项目 Git 提交")
    return value.group()


def _verify_delivery_commit(baseline: str, commit_id: str) -> frozenset[str]:
    if not _COMMIT.fullmatch(baseline) or baseline == commit_id:
        raise ValueError("交付须对应本次任务产生的当前 Git 提交")
    _check_commit(commit_id, root=_ROOT)
    ancestor = _git_commit("merge-base", "--is-ancestor", baseline, commit_id, root=_ROOT)
    if ancestor.returncode:
        raise ValueError("无法核实交付提交的任务基线")
    diff = _git_commit(
        "diff",
        "--no-ext-diff",
        "--no-renames",
        "--name-only",
        "-z",
        baseline,
        commit_id,
        "--",
        root=_ROOT,
    )
    if diff.returncode or not diff.stdout:
        raise ValueError("无法核实交付提交的变更文件")
    return _checked_paths(tuple(diff.stdout.decode("utf-8").strip("\x00").split("\x00")))


def claim_pilot_developer(
    *,
    decision: PilotDecision,
    manager_report: str,
    authorized: bool,
    role_available: bool,
    allowed_paths: tuple[str, ...],
) -> PilotDeveloperRun:
    """先认领一次并保留写入占用，宿主收到回执后方可派发已核实角色。"""
    from .pilot_tester import require_pilot_tester

    require_pilot_host()
    if (
        authorized is not True
        or role_available is not True
        or not isinstance(decision, PilotDecision)
        or decision.action != "finish"
        or not PILOT_REQUEST_ID.fullmatch(decision.task_id)
    ):
        raise ValueError("须核实本轮规划复核、授权和原生开发角色")
    if not _checked_paths(allowed_paths):
        raise ValueError("开发范围不得为空")
    if not isinstance(manager_report, str) or len(manager_report) > 16_384:
        raise ValueError("项目经理规划回执格式无效")
    try:
        manager = parse_role_output(PilotManagerReport, manager_report)
    except ValidationError:
        raise ValueError("项目经理规划回执格式无效") from None
    if manager.task_id != decision.task_id or manager.status != "ready":
        raise ValueError("须提供本轮复核使用的项目经理规划回执")
    owner = get_pilot_owner()
    settings = get_development_settings()
    if not settings.enabled:
        raise PermissionError("工作台开发调用未启用")
    configure_llm_logging(settings.logging)
    run = PilotDeveloperRun(task_id=decision.task_id, call_id=uuid4().hex)
    scope = workspace_scope(_ROOT)
    baseline = _current_commit()
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not has_recorded_submission(db, run.task_id, owner) or not _has_runs(db):
            raise PermissionError("无法核实本轮工作台复核和任务归属")
        updated = db.execute(
            "UPDATE pilot_developer_runs SET state='claimed', call_id=?, allowed_paths=?, "
            "baseline_commit=? WHERE task_id=? AND state='approved' "
            "AND decision_digest=? AND manager_digest=?",
            (
                run.call_id,
                _PATHS.dump_json(allowed_paths).decode(),
                baseline,
                run.task_id,
                _digest(decision),
                _digest(manager),
            ),
        )
        if updated.rowcount != 1:
            raise TaskConflictError("开发 Agent 缺少已核实的复核，或任务已接手")
        reserve_workspace_writer(db, scope, run.task_id)
        require_pilot_tester(db, run)
    log_pilot_stage("pilot.developer.claimed", request_id=run.task_id)
    return run


def find_pilot_developer_run(*, task_id: str) -> PilotDeveloperRun | None:
    """原宿主查询认领结果。读取已有调用不授予再次派发的资格。"""
    require_pilot_host()
    if not isinstance(task_id, str) or not PILOT_REQUEST_ID.fullmatch(task_id):
        raise ValueError("须提供完整的工作台任务编号")
    owner = get_pilot_owner()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, task_id, owner) or not _has_runs(db):
            return None
        row = db.execute(
            "SELECT call_id FROM pilot_developer_runs WHERE task_id=? AND call_id IS NOT NULL",
            (task_id,),
        ).fetchone()
    return PilotDeveloperRun(task_id=task_id, call_id=row[0]) if row is not None else None


def _parse_report(
    run: PilotDeveloperRun, status: DeveloperStage, report: str
) -> PilotDeveloperReport:
    if not isinstance(report, str) or len(report) > 16_384:
        raise ValueError("原生开发 Agent 回执格式无效")
    try:
        parse_unique_json(report)
        parsed = parse_role_output(PilotDeveloperReport, report)
    except (ValueError, RecursionError):
        raise ValueError("原生开发 Agent 回执格式无效") from None
    if (parsed.task_id, parsed.call_id, parsed.status) != (run.task_id, run.call_id, status):
        raise ValueError("开发回执的任务、调用编号或状态不一致")
    return parsed


def record_pilot_developer_stage(
    *,
    run: PilotDeveloperRun,
    status: DeveloperStage,
    report: str | None = None,
    execution_stopped: bool = False,
    independent_tests_passed: bool = False,
    review_passed: bool = False,
    commit_id: str | None = None,
) -> None:
    """只由原宿主按已核实的子角色状态、独立验收和交付记录推进。"""
    from .pilot_repair import sign_pilot_repair_candidate
    from .pilot_review import verify_review_before_delivery
    from .pilot_tester import verify_tester_before_developer_transition

    require_pilot_host()
    if not isinstance(run, PilotDeveloperRun) or status not in _TRANSITIONS:
        raise ValueError("开发 Agent 阶段回执无效")
    if status != "started" and execution_stopped is not True:
        raise ValueError("须先核实开发 Agent 及其写入操作已结束")
    if report is None and status in ("ready", "blocked"):
        raise ValueError("开发 Agent 缺少原始回执")
    if report is not None and status not in ("ready", "blocked", "failed"):
        raise ValueError("此阶段不能提交开发回执")
    if status == "completed":
        if (
            independent_tests_passed is not True
            or review_passed is not True
            or not isinstance(commit_id, str)
            or not _COMMIT.fullmatch(commit_id)
        ):
            raise ValueError("须核实独立测试、只读审查及交付提交")
    elif independent_tests_passed or review_passed or commit_id is not None:
        raise ValueError("只有正式完成可以登记交付证据")
    parsed = _parse_report(run, status, report) if report is not None else None
    changed = _checked_paths(parsed.changed_paths) if parsed is not None else frozenset()
    owner = get_pilot_owner()
    scope = workspace_scope(_ROOT)
    configure_llm_logging(get_development_settings().logging)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not has_recorded_submission(db, run.task_id, owner) or not _has_runs(db):
            raise PermissionError("无法核实原开发 Agent 任务归属")
        stored = db.execute(
            "SELECT state, allowed_paths, baseline_commit, reported_paths "
            "FROM pilot_developer_runs WHERE task_id=? AND call_id=?",
            (run.task_id, run.call_id),
        ).fetchone()
        if stored is None or stored[0] not in _TRANSITIONS[status]:
            raise TaskConflictError("开发 Agent 原调用或阶段无法核实")
        if parsed is not None and stored[0] != "started":
            raise TaskConflictError("开发 Agent 原调用尚未核实启动")
        allowed_paths = _checked_paths(_PATHS.validate_json(stored[1], strict=True))
        if changed and not changed <= allowed_paths:
            raise ValueError("开发回执包含核准范围外的文件")
        writer = db.execute(
            "SELECT request_id FROM workspace_writers WHERE scope=?", (scope,)
        ).fetchone()
        if writer != (run.task_id,):
            raise TaskConflictError("无法核实开发 Agent 的工作区占用")
        final_paths = None
        if status == "ready" and parsed is not None:
            final_paths = sign_pilot_repair_candidate(db, run, stored[2], allowed_paths, changed)
            if final_paths is None:
                final_paths = parsed.changed_paths
        if commit_id is not None:
            verified_paths = _verify_delivery_commit(stored[2], commit_id)
            reported = _checked_paths(_PATHS.validate_json(stored[3], strict=True))
            if verified_paths != reported or not verified_paths <= allowed_paths:
                raise ValueError("交付提交范围与已签收的开发回执不符")
        if status not in ("started", "ready"):
            verify_tester_before_developer_transition(db, run, commit_id)
        if status == "completed":
            verify_review_before_delivery(db, run)
        db.execute(
            "UPDATE pilot_developer_runs SET state=?, commit_id=?, "
            "reported_paths=coalesce(?, reported_paths) WHERE task_id=?",
            (
                status,
                commit_id,
                _PATHS.dump_json(final_paths).decode() if final_paths is not None else None,
                run.task_id,
            ),
        )
        if status not in ("started", "ready"):
            db.execute(
                "DELETE FROM workspace_writers WHERE scope=? AND request_id=?", (scope, run.task_id)
            )
    log_pilot_stage(f"pilot.developer.{status}", request_id=run.task_id)


def stop_pilot_developer_on_release(db: sqlite3.Connection, task_id: str) -> bool:
    """经人工核实停机后释放时，保留已有认领并结束开发阶段。"""
    if (
        not _has_runs(db)
        or db.execute(
            "SELECT 1 FROM pilot_developer_runs WHERE task_id=? "
            "AND state IN ('claimed', 'started', 'ready')",
            (task_id,),
        ).fetchone()
        is None
    ):
        return False
    require_pilot_host()
    if not has_recorded_submission(db, task_id, get_pilot_owner()):
        raise PermissionError("无法核实原开发 Agent 任务归属")
    db.execute(
        "UPDATE pilot_developer_runs SET state='interrupted' WHERE task_id=?",
        (task_id,),
    )
    return True
