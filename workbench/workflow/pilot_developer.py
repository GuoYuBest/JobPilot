"""桌面宿主认领、追踪并核验原生开发 Agent 的同号执行。"""

import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError

from backend.config import DevelopmentSettings, get_development_settings
from workbench.agents.pilot import PilotDecision
from workbench.agents.pilot_developer import PilotDeveloperReport, PilotRunId
from workbench.agents.pilot_manager import PilotManagerReport
from workbench.agents.pilot_scenarios import PilotScenarioMatrix
from workbench.logger import configure_llm_logging
from workbench.logger.llm_log import PILOT_REQUEST_ID, log_pilot_stage
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.tools.tool_scope import ToolError, normalize_path

from .agent_settings import (
    RoleSettings,
    TaskAgentSettings,
    get_task_agent_settings,
    verify_agent_settings,
)
from .confirm_delivery import _check_commit, _git_commit
from .intent.output_schema import parse_role_output
from .intent.task_state import WorkspaceBusyError
from .pilot_acceptance import _criteria, save_acceptance
from .pilot_submissions import (
    _create_planning,
    _has_submissions,
    get_pilot_owner,
    has_recorded_submission,
    require_pilot_host,
)
from .pilot_submissions import _digest as _digest
from .task_store import TaskConflictError, lock_task_store, read_task_store, table_exists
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


type _HandoffLine = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=512, pattern=r"^[^\r\n]+$"),
]


class PilotDevelopmentHandoff(BaseModel):
    """本轮原宿主核实的开工依据。规划文本本身不授予写入。"""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )
    task_id: PilotRunId
    baseline_commit: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
    goal: _HandoffLine
    scope: _HandoffLine
    acceptance: Annotated[tuple[_HandoffLine, ...], Field(min_length=1, max_length=8)]
    matrix: PilotScenarioMatrix | None = None
    entry_paths: Annotated[tuple[str, ...], Field(min_length=1, max_length=8)]
    caller_paths: Annotated[tuple[str, ...], Field(min_length=1, max_length=8)]
    allowed_paths: Annotated[tuple[str, ...], Field(min_length=1, max_length=32)]


def require_pilot_write_access(settings: DevelopmentSettings) -> None:
    if not settings.enabled:
        raise PermissionError("工作台开发调用未启用")
    if not settings.allow_writes:
        raise PermissionError("工作台开发写入权限未启用")


@contextmanager
def launch_check(
    task_id: str, reason: Literal["paths", "permission", "settings", "workspace", "baseline"]
) -> Iterator[None]:
    """只向原宿主的同号任务记录固定原因，日志不可用时仍抛出原检查异常。"""
    try:
        yield
    except (OSError, ValueError, TaskConflictError, WorkspaceBusyError, TimeoutExpired) as error:
        try:
            with read_task_store() as db:
                is_owned = db is not None and has_recorded_submission(
                    db, task_id, get_pilot_owner()
                )
            if is_owned:
                configure_llm_logging(get_development_settings().logging)
                log_pilot_stage(f"pilot.launch.{reason}.blocked", request_id=task_id)
        except (RuntimeError, OSError, ValueError, sqlite3.Error):
            error.add_note("开工受阻事件未确认写入")
        raise


def verify_pilot_launch_settings(task_id: str, *, direct: bool) -> None:
    """锁外核实接下来实际使用的角色。旧任务和默认档位沿用原路径。"""
    with launch_check(task_id, "permission"):
        require_pilot_write_access(get_development_settings())
    with launch_check(task_id, "settings"):
        snapshot = get_task_agent_settings(task_id)
        if snapshot is None:
            return
        roles = {"pilot_tester", "pilot_reviewer"}
        if not direct:
            roles.add("pilot_developer")
        verify_agent_settings(
            TaskAgentSettings(
                revision=snapshot.revision,
                roles={
                    role: settings if role in roles else RoleSettings()
                    for role, settings in snapshot.roles.items()
                },
            )
        )


def _require_free_workspace(db: sqlite3.Connection, task_id: str) -> None:
    with launch_check(task_id, "workspace"):
        if (
            table_exists(db, "workspace_writers")
            and db.execute(
                "SELECT 1 FROM workspace_writers WHERE scope=?", (workspace_scope(_ROOT),)
            ).fetchone()
        ):
            raise WorkspaceBusyError("工作区有尚未核实的执行占用")


def preflight_pilot_development(*, handoff: PilotDevelopmentHandoff, direct: bool = False) -> None:
    """规划复核前只读检查开工条件。"""
    require_pilot_host()
    if not isinstance(handoff, PilotDevelopmentHandoff) or not isinstance(direct, bool):
        raise ValueError("须提供本轮开工交接依据和开发方式")
    handoff = PilotDevelopmentHandoff.model_validate(handoff)
    task_id = handoff.task_id
    owner = get_pilot_owner()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, task_id, owner):
            raise PermissionError("无法核实原工作台提交或宿主")
        with launch_check(task_id, "workspace"):
            if (
                _has_runs(db)
                and db.execute(
                    "SELECT 1 FROM pilot_developer_runs WHERE task_id=? AND state!='approved'",
                    (task_id,),
                ).fetchone()
            ):
                raise TaskConflictError("任务已接手，请核实原调用")
        _require_free_workspace(db, task_id)
    _verify_handoff_paths(handoff)
    verify_pilot_launch_settings(task_id, direct=direct)


def _has_runs(db: sqlite3.Connection) -> bool:
    return table_exists(db, "pilot_developer_runs")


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


def reserve_pilot_manager_review(dispatch: PilotDecision) -> None:
    """模型调用前抢占同号复核。旧登记没有首次决定，仅保留本次复核所用的摘要。"""
    owner = get_pilot_owner()
    task_id = dispatch.task_id
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not has_recorded_submission(db, task_id, owner):
            raise TaskConflictError("无法核实本轮 Pilot 提交")
        if (
            _has_runs(db)
            and db.execute(
                "SELECT 1 FROM pilot_developer_runs WHERE task_id=?", (task_id,)
            ).fetchone()
        ):
            raise TaskConflictError("本次规划已复核，请核实原登记")
        _create_planning(db)
        claimed = db.execute(
            "INSERT INTO pilot_planning(task_id, dispatch_digest, review_status) "
            "VALUES (?, ?, 'reviewing') ON CONFLICT(task_id) DO UPDATE "
            "SET review_status='reviewing' "
            "WHERE initial_action='plan' AND dispatch_digest=excluded.dispatch_digest "
            "AND review_status IS NULL",
            (task_id, _digest(dispatch)),
        )
        if claimed.rowcount != 1:
            raise TaskConflictError("首次规划决定不符或复核已受理，请核实原登记")


def _close_manager_review(
    db: sqlite3.Connection, dispatch: PilotDecision, status: str, digest: bytes | None
) -> None:
    if not has_recorded_submission(db, dispatch.task_id, get_pilot_owner()):
        raise TaskConflictError("无法核实本轮 Pilot 提交")
    updated = db.execute(
        "UPDATE pilot_planning SET review_status=?, review_digest=? "
        "WHERE task_id=? AND dispatch_digest=? AND review_status='reviewing'",
        (status, digest, dispatch.task_id, _digest(dispatch)),
    )
    if updated.rowcount != 1:
        raise TaskConflictError("复核决定与原登记不符或已签收")


def record_pilot_manager_review_failure(dispatch: PilotDecision) -> None:
    """仅签收已确认失败的复核，不生成决策或开发批准。"""
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _close_manager_review(db, dispatch, "review_failed", None)


def save_pilot_developer_review(
    decision: PilotDecision, manager: PilotManagerReport | None, *, dispatch: PilotDecision
) -> None:
    """同一事务签收复核和开发批准。未知结果保留复核认领，不能再次调用模型。"""
    if (
        decision.task_id != dispatch.task_id
        or (manager is not None and manager.task_id != dispatch.task_id)
        or decision.action not in ("finish", "clarify", "stop")
    ):
        raise TaskConflictError("复核决定与原任务不符")
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _close_manager_review(db, dispatch, decision.action, _digest(decision))
        if decision.action != "finish":
            return
        if manager is None or manager.status != "ready":
            raise TaskConflictError("缺少本轮可交接的项目经理回执")
        _create_runs(db)
        db.execute(
            "INSERT INTO pilot_developer_runs(task_id, decision_digest, manager_digest, state) "
            "VALUES (?, ?, ?, 'approved')",
            (decision.task_id, _digest(decision), _digest(manager)),
        )


def reserve_direct_route(
    decision: PilotDecision,
    *,
    status: Literal["started", "completed", "blocked", "failed", "interrupted"],
    manager: PilotManagerReport | None = None,
    handoff: PilotDevelopmentHandoff | None = None,
) -> None:
    """延续原直连状态记录，避免在已认领原生开发的任务上混写阶段。"""
    task_id = decision.task_id
    has_session = "CODEX_THREAD_ID" in os.environ
    if status != "started":
        from .pilot_codex import is_codex_candidate

        with read_task_store() as read:
            if read is None:
                if has_session:
                    raise TaskConflictError("无法核实原 Codex 开工及复核")
                return
            if is_codex_candidate(read, task_id):
                raise TaskConflictError("已送验的 Codex 候选须按原验收流程签收")
            row = (
                read.execute(
                    "SELECT state, decision_digest FROM pilot_developer_runs WHERE task_id=?",
                    (task_id,),
                ).fetchone()
                if _has_runs(read)
                else None
            )
            if row is None:
                if has_session or (
                    _has_submissions(read)
                    and read.execute(
                        "SELECT 1 FROM pilot_submissions WHERE task_id=?", (task_id,)
                    ).fetchone()
                ):
                    raise TaskConflictError("无法核实原 Codex 开工及复核")
                return
            if row[0] != "direct" or (row[1] is not None and row[1] != _digest(decision)):
                raise TaskConflictError("无法核实原 Codex 开工及复核")
        # 与首次送验竞争时只允许一个入口从 direct 推进。
        with lock_task_store() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if status == "completed" and _criteria(db, task_id)[0]:
                raise TaskConflictError("已登记验收要求的 Codex 任务须先送验，按同一候选签收")
            if not db.execute(
                "UPDATE pilot_developer_runs SET state=? WHERE task_id=? AND state='direct' "
                "AND call_id IS NULL AND decision_digest IS ?",
                (status, task_id, row[1]),
            ).rowcount:
                raise TaskConflictError("直连任务已结束或送验")
        return
    if not has_session:
        # 旧宿主的事件兼容不登记认领或写入凭据。
        return
    handoff = _verify_handoff(decision, manager, handoff)
    assert manager is not None
    owner = get_pilot_owner()
    verify_pilot_launch_settings(task_id, direct=True)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not has_recorded_submission(db, task_id, owner) or not _has_runs(db):
            raise TaskConflictError("无法核实本轮 Pilot 提交与规划复核")
        with launch_check(task_id, "permission"):
            require_pilot_write_access(get_development_settings())
        _verify_handoff_paths(handoff)
        _require_free_workspace(db, task_id)
        updated = db.execute(
            "UPDATE pilot_developer_runs SET state='direct', allowed_paths=?, baseline_commit=? "
            "WHERE task_id=? AND state='approved' AND decision_digest=? AND manager_digest=?",
            (
                _PATHS.dump_json(handoff.allowed_paths).decode(),
                handoff.baseline_commit,
                task_id,
                _digest(decision),
                _digest(manager),
            ),
        )
        if updated.rowcount != 1:
            raise TaskConflictError("Codex 接手缺少已核实的复核，或任务已接手")
        _save_requirements(db, handoff)


def _save_requirements(db: sqlite3.Connection, handoff: PilotDevelopmentHandoff) -> None:
    from .pilot_scenarios import save_scenarios

    save_scenarios(db, handoff.task_id, handoff.matrix, handoff.acceptance, handoff.allowed_paths)
    save_acceptance(db, handoff.task_id, handoff.acceptance)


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


def _verify_handoff_head(baseline: str) -> None:
    if _current_commit() != baseline:
        raise TaskConflictError("当前 Git 版本与开工核对记录不符")


def _checked_launch_paths(paths: tuple[str, ...]) -> frozenset[str]:
    from .pilot_tester import _check_file

    checked = _checked_paths(paths)
    for path in checked:
        _check_file(_ROOT, path)
    return checked


def _verify_handoff(
    decision: PilotDecision,
    manager: PilotManagerReport | None,
    handoff: PilotDevelopmentHandoff | None,
) -> PilotDevelopmentHandoff:
    if isinstance(handoff, PilotDevelopmentHandoff):
        handoff = PilotDevelopmentHandoff.model_validate(handoff)
    if (
        not isinstance(handoff, PilotDevelopmentHandoff)
        or handoff.task_id != decision.task_id
        or manager is None
        or manager.task_id != decision.task_id
        or manager.status != "ready"
        or handoff.acceptance != manager.acceptance
    ):
        raise ValueError("须提供本轮已复核的目标、范围和验收交接依据")
    return handoff


def _verify_handoff_references(entry_paths: tuple[str, ...], caller_paths: tuple[str, ...]) -> None:
    if not entry_paths or not caller_paths:
        raise ValueError("开发交接缺少实际入口或调用方")
    message = "无法核实开发交接中的实际入口或调用方为现有普通文件"
    try:
        references = _checked_launch_paths(entry_paths) | _checked_launch_paths(caller_paths)
        missing = any(not (_ROOT / path).is_file() for path in references)
    except (OSError, ValueError):
        raise ValueError(message) from None
    if missing:
        raise ValueError(message)


def _verify_handoff_paths(handoff: PilotDevelopmentHandoff) -> None:
    with launch_check(handoff.task_id, "baseline"):
        _verify_handoff_head(handoff.baseline_commit)
    with launch_check(handoff.task_id, "paths"):
        _checked_launch_paths(handoff.allowed_paths)
        _verify_handoff_references(handoff.entry_paths, handoff.caller_paths)


def _record_handoff_references(
    db: sqlite3.Connection, run: PilotDeveloperRun, handoff: PilotDevelopmentHandoff
) -> None:
    # 同号返修会替换当前调用号，原交接仍只绑定首次调用。
    db.execute("""CREATE TABLE IF NOT EXISTS pilot_developer_handoffs (
        task_id TEXT PRIMARY KEY NOT NULL REFERENCES pilot_developer_runs(task_id),
        call_id TEXT NOT NULL UNIQUE,
        entry_paths TEXT NOT NULL,
        caller_paths TEXT NOT NULL
    ) STRICT""")
    db.execute(
        "INSERT INTO pilot_developer_handoffs VALUES (?, ?, ?, ?)",
        (
            run.task_id,
            run.call_id,
            _PATHS.dump_json(handoff.entry_paths).decode(),
            _PATHS.dump_json(handoff.caller_paths).decode(),
        ),
    )


def parse_pilot_developer_plan(report: str) -> PilotManagerReport:
    if not isinstance(report, str) or len(report) > 16_384:
        raise ValueError("项目经理规划回执格式无效")
    try:
        return parse_role_output(PilotManagerReport, report)
    except ValidationError:
        raise ValueError("项目经理规划回执格式无效") from None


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
    handoff: PilotDevelopmentHandoff | None = None,
) -> PilotDeveloperRun:
    """先认领一次并保留写入占用，宿主收到回执后方可派发已核实角色。"""
    from .pilot_tester import require_pilot_tester

    require_pilot_host()
    if (
        not isinstance(decision, PilotDecision)
        or decision.action != "finish"
        or not PILOT_REQUEST_ID.fullmatch(decision.task_id)
    ):
        raise ValueError("须核实本轮规划复核、授权和原生开发角色")
    with launch_check(decision.task_id, "permission" if authorized is not True else "settings"):
        if authorized is not True or role_available is not True:
            raise ValueError("须核实本轮规划复核、授权和原生开发角色")
    with launch_check(decision.task_id, "paths"):
        if not _checked_paths(allowed_paths):
            raise ValueError("开发范围不得为空")
    manager = parse_pilot_developer_plan(manager_report)
    if manager.task_id != decision.task_id or manager.status != "ready":
        raise ValueError("须提供本轮复核使用的项目经理规划回执")
    owner = get_pilot_owner()
    handoff = _verify_handoff(decision, manager, handoff)
    with launch_check(decision.task_id, "paths"):
        if allowed_paths != handoff.allowed_paths:
            raise PermissionError("开发认领的文件与宿主核准范围不符")
    verify_pilot_launch_settings(decision.task_id, direct=False)
    configure_llm_logging(get_development_settings().logging)
    run = PilotDeveloperRun(task_id=decision.task_id, call_id=uuid4().hex)
    scope = workspace_scope(_ROOT)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not has_recorded_submission(db, run.task_id, owner) or not _has_runs(db):
            raise PermissionError("无法核实本轮工作台复核和任务归属")
        with launch_check(run.task_id, "permission"):
            require_pilot_write_access(get_development_settings())
        _verify_handoff_paths(handoff)
        updated = db.execute(
            "UPDATE pilot_developer_runs SET state='claimed', call_id=?, allowed_paths=?, "
            "baseline_commit=? WHERE task_id=? AND state='approved' "
            "AND decision_digest=? AND manager_digest=?",
            (
                run.call_id,
                _PATHS.dump_json(allowed_paths).decode(),
                handoff.baseline_commit,
                run.task_id,
                _digest(decision),
                _digest(manager),
            ),
        )
        if updated.rowcount != 1:
            raise TaskConflictError("开发 Agent 缺少已核实的复核，或任务已接手")
        _save_requirements(db, handoff)
        _record_handoff_references(db, run, handoff)
        with launch_check(run.task_id, "workspace"):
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


def _require_developer_stage(
    db: sqlite3.Connection,
    run: PilotDeveloperRun,
    owner: str,
    scope: str,
    states: tuple[str, ...],
) -> tuple[str, str, str, str | None]:
    if not has_recorded_submission(db, run.task_id, owner) or not _has_runs(db):
        raise PermissionError("无法核实原开发 Agent 任务归属")
    row: tuple[str, str, str, str | None] | None = db.execute(
        "SELECT state, allowed_paths, baseline_commit, reported_paths "
        "FROM pilot_developer_runs WHERE task_id=? AND call_id=?",
        (run.task_id, run.call_id),
    ).fetchone()
    if row is None or row[0] not in states:
        raise TaskConflictError("开发 Agent 原调用或阶段无法核实")
    writer = db.execute(
        "SELECT request_id FROM workspace_writers WHERE scope=?", (scope,)
    ).fetchone()
    with launch_check(run.task_id, "workspace") if states == ("claimed",) else nullcontext():
        if writer != (run.task_id,):
            raise TaskConflictError("无法核实开发 Agent 的工作区占用")
    return row


def _verify_launch_paths(
    db: sqlite3.Connection, run: PilotDeveloperRun, paths_json: str, baseline_commit: str
) -> frozenset[str]:
    from .pilot_coverage import coverage_launch_paths

    with launch_check(run.task_id, "baseline"):
        _verify_handoff_head(baseline_commit)
    with launch_check(run.task_id, "paths"):
        paths = _read_launch_paths(db, run, paths_json)
        return coverage_launch_paths(db, run, baseline_commit, paths)


def _read_launch_paths(
    db: sqlite3.Connection, run: PilotDeveloperRun, paths_json: str
) -> frozenset[str]:
    paths = _checked_launch_paths(_PATHS.validate_json(paths_json, strict=True))
    if not paths:
        raise TaskConflictError("无法核实开发 Agent 的核准路径")
    if table_exists(db, "pilot_developer_handoffs"):
        handoff = db.execute(
            "SELECT entry_paths, caller_paths FROM pilot_developer_handoffs "
            "WHERE task_id=? AND call_id=?",
            (run.task_id, run.call_id),
        ).fetchone()
        if handoff is not None:
            _verify_handoff_references(
                _PATHS.validate_json(handoff[0], strict=True),
                _PATHS.validate_json(handoff[1], strict=True),
            )
    return paths


def verify_pilot_developer_launch(*, run: PilotDeveloperRun, authorized: bool) -> tuple[str, ...]:
    """原宿主在实际启动前复核已有认领，返回可交给该角色的核准文件。"""
    require_pilot_host()
    if not isinstance(run, PilotDeveloperRun):
        raise PermissionError("须核实本轮开发 Agent 的启动授权及原调用")
    with launch_check(run.task_id, "permission"):
        if authorized is not True:
            raise PermissionError("须核实本轮开发 Agent 的启动授权及原调用")
    verify_pilot_launch_settings(run.task_id, direct=False)
    owner = get_pilot_owner()
    scope = workspace_scope(_ROOT)
    with read_task_store() as db:
        if db is None:
            raise PermissionError("无法核实原开发 Agent 任务归属")
        _, paths_json, baseline, _ = _require_developer_stage(db, run, owner, scope, ("claimed",))
        return tuple(sorted(_verify_launch_paths(db, run, paths_json, baseline)))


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
    from .pilot_coverage import sign_coverage_revision, verify_coverage_report_paths
    from .pilot_repair import sign_pilot_repair_candidate
    from .pilot_review import verify_review_before_delivery
    from .pilot_tester import verify_tester_before_developer_transition

    require_pilot_host()
    if not isinstance(run, PilotDeveloperRun) or status not in _TRANSITIONS:
        raise ValueError("开发 Agent 阶段回执无效")
    if status == "started":
        from .pilot_native_run import require_verified_native_launch

        with launch_check(run.task_id, "settings"):
            require_verified_native_launch(run.task_id, "developer", run.call_id)
        verify_pilot_launch_settings(run.task_id, direct=False)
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
    settings = get_development_settings()
    configure_llm_logging(settings.logging)
    event = f"pilot.developer.{status}"
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if status == "started":
            with launch_check(run.task_id, "permission"):
                require_pilot_write_access(get_development_settings())
        stage, paths_json, baseline, reported_paths = _require_developer_stage(
            db, run, owner, scope, _TRANSITIONS[status]
        )
        if parsed is not None and stage != "started":
            raise TaskConflictError("开发 Agent 原调用尚未核实启动")
        allowed_paths = (
            _verify_launch_paths(db, run, paths_json, baseline)
            if status == "started"
            else _checked_paths(_PATHS.validate_json(paths_json, strict=True))
        )
        if changed and not changed <= allowed_paths:
            raise ValueError("开发回执包含核准范围外的文件")
        if changed and status in ("blocked", "failed"):
            verify_coverage_report_paths(db, run, changed)
        final_paths = None
        if status == "ready" and parsed is not None:
            coverage = sign_coverage_revision(
                db,
                run,
                baseline,
                allowed_paths,
                changed=changed,
                investigation=parsed.investigation,
            )
            final_paths = (
                tuple(sorted(coverage[1]))
                if coverage
                else sign_pilot_repair_candidate(
                    db, run, baseline, allowed_paths, changed, investigation=parsed.investigation
                )
            )
            if final_paths is None:
                final_paths = parsed.changed_paths
        if commit_id is not None:
            verified_paths = _verify_delivery_commit(baseline, commit_id)
            if reported_paths is None:
                raise TaskConflictError("无法核实已签收的开发回执文件")
            reported = _checked_paths(_PATHS.validate_json(reported_paths, strict=True))
            if verified_paths != reported or not verified_paths <= allowed_paths:
                raise ValueError("交付提交范围与已签收的开发回执不符")
        if status not in ("started", "ready"):
            verify_tester_before_developer_transition(db, run, commit_id)
        if status in ("completed", "failed"):
            from .pilot_codex import is_codex_candidate

            if status == "completed":
                verify_review_before_delivery(db, run)
            if is_codex_candidate(db, run.task_id):
                event = f"pilot.codex.{status}"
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
    log_pilot_stage(event, request_id=run.task_id)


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
