"""原桌面宿主将独立测试绑定到开发回执和仓库候选树。"""

from __future__ import annotations

import sqlite3
import stat
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from backend.config import get_development_settings
from workbench.agents.pilot_developer import PilotRunId
from workbench.agents.pilot_tester import (
    PilotCandidateTree,
    PilotCheckIds,
    PilotTesterReport,
    PilotTestResult,
)
from workbench.logger import configure_llm_logging
from workbench.logger.llm_log import PILOT_REQUEST_ID, log_pilot_stage
from workbench.monitor.backend.json_body import parse_unique_json

from . import pilot_developer as developer
from .confirm_delivery import _git_commit
from .intent.output_schema import parse_role_output
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .task_store import TaskConflictError, lock_task_store, read_task_store
from .workspace_write import workspace_scope

if TYPE_CHECKING:
    from .pilot_test_checks import PilotApprovedCheck

type TesterStage = Literal["started", "passed", "failed", "blocked", "interrupted"]
type TesterState = Literal["claimed", "started", "passed", "failed", "blocked", "interrupted"]
_TRANSITIONS: dict[TesterStage, tuple[str, ...]] = {
    "started": ("claimed",),
    "passed": ("started",),
    "failed": ("claimed", "started"),
    "blocked": ("started",),
    "interrupted": ("claimed", "started"),
}
_IDS = TypeAdapter(PilotCheckIds)
_RESULTS = TypeAdapter(tuple[PilotTestResult, ...])
_TREE = TypeAdapter(PilotCandidateTree)
_DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "--no-renames")


class PilotTesterRun(BaseModel):
    """原宿主传给测试角色的同号候选及批准检查。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    task_id: PilotRunId
    developer_call_id: PilotRunId
    call_id: PilotRunId
    candidate_tree: PilotCandidateTree
    check_ids: PilotCheckIds


class PilotTesterSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    run: PilotTesterRun
    state: TesterState
    results: tuple[PilotTestResult, ...] | None


class PilotTestRetry(BaseModel):
    """原宿主已核实退出与技术恢复的续测请求。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    blocked_call_id: PilotRunId
    execution_stopped: Literal[True]
    recovery_verified: Literal[True]


def require_pilot_tester(db: sqlite3.Connection, run: developer.PilotDeveloperRun) -> None:
    """在开发认领事务内登记门禁，既有开发记录无此行。"""
    db.execute("""CREATE TABLE IF NOT EXISTS pilot_tester_runs (
        task_id TEXT PRIMARY KEY NOT NULL REFERENCES pilot_developer_runs(task_id),
        developer_call_id TEXT NOT NULL UNIQUE REFERENCES pilot_developer_runs(call_id),
        call_id TEXT UNIQUE,
        candidate_tree TEXT,
        check_ids TEXT,
        state TEXT NOT NULL CHECK(state IN (
            'required', 'claimed', 'started', 'passed', 'failed', 'blocked', 'interrupted'
        )),
        results TEXT,
        CHECK((state='required' AND call_id IS NULL AND candidate_tree IS NULL
               AND check_ids IS NULL AND results IS NULL)
           OR (state<>'required' AND call_id IS NOT NULL
               AND candidate_tree IS NOT NULL AND check_ids IS NOT NULL))
    ) STRICT""")
    db.execute(
        "INSERT INTO pilot_tester_runs(task_id, developer_call_id, state) "
        "VALUES (?, ?, 'required') ON CONFLICT(task_id) DO NOTHING",
        (run.task_id, run.call_id),
    )


def _has_runs(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pilot_tester_runs'"
        ).fetchone()
        is not None
    )


def _read_run(db: sqlite3.Connection, task_id: str) -> PilotTesterSnapshot | None:
    if not _has_runs(db):
        return None
    row = db.execute(
        "SELECT developer_call_id, call_id, candidate_tree, check_ids, state, results "
        "FROM pilot_tester_runs WHERE task_id=? AND state<>'required'",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    return PilotTesterSnapshot(
        run=PilotTesterRun(
            task_id=task_id,
            developer_call_id=row[0],
            call_id=row[1],
            candidate_tree=row[2],
            check_ids=_IDS.validate_json(row[3], strict=True),
        ),
        state=row[4],
        results=_RESULTS.validate_json(row[5], strict=True) if row[5] is not None else None,
    )


def _ready_development(db: sqlite3.Connection, task_id: str, call_id: str) -> tuple[str, str]:
    if not has_recorded_submission(db, task_id, get_pilot_owner()) or not developer._has_runs(db):
        raise PermissionError("无法核实原开发任务归属")
    row = db.execute(
        "SELECT baseline_commit, reported_paths FROM pilot_developer_runs "
        "WHERE task_id=? AND call_id=? AND state='ready'",
        (task_id, call_id),
    ).fetchone()
    if row is None:
        raise TaskConflictError("只有原调用的开发待验收状态可以独立测试")
    writer = db.execute(
        "SELECT request_id FROM workspace_writers WHERE scope=?",
        (workspace_scope(developer._ROOT),),
    ).fetchone()
    if writer != (task_id,):
        raise TaskConflictError("无法核实原开发任务的工作区占用")
    return row[0], row[1]


def _git_paths(data: bytes) -> frozenset[str]:
    return frozenset(data.decode("utf-8").rstrip("\0").split("\0")) if data else frozenset()


def _check_file(root: Path, name: str) -> None:
    path = root
    parts = name.split("/")
    for part in parts[:-1]:
        path /= part
        if not path.exists() and not path.is_symlink():
            return
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or path.resolve() != path or path.is_junction():
            raise ValueError("测试候选包含不支持的目录路径")
    try:
        info = (path / parts[-1]).lstat()
    except FileNotFoundError:
        return
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("测试候选只接受普通文件")


def _candidate_tree(
    db: sqlite3.Connection,
    task_id: PilotRunId,
    call_id: PilotRunId,
    baseline: str,
    reported: str,
) -> str:
    """按被核对的开发调用选择候选规则，包括作为下一轮返修起点时。"""
    from .pilot_repair import _has_repairs

    repair = None
    if _has_repairs(db):
        repair = db.execute(
            "SELECT allowed_paths FROM pilot_repair_runs "
            "WHERE task_id=? AND repair_call_id=? AND state='claimed'",
            (task_id, call_id),
        ).fetchone()
    allowed = (
        developer._checked_paths(developer._PATHS.validate_json(repair[0], strict=True))
        if repair is not None
        else None
    )
    paths = developer._checked_paths(developer._PATHS.validate_json(reported, strict=True))
    tree, _ = _snapshot_candidate(baseline, expected_paths=paths, allowed_paths=allowed)
    return tree


def _snapshot_candidate(
    baseline: str,
    *,
    expected_paths: frozenset[str] | None = None,
    allowed_paths: frozenset[str] | None = None,
) -> tuple[str, frozenset[str]]:
    root = developer._ROOT
    git_dir = root / ".git"
    if (
        root.resolve() != root
        or not git_dir.is_dir()
        or git_dir.resolve() != git_dir
        or developer._current_commit() != baseline
    ):
        raise ValueError("测试候选须位于原仓库与开发基线")
    repo = ("--git-dir", str(git_dir), "--work-tree", str(root), "--literal-pathspecs")
    # 清除仓库过滤器命令，避免 Git 比对工作树时执行外部过滤器。
    filters = _git_commit(
        *repo, "config", "--name-only", "-z", "--get-regexp", r"^filter\.", root=root
    )
    if filters.returncode not in (0, 1):
        raise ValueError("无法核实 Git 文件过滤配置")
    filter_keys = _git_paths(filters.stdout)
    if any("=" in key for key in filter_keys):
        raise ValueError("无法安全停用 Git 文件过滤器")
    filter_overrides = tuple(
        part
        for key in sorted(filter_keys)
        if key.rsplit(".", 1)[-1] in {"clean", "smudge", "process", "required"}
        for part in ("-c", f"{key}={'false' if key.endswith('.required') else ''}")
    )
    with TemporaryDirectory(prefix="jobpilot-pilot-tree-") as scratch:
        index = Path(scratch) / "index"
        git_options = (
            *repo,
            *filter_overrides,
            "-c",
            f"core.hooksPath={scratch}",
            "-c",
            "core.sparseCheckout=false",
            "-c",
            "index.sparse=false",
        )

        def read_git(*args: str, temporary: bool = False) -> bytes:
            result = _git_commit(
                *git_options, *args, root=root, index_file=index if temporary else None
            )
            if result.returncode:
                raise ValueError("无法核实原仓库的测试候选")
            return result.stdout

        read_git("read-tree", baseline, temporary=True)
        tracked = read_git(*_DIFF, "--name-only", "-z", baseline, "--", temporary=True)
        staged = read_git(*_DIFF, "--cached", "--name-only", "-z", baseline, "--")
        others = read_git("ls-files", "--others", "--exclude-standard", "-z", temporary=True)
        paths = _git_paths(tracked) | _git_paths(others)
        observed_paths = paths | _git_paths(staged)
        if allowed_paths is None:
            paths = observed_paths
        elif not observed_paths <= allowed_paths:
            raise ValueError("返修候选包含核准范围外的文件")
        if expected_paths is not None and paths != expected_paths:
            raise ValueError("工作树变更范围与开发回执不符")
        if not paths:
            raise ValueError("测试候选缺少开发变更")
        names = sorted(paths)
        for name in names:
            _check_file(root, name)
        attributes = read_git("check-attr", "-z", "filter", "--", *names).split(b"\0")
        if any(value not in {b"unspecified", b"unset"} for value in attributes[2::3]):
            raise ValueError("测试候选包含 Git 过滤文件")
        original = read_git("ls-tree", "-z", baseline, "--", *names)
        if any(not item.startswith(b"100") for item in original.split(b"\0") if item):
            raise ValueError("测试候选基线包含不支持的 Git 文件类型")
        read_git("add", "-A", "--", *names, temporary=True)
        tree = _TREE.validate_python(read_git("write-tree", temporary=True).decode("ascii").strip())
        changed = read_git(*_DIFF, "--name-only", "-z", baseline, tree, "--", temporary=True)
        if _git_paths(changed) != paths or developer._current_commit() != baseline:
            raise ValueError("测试候选树与开发回执或基线不符")
        return tree, paths


def _changed_tree_paths(before: PilotCandidateTree, after: PilotCandidateTree) -> frozenset[str]:
    result = _git_commit(
        *_DIFF,
        "--name-only",
        "-z",
        _TREE.validate_python(before),
        _TREE.validate_python(after),
        "--",
        root=developer._ROOT,
    )
    if result.returncode:
        raise ValueError("无法核实返修候选树的变更路径")
    return _git_paths(result.stdout)


def _require_test_launch(
    developer_run: developer.PilotDeveloperRun, authorized: bool, role_available: bool
) -> None:
    require_pilot_host()
    if (
        authorized is not True
        or role_available is not True
        or not isinstance(developer_run, developer.PilotDeveloperRun)
    ):
        raise ValueError("须核实原开发编号、测试授权和原生测试角色")


def _configure_test_launch() -> None:
    settings = get_development_settings()
    if not settings.enabled:
        raise PermissionError("工作台开发调用未启用")
    configure_llm_logging(settings.logging)


def claim_pilot_tester(
    *,
    developer_run: developer.PilotDeveloperRun,
    check_ids: PilotCheckIds,
    authorized: bool,
    role_available: bool,
    preflight_tree: str | None = None,
) -> PilotTesterRun:
    """原宿主核对独立角色和检查授权后认领一次，工作区仍由原任务占用。"""
    from .pilot_repair import require_pilot_repair_checks

    _require_test_launch(developer_run, authorized, role_available)
    _IDS.validate_python(check_ids, strict=True)
    if len(set(check_ids)) != len(check_ids):
        raise ValueError("批准的测试检查编号重复")
    _configure_test_launch()
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        baseline, reported = _ready_development(db, developer_run.task_id, developer_run.call_id)
        require_pilot_tester(db, developer_run)
        existing = db.execute(
            "SELECT state FROM pilot_tester_runs WHERE task_id=? AND developer_call_id=?",
            (developer_run.task_id, developer_run.call_id),
        ).fetchone()
        if existing != ("required",):
            raise TaskConflictError("原任务已认领测试 Agent")
        run = PilotTesterRun(
            task_id=developer_run.task_id,
            developer_call_id=developer_run.call_id,
            call_id=uuid4().hex,
            candidate_tree=_candidate_tree(
                db, developer_run.task_id, developer_run.call_id, baseline, reported
            ),
            check_ids=check_ids,
        )
        if preflight_tree is not None and run.candidate_tree != preflight_tree:
            raise TaskConflictError("候选与前置检查版本不一致")
        require_pilot_repair_checks(db, developer_run, check_ids, run.candidate_tree)
        db.execute(
            "UPDATE pilot_tester_runs SET call_id=?, candidate_tree=?, check_ids=?, "
            "state='claimed' WHERE task_id=? AND developer_call_id=?",
            (
                run.call_id,
                run.candidate_tree,
                _IDS.dump_json(check_ids).decode(),
                run.task_id,
                run.developer_call_id,
            ),
        )
    log_pilot_stage("pilot.tester.claimed", request_id=run.task_id)
    return run


def _blocked_test_for_retry(
    db: sqlite3.Connection, developer_run: developer.PilotDeveloperRun, retry: PilotTestRetry
) -> PilotTesterSnapshot:
    previous = _read_run(db, developer_run.task_id)
    if (
        previous is None
        or previous.state != "blocked"
        or previous.run.call_id != retry.blocked_call_id
        or previous.run.developer_call_id != developer_run.call_id
    ):
        raise TaskConflictError("无法核实同一开发候选的原独测受阻调用")
    return previous


def claim_pilot_test_retry(
    *,
    developer_run: developer.PilotDeveloperRun,
    checks: Sequence[PilotApprovedCheck],
    retry: PilotTestRetry,
    authorized: bool,
    role_available: bool,
) -> PilotTesterRun:
    """在原候选不变时留存技术受阻回执，认领一次新独测调用。"""
    from .pilot_test_checks import verify_pilot_test_retry_plan

    _require_test_launch(developer_run, authorized, role_available)
    if (
        not isinstance(retry, PilotTestRetry)
        or retry.execution_stopped is not True
        or retry.recovery_verified is not True
    ):
        raise ValueError("续测须核实原调用已结束并确认技术恢复")
    _configure_test_launch()
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        baseline, reported = _ready_development(db, developer_run.task_id, developer_run.call_id)
        previous = _blocked_test_for_retry(db, developer_run, retry)
        if (
            _candidate_tree(db, developer_run.task_id, developer_run.call_id, baseline, reported)
            != previous.run.candidate_tree
        ):
            raise TaskConflictError("原独测候选内容已变化")
        attempt_digest = verify_pilot_test_retry_plan(db, previous, checks)
        run = previous.run.model_copy(update={"call_id": uuid4().hex})
        db.execute("""CREATE TABLE IF NOT EXISTS pilot_test_retries (
            developer_call_id TEXT PRIMARY KEY NOT NULL,
            task_id TEXT NOT NULL REFERENCES pilot_developer_runs(task_id),
            retry_call_id TEXT NOT NULL UNIQUE,
            original_snapshot TEXT NOT NULL,
            attempt_digest BLOB NOT NULL CHECK(length(attempt_digest)=32)
        ) STRICT""")
        stored = db.execute(
            "INSERT INTO pilot_test_retries VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(developer_call_id) DO NOTHING",
            (
                run.developer_call_id,
                run.task_id,
                run.call_id,
                previous.model_dump_json(),
                attempt_digest,
            ),
        )
        if stored.rowcount != 1:
            raise TaskConflictError("原开发候选已认领技术续测")
        db.execute(
            "UPDATE pilot_tester_runs SET call_id=?, state='claimed', results=NULL "
            "WHERE task_id=? AND call_id=?",
            (run.call_id, run.task_id, previous.run.call_id),
        )
    log_pilot_stage("pilot.tester.retry_claimed", request_id=run.task_id)
    return run


def _read_pilot_test_retry(
    db: sqlite3.Connection, run: PilotTesterRun
) -> tuple[PilotTesterSnapshot, bytes] | None:
    if (
        db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pilot_test_retries'"
        ).fetchone()
        is None
    ):
        return None
    row = db.execute(
        "SELECT original_snapshot, attempt_digest FROM pilot_test_retries "
        "WHERE task_id=? AND developer_call_id=? AND retry_call_id=?",
        (run.task_id, run.developer_call_id, run.call_id),
    ).fetchone()
    if row is None:
        return None
    snapshot = PilotTesterSnapshot.model_validate_json(row[0])
    if (
        snapshot.state != "blocked"
        or snapshot.run.model_copy(update={"call_id": run.call_id}) != run
    ):
        raise TaskConflictError("续测调用与存档的原独测候选不一致")
    return snapshot, row[1]


def read_pilot_test_retry(run: PilotTesterRun) -> tuple[PilotTesterSnapshot, bytes] | None:
    """原宿主只读回查同候选续测对应的旧证据和批准清单摘要。"""
    require_pilot_host()
    if not isinstance(run, PilotTesterRun):
        raise ValueError("须提供续测调用")
    owner = get_pilot_owner()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, run.task_id, owner):
            raise PermissionError("无法核实原测试宿主")
        return _read_pilot_test_retry(db, run)


def find_pilot_tester_run(*, task_id: str) -> PilotTesterSnapshot | None:
    """只读回查原任务已认领的调用与逐项结果。"""
    require_pilot_host()
    if not isinstance(task_id, str) or not PILOT_REQUEST_ID.fullmatch(task_id):
        raise ValueError("须提供完整的工作台任务编号")
    owner = get_pilot_owner()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, task_id, owner):
            return None
        return _read_run(db, task_id)


def verify_pilot_tester_candidate(
    run: PilotTesterRun, *, owner: str, state: Literal["claimed", "started"]
) -> None:
    """供原宿主在准备信箱及每项检查前后验证当前调用与工作树。"""
    require_pilot_host()
    if get_pilot_owner() != owner:
        raise PermissionError("无法核实原测试宿主")
    with read_task_store() as db:
        stored = _read_run(db, run.task_id) if db is not None else None
        if db is None or stored is None or stored.run != run or stored.state != state:
            raise TaskConflictError("无法核实原测试 Agent 调用或阶段")
        baseline, reported = _ready_development(db, run.task_id, run.developer_call_id)
        if (
            _candidate_tree(db, run.task_id, run.developer_call_id, baseline, reported)
            != run.candidate_tree
        ):
            raise ValueError("测试候选内容已变化")


def _verify_report(
    run: PilotTesterRun,
    status: TesterStage,
    report: str,
    verified_results: tuple[PilotTestResult, ...] | None,
) -> tuple[PilotTestResult, ...]:
    if not isinstance(report, str) or len(report) > 16_384:
        raise ValueError("原生测试回执格式无效")
    try:
        parse_unique_json(report)
        parsed = parse_role_output(PilotTesterReport, report)
    except (ValueError, RecursionError):
        raise ValueError("原生测试回执格式无效") from None
    if (
        parsed.task_id,
        parsed.developer_call_id,
        parsed.call_id,
        parsed.candidate_tree,
        parsed.status,
    ) != (run.task_id, run.developer_call_id, run.call_id, run.candidate_tree, status):
        raise ValueError("测试回执编号、候选树或阶段不一致")
    results = {item.check_id: item.outcome for item in parsed.results}
    if not results.keys() <= set(run.check_ids) or (
        status == "passed" and results.keys() != set(run.check_ids)
    ):
        raise ValueError("测试回执与批准检查范围不符")
    try:
        verified = _RESULTS.validate_python(verified_results, strict=True)
    except ValidationError:
        raise ValueError("须核实本次原生调用的逐项实际检查结果") from None
    if (
        len(verified) != len(parsed.results)
        or {item.check_id: item.outcome for item in verified} != results
    ):
        raise ValueError("须核实本次原生调用的逐项实际检查结果")
    return verified


def record_pilot_tester_stage(
    *,
    run: PilotTesterRun,
    status: TesterStage,
    report: str | None = None,
    execution_stopped: bool = False,
    report_origin_verified: bool = False,
    verified_results: tuple[PilotTestResult, ...] | None = None,
) -> None:
    """独立测试宿主按原生句柄、实际逐项工具证据及已退出状态记账。"""
    from .pilot_repair import is_last_pilot_repair

    require_pilot_host()
    if not isinstance(run, PilotTesterRun) or status not in _TRANSITIONS:
        raise ValueError("测试 Agent 阶段回执无效")
    if status == "started":
        from .pilot_native_run import require_verified_native_launch

        require_verified_native_launch(run.task_id, "tester", run.call_id)
    if status != "started" and execution_stopped is not True:
        raise ValueError("须先核实测试 Agent 及其子进程已结束")
    if report is None and (
        status in ("passed", "blocked") or report_origin_verified or verified_results is not None
    ):
        raise ValueError("此阶段缺少原生测试回执")
    results = None
    if report is not None:
        if status not in ("passed", "failed", "blocked") or report_origin_verified is not True:
            raise ValueError("须核实原生测试回执来源与终态")
        results = _verify_report(run, status, report, verified_results)
    configure_llm_logging(get_development_settings().logging)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        baseline, reported = _ready_development(db, run.task_id, run.developer_call_id)
        stored = _read_run(db, run.task_id)
        if stored is None or stored.run != run or stored.state not in _TRANSITIONS[status]:
            raise TaskConflictError("无法核实原测试 Agent 调用或阶段")
        if report is not None and stored.state != "started":
            raise TaskConflictError("测试 Agent 原调用尚未核实启动")
        retry_evidence = _read_pilot_test_retry(db, run) if results is not None else None
        if retry_evidence is not None and results is not None:
            carried = {
                item.check_id: item
                for item in retry_evidence[0].results or ()
                if item.outcome == "passed"
            }
            if any(item != carried.get(item.check_id, item) for item in results):
                raise ValueError("续测回执与原已通过的逐项证据不一致")
        if (
            status in ("started", "passed")
            and _candidate_tree(db, run.task_id, run.developer_call_id, baseline, reported)
            != run.candidate_tree
        ):
            raise ValueError("测试候选内容已变化")
        db.execute(
            "UPDATE pilot_tester_runs SET state=?, results=? WHERE task_id=? AND call_id=?",
            (
                status,
                _RESULTS.dump_json(results).decode() if results is not None else None,
                run.task_id,
                run.call_id,
            ),
        )
        exhausted = (
            status == "failed"
            and any(item.outcome == "failed" for item in results or ())
            and is_last_pilot_repair(
                db, developer.PilotDeveloperRun(task_id=run.task_id, call_id=run.developer_call_id)
            )
        )
    log_pilot_stage(f"pilot.tester.{status}", request_id=run.task_id)
    if exhausted:
        log_pilot_stage("pilot.repair.exhausted", request_id=run.task_id)


def verify_tester_before_developer_transition(
    db: sqlite3.Connection,
    run: developer.PilotDeveloperRun,
    commit_id: str | None,
) -> None:
    if not _has_runs(db):
        return
    row = db.execute(
        "SELECT state, candidate_tree FROM pilot_tester_runs "
        "WHERE task_id=? AND developer_call_id=?",
        (run.task_id, run.call_id),
    ).fetchone()
    if row is None:
        return
    state, candidate_tree = row
    if state in ("claimed", "started"):
        raise TaskConflictError("独立测试尚未核实结束，保留工作区占用")
    if commit_id is not None:
        if state != "passed":
            raise ValueError("交付须有同号原生独立测试通过回执")
        tree = _git_commit("rev-parse", "--verify", f"{commit_id}^{{tree}}", root=developer._ROOT)
        if tree.returncode or tree.stdout.strip() != candidate_tree.encode("ascii"):
            raise ValueError("交付提交内容与独立测试候选树不符")


def stop_pilot_tester_on_release(db: sqlite3.Connection, task_id: str) -> bool:
    """仅在原开发任务成功核实人工停机后，同事务结束测试占用。"""
    return (
        _has_runs(db)
        and db.execute(
            "UPDATE pilot_tester_runs SET state='interrupted' WHERE task_id=? "
            "AND state IN ('claimed', 'started')",
            (task_id,),
        ).rowcount
        == 1
    )
