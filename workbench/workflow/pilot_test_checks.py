"""宿主独测会话与只投递固定检查 ID 的角色入口。"""

import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from contextvars import copy_context
from dataclasses import dataclass, replace
from pathlib import Path
from subprocess import SubprocessError
from threading import Event, Lock, Thread
from time import monotonic, sleep
from typing import Literal, LiteralString
from uuid import uuid4

from workbench.agents.pilot_scenarios import PilotAssertion, PilotScenario
from workbench.agents.pilot_tester import PilotTestReason, PilotTestResult
from workbench.logger.llm_log import log_pilot_stage
from workbench.tools import check_tools
from workbench.tools.frontend_check import verify_frontend
from workbench.tools.tool_reply import _check_frontend
from workbench.tools.tool_scope import ToolError

from . import pilot_developer
from .confirm_delivery import _git_commit
from .pilot_submissions import (
    get_pilot_owner,
    has_recorded_submission,
    require_pilot_host,
    requires_scenarios,
)
from .pilot_tester import (
    _RESULTS,
    PilotTesterRun,
    PilotTesterSnapshot,
    _bind_progress,
    _progress_digest,
    _read_progress,
    _read_run,
    _ready_development,
    read_pilot_test_retry,
    verify_pilot_tester_candidate,
)
from .task_store import TaskConflictError, lock_task_store, read_task_store, table_exists

type CheckOperation = Literal[
    "pytest", "ruff", "mypy", "frontend_tests", "frontend_types", "frontend_build"
]
type Outcome = Literal["passed", "failed", "unverified"]
_OUTCOMES: tuple[Outcome, ...] = ("passed", "failed", "unverified")
_SESSION = re.compile(r"pilot-(checks|sandbox)-[0-9a-f]{32}")
_CHECK_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
_PYTHON = {
    "pytest": check_tools.run_tests,
    "ruff": check_tools.run_lint,
    "mypy": check_tools.type_check,
}
_FRONTEND = {"frontend_tests": "tests", "frontend_types": "types", "frontend_build": "build"}
_POLL_SECONDS = 0.05
_REPLY_SECONDS = 240
_MAX_CHECK_TIMEOUT_SECONDS = 220
_SESSION_SECONDS = 3600
_MAX_MAILBOX_ENTRIES = 160
_SESSION_LOCK = Lock()
_OPEN_RUNS: set[str] = set()
PILOT_CHECK_COMMAND = (
    "uv",
    "run",
    "--locked",
    "--no-cache",
    "--no-sync",
    "python",
    "-m",
    "workbench.workflow.pilot_test_checks",
)


@dataclass(frozen=True, slots=True)
class PilotApprovedCheck:
    """由宿主指定一次检查的 ID、固定操作与精确 Python 目标。"""

    check_id: str
    operation: CheckOperation
    targets: tuple[str, ...] = ()
    timeout_seconds: int | None = None
    before_tester_claim: bool = False
    acceptance: tuple[str, ...] = ()
    scenarios: tuple[PilotScenario, ...] = ()
    assertions: tuple[PilotAssertion, ...] = ()


def _stored_check_manifest(db: sqlite3.Connection, task_id: str) -> tuple[bytes] | None:
    if not table_exists(db, "pilot_test_check_manifests"):
        return None
    row: tuple[bytes] | None = db.execute(
        "SELECT digest FROM pilot_test_check_manifests WHERE task_id=?", (task_id,)
    ).fetchone()
    return row


def require_pilot_check_manifest(db: sqlite3.Connection, task_id: str) -> None:
    """返修只接收首次独测时已锁定实际操作和目标的请求。"""
    if _stored_check_manifest(db, task_id) is None:
        raise TaskConflictError("缺少原独测的固定检查清单，无法核实返修复验范围")


def _check_manifest(approved: tuple[PilotApprovedCheck, ...]) -> bytes:
    canonical = [(check.check_id, check.operation, check.targets) for check in approved]
    early_checks = [check.check_id for check in approved if check.before_tester_claim]
    manifest: object = (canonical, early_checks) if early_checks else canonical
    if any(check.acceptance for check in approved):
        manifest = (manifest, [check.acceptance for check in approved])
    if any(check.scenarios for check in approved):
        manifest = (
            manifest,
            [[case.model_dump() for case in check.scenarios] for check in approved],
        )
    if any(check.assertions for check in approved):
        manifest = (manifest, [[a.model_dump() for a in c.assertions] for c in approved])
    return hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode()).digest()


def _require_matching_manifest(db: sqlite3.Connection, task_id: str, digest: bytes) -> None:
    if db.execute(
        "SELECT digest FROM pilot_test_check_manifests WHERE task_id=?", (task_id,)
    ).fetchone() != (digest,):
        raise TaskConflictError("复验的检查编号、操作或目标与首次独测不一致")


def verify_preflight_check_plan(
    db: sqlite3.Connection, task_id: str, checks: tuple[PilotApprovedCheck, ...]
) -> None:
    original = _stored_check_manifest(db, task_id)
    if original is not None and original != (_check_manifest(checks),):
        raise TaskConflictError("认领前检查与原任务的固定检查清单不一致")


def _effective_timeout(check: PilotApprovedCheck) -> int | None:
    if check.operation not in _PYTHON:
        return None
    return (
        check_tools.DEFAULT_PYTHON_CHECK_TIMEOUT_SECONDS
        if check.timeout_seconds is None
        else check.timeout_seconds
    )


def _budget_digest(manifest: bytes, budgets: list[int | None]) -> bytes:
    return hashlib.sha256(manifest + json.dumps(budgets).encode()).digest()


def _retry_budget_digest(approved: tuple[PilotApprovedCheck, ...]) -> bytes:
    budgets = [_effective_timeout(check) for check in approved]
    return _budget_digest(_check_manifest(approved), budgets)


def verify_result_budget(
    db: sqlite3.Connection,
    run: PilotTesterRun,
    results: tuple[PilotTestResult, ...],
    progress: tuple[bytes, tuple[PilotTestResult, ...] | None] | None,
) -> None:
    """签收和回读均按原检查顺序重算实际预算，旧版未绑定的记录沿用原门禁。"""
    if requires_scenarios(db, run.task_id) and (progress is None or progress[1] != results):
        raise TaskConflictError("缺少本轮已激活信箱的对应逐项证据")
    if progress is None:
        return
    budget, saved = progress
    by_id = {item.check_id: item.timeout_seconds for item in results}
    if by_id.keys() != set(run.check_ids):
        # 部分结果只有在执行时已逐项核实且与信箱进度完全一致，才有预算依据。
        if results == saved:
            return
        raise TaskConflictError("缺少完整逐项证据，无法核实原检查预算")
    manifest = _stored_check_manifest(db, run.task_id)
    budgets = [by_id[check_id] for check_id in run.check_ids]
    if manifest is None or budget != _budget_digest(manifest[0], budgets):
        raise TaskConflictError("独测回执的逐项时限与绑定的检查预算不符")


def verify_pilot_test_retry_plan(
    db: sqlite3.Connection,
    previous: PilotTesterSnapshot,
    checks: Sequence[PilotApprovedCheck],
) -> bytes:
    """核实原完整范围及每项预算并封存本次续测执行参数。"""
    approved = _validate_checks(pilot_developer._ROOT, previous.run.check_ids, checks)
    require_pilot_check_manifest(db, previous.run.task_id)
    _require_matching_manifest(db, previous.run.task_id, _check_manifest(approved))
    recovering = previous.state in ("claimed", "started")
    if recovering:
        with _SESSION_LOCK:
            if previous.run.task_id in _OPEN_RUNS:
                raise TaskConflictError("原检查信箱尚未关闭")
    elif previous.state != "blocked" or previous.results is None:
        raise TaskConflictError("须提供受阻独测的完整实际逐项结果")
    recorded = previous.results or ()
    results = {result.check_id: result for result in recorded}
    if (
        len(recorded) != len(results)
        or not results.keys() <= set(previous.run.check_ids)
        or (not recovering and len(results) != len(approved))
    ):
        raise TaskConflictError("原独测缺少完整逐项证据")
    original = list(approved)
    has_retry = False
    for index, check in enumerate(approved):
        result = results.get(check.check_id)
        if result is None:
            continue
        timeout = _effective_timeout(check)
        if result.outcome == "failed" and not recovering:
            raise TaskConflictError("原独测有已确认失败，应按代码缺陷处理")
        if result.outcome == "unverified":
            has_retry = True
            if result.reason == "timeout":
                if (
                    timeout is None
                    or result.timeout_seconds is None
                    or timeout <= result.timeout_seconds
                ):
                    raise TaskConflictError("超时检查须核实更高的批准时限")
                original[index] = replace(check, timeout_seconds=result.timeout_seconds)
                continue
            if result.reason not in ("tool_unavailable", "stream_interrupted"):
                raise TaskConflictError("原检查缺少可续测的技术诊断")
        if timeout != result.timeout_seconds:
            raise TaskConflictError("仅已超时的检查可以提高批准时限")
    if not recovering and not has_retry:
        raise TaskConflictError("原独测没有可续测的受阻检查")
    # 宿主可在信箱外核实受阻回执，即使没有逐项进度也须核对已绑定的原预算。
    saved = _read_progress(db, previous.run)
    if saved is None:
        if recovering and previous.results is not None:
            raise TaskConflictError("旧调用没有可核实的逐项证据")
    elif saved[0] != _retry_budget_digest(tuple(original)) or (
        (recovering or saved[1] is not None) and saved[1] != previous.results
    ):
        raise TaskConflictError("恢复清单、预算或已保存进度与原独测不符")
    return _retry_budget_digest(approved)


def verify_pilot_check_plan(run: PilotTesterRun, checks: Sequence[PilotApprovedCheck]) -> None:
    """复用任何签收结果前，确认原宿主、调用、固定检查计划和预算。"""
    require_pilot_host()
    owner = get_pilot_owner()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, run.task_id, owner):
            raise PermissionError("无法确认原独测宿主")
        active = _read_run(db, run.task_id)
        if (
            active is None
            or active.run != run
            or active.state not in ("failed", "passed", "blocked")
        ):
            raise TaskConflictError("无法核对当前的独测回执")
        require_pilot_check_manifest(db, run.task_id)
        approved = _validate_checks(pilot_developer._ROOT, run.check_ids, checks)
        _require_matching_manifest(db, run.task_id, _check_manifest(approved))
        saved = _read_progress(db, run)
        if not saved or saved[0] != _retry_budget_digest(approved):
            raise TaskConflictError("复用已签收独测时须保留原检查预算")


def bind_check_plan(
    db: sqlite3.Connection, task_id: str, approved: tuple[PilotApprovedCheck, ...]
) -> None:
    from .pilot_acceptance import check_coverage

    digest = _check_manifest(approved)
    db.execute("""CREATE TABLE IF NOT EXISTS pilot_test_check_manifests (
        task_id TEXT PRIMARY KEY NOT NULL REFERENCES pilot_submissions(task_id),
        digest BLOB NOT NULL
    ) STRICT""")
    db.execute(
        "INSERT INTO pilot_test_check_manifests VALUES (?, ?) ON CONFLICT(task_id) DO NOTHING",
        (task_id, digest),
    )
    _require_matching_manifest(db, task_id, digest)
    check_coverage(db, task_id, approved, bind=True)


def _bind_approved_checks(run: PilotTesterRun, approved: tuple[PilotApprovedCheck, ...]) -> None:
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        active = _read_run(db, run.task_id)
        if active is None or active.run != run or active.state != "claimed":
            raise TaskConflictError("固定检查清单须关联当前已认领的独测")
        bind_check_plan(db, run.task_id, approved)
        _bind_progress(db, run, _retry_budget_digest(approved))


def _plain_directory(info: os.stat_result) -> bool:
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


@contextmanager
def _open_directory(path: Path, parent: int | None = None) -> Iterator[int | None]:
    if sys.platform == "win32":
        # 保持目录句柄且不分享删除权，文件操作期间父目录不能被重命名或替换。
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        create.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close.restype = wintypes.BOOL
        share_read_and_write = 0x1 | 0x2
        open_existing = 3
        open_directory_without_following = 0x02000000 | 0x00200000
        handle = create(
            str(path),
            0,
            share_read_and_write,
            None,
            open_existing,
            open_directory_without_following,
            None,
        )
        if handle is None or handle == ctypes.c_void_p(-1).value:
            raise OSError("检查信箱目录不可用")
        try:
            if not _plain_directory(path.lstat()) or path.resolve() != path:
                raise OSError("检查信箱目录无效")
            yield None
        finally:
            close(handle)
        return

    descriptor = os.open(
        path if parent is None else path.name,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        dir_fd=parent,
    )
    try:
        if not _plain_directory(os.fstat(descriptor)) or path.resolve() != path:
            raise OSError("检查信箱目录无效")
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _mailbox_parent(
    root: Path, *, sandbox: bool = False, create: bool = False
) -> Iterator[tuple[Path, int | None]]:
    with ExitStack() as stack:
        directory = root
        descriptor = stack.enter_context(_open_directory(directory))
        for name in ("output", "tests" if sandbox else "temp"):
            directory /= name
            if create:
                try:
                    os.mkdir(directory if descriptor is None else name, dir_fd=descriptor)
                except FileExistsError:
                    pass
            descriptor = stack.enter_context(_open_directory(directory, descriptor))
        yield directory, descriptor


def _marker(path: Path, descriptor: int | None, name: str) -> bool:
    try:
        info = os.stat(
            path / name if descriptor is None else name, dir_fd=descriptor, follow_symlinks=False
        )
    except FileNotFoundError:
        return False
    valid = (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_size == 0
        and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )
    return valid and (descriptor is not None or (path / name).resolve(strict=True).name == name)


def _write_marker(path: Path, descriptor: int | None, name: str) -> None:
    os.close(
        os.open(
            path / name if descriptor is None else name,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            mode=0o600,
            dir_fd=descriptor,
        )
    )


def _clean_mailbox(path: Path, parent: int | None, identity: os.stat_result) -> None:
    try:
        with _open_directory(path, parent) as descriptor:
            info = path.lstat() if descriptor is None else os.fstat(descriptor)
            if not os.path.samestat(info, identity):
                raise OSError
            with os.scandir(path if descriptor is None else descriptor) as entries:
                for index, entry in enumerate(entries):
                    if index >= _MAX_MAILBOX_ENTRIES:
                        raise OSError
                    os.unlink(
                        path / entry.name if descriptor is None else entry.name, dir_fd=descriptor
                    )
        item = path if parent is None else path.name
        if not os.path.samestat(os.stat(item, dir_fd=parent, follow_symlinks=False), identity):
            raise OSError
        os.rmdir(item, dir_fd=parent)
    except OSError:
        raise OSError("检查信箱未能安全清理") from None


def _validate_checks(
    root: Path, check_ids: tuple[str, ...], checks: Sequence[PilotApprovedCheck]
) -> tuple[PilotApprovedCheck, ...]:
    approved = tuple(checks)
    ids = tuple(check.check_id for check in approved)
    if ids != check_ids or len(set(ids)) != len(ids):
        raise ValueError("检查清单须与原调用的批准编号及顺序一致")
    if sum(check.before_tester_claim is True for check in approved) > 3:
        raise ValueError("正式认领前最多执行三个已批准的关键检查")
    for check in approved:
        if not _CHECK_ID.fullmatch(check.check_id) or not isinstance(check.targets, tuple):
            raise ValueError("批准检查格式无效")
        if check.timeout_seconds is not None and (
            check.operation not in _PYTHON
            or type(check.timeout_seconds) is not int
            or not 1 <= check.timeout_seconds <= _MAX_CHECK_TIMEOUT_SECONDS
        ):
            raise ValueError("只可为固定 Python 检查批准 1 至 220 秒的时限")
        if type(check.before_tester_claim) is not bool or (
            check.before_tester_claim
            and (
                check.operation != "pytest"
                or len(check.targets) != 1
                or "::" not in check.targets[0]
            )
        ):
            raise ValueError("认领前检查须使用已批准的单个 pytest 用例")
        if check.operation in _PYTHON:
            try:
                targets = tuple(
                    check_tools.iter_check_targets(
                        root, list(check.targets), is_test=check.operation == "pytest"
                    )
                )
            except ToolError:
                raise ValueError("批准检查目标无效") from None
            if targets != check.targets:
                raise ValueError("批准检查须指定规范、无重复的目标")
        elif check.operation not in _FRONTEND or check.targets:
            raise ValueError("批准检查操作或目标无效")
    return approved


def _check_outcome(root: Path, check: PilotApprovedCheck) -> Outcome:
    if step := _FRONTEND.get(check.operation):
        _check_frontend(verify_frontend(root, step=step), step)
        return "passed"
    with check_tools.use_host_python_check_timeout(check.timeout_seconds):
        reply = _PYTHON[check.operation](root, list(check.targets))
    targets = ", ".join(check.targets)
    if check.operation == "pytest":
        prefix = f"{targets}: "
        # 混合跳过、xfailed、xpassed 和 deselect 均无法证明整项覆盖。
        return (
            "passed"
            if reply.startswith(prefix)
            and re.fullmatch(r"[1-9][0-9]* passed", reply[len(prefix) :])
            else "unverified"
        )
    return "passed" if reply == f"{check.operation} OK: {targets}" else "unverified"


def _fixed_tool_failure(
    check: PilotApprovedCheck, error: ToolError
) -> tuple[Outcome, PilotTestReason | None]:
    if isinstance(error, check_tools.CheckStreamError):
        return "unverified", "stream_interrupted"
    if error.code == "timeout":
        return "unverified", "timeout"
    if error.code == "unavailable":
        return "unverified", "tool_unavailable"
    failure_codes = (1, 2) if check.operation == "frontend_types" else (1,)
    if error.code != "check_failed" or error.exit_code not in failure_codes:
        return "unverified", "evidence_unavailable"
    if check.operation == "pytest":
        summary = error.detail.partition("\n")[0]
        if re.search(r"\b[1-9][0-9]* failed\b", summary):
            return "failed", None
    elif error.detail.strip() and error.detail != "Node 测试未全部执行并通过":
        return "failed", None
    return "unverified", "evidence_unavailable"


def _execute_check(root: Path, check: PilotApprovedCheck) -> PilotTestResult:
    reason: PilotTestReason | None = None
    try:
        outcome = _check_outcome(root, check)
        if outcome == "unverified":
            reason = "evidence_unavailable"
    except ToolError as error:
        outcome, reason = _fixed_tool_failure(check, error)
    except (OSError, ValueError, SubprocessError):
        outcome, reason = "unverified", "evidence_unavailable"
    return PilotTestResult(
        check_id=check.check_id,
        outcome=outcome,
        reason=reason,
        timeout_seconds=_effective_timeout(check),
    )


def _save_check_result(
    run: PilotTesterRun,
    owner: str,
    approved: tuple[PilotApprovedCheck, ...],
    result: PilotTestResult | None,
) -> None:
    """激活时先写空进度，随后仅追加同一已核实调用的实际结果。"""
    verify_pilot_tester_candidate(run, owner=owner, state="started")
    budget = _retry_budget_digest(approved)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        active = _read_run(db, run.task_id)
        if active is None or active.run != run or active.state != "started":
            raise TaskConflictError("独测进度不属于正在执行的调用")
        _ready_development(db, run.task_id, run.developer_call_id)
        _require_matching_manifest(db, run.task_id, _check_manifest(approved))
        stored = _read_progress(db, run)
        if stored is None or stored[0] != budget:
            raise TaskConflictError("独测进度与已批准清单或预算不符")
        previous = stored[1]
        if (result is None) != (previous is None):
            raise TaskConflictError("独测进度未激活或已激活")
        items = {item.check_id: item for item in previous or ()}
        if result is not None:
            if result.check_id not in run.check_ids or result.check_id in items:
                raise TaskConflictError("检查编号未批准或已保存")
            check = approved[run.check_ids.index(result.check_id)]
            if result.timeout_seconds != _effective_timeout(check):
                raise TaskConflictError("逐项进度的时限与批准的检查预算不符")
            items[result.check_id] = result
        payload = _RESULTS.dump_json(tuple(items[k] for k in run.check_ids if k in items)).decode()
        db.execute(
            "UPDATE pilot_test_progress SET results=? WHERE call_id=?", (payload, run.call_id)
        )
        db.execute(
            "UPDATE pilot_tester_runs SET progress_digest=? WHERE task_id=? AND call_id=?",
            (_progress_digest(db, run, budget, payload), run.task_id, run.call_id),
        )


class PilotTestCheckSession:
    """由宿主创建、激活和同步关闭的检查会话。"""

    def __init__(
        self,
        run: PilotTesterRun,
        owner: str,
        checks: tuple[PilotApprovedCheck, ...],
        root: Path,
        path: Path,
        descriptor: int | None,
        carried: dict[str, PilotTestResult],
    ) -> None:
        self._run = run
        self._owner = owner
        self._checks = checks
        self._root = root
        self._path = path
        self._descriptor = descriptor
        self._carried = carried
        self._stop = Event()
        self._worker: Thread | None = None
        self._closed = False
        self._results: dict[str, PilotTestResult] = {}

    @property
    def name(self) -> str:
        return self._path.name

    def activate(self) -> None:
        """在原生角色确已启动且宿主记账后开放请求。"""
        if self._worker is not None or self._closed:
            raise RuntimeError("检查会话已激活或关闭")
        _save_check_result(self._run, self._owner, self._checks, None)
        worker = Thread(target=copy_context().run, args=(self._serve,), name="pilot-test-checks")
        worker.start()
        self._worker = worker

    def _log(self, event: LiteralString) -> None:
        try:
            log_pilot_stage(event, request_id=self._run.task_id)
        except Exception:
            print("WARNING | 未确认逐项独测日志写入", file=sys.stderr)

    def _serve(self) -> None:
        deadline = monotonic() + _SESSION_SECONDS
        while not self._stop.is_set() and monotonic() < deadline:
            for check in self._checks:
                if self._stop.is_set() or monotonic() >= deadline:
                    return
                if check.check_id in self._results:
                    continue
                key = check.check_id.encode("ascii").hex()
                try:
                    if not _marker(self._path, self._descriptor, f"request-{key}"):
                        continue
                except OSError:
                    self._log("pilot.tester.check.unconfirmed")
                    return
                candidate_valid = False
                try:
                    verify_pilot_tester_candidate(self._run, owner=self._owner, state="started")
                    if self._stop.is_set():
                        return
                    result = self._carried.get(check.check_id)
                    if result is None:
                        result = _execute_check(self._root, check)
                    if result.check_id != check.check_id:
                        raise TaskConflictError("检查编号不一致")
                    _save_check_result(self._run, self._owner, self._checks, result)
                    candidate_valid = True
                    self._log(f"pilot.tester.check.{result.outcome}")
                except Exception as error:
                    # 线程边界不输出工具、Git 或数据库异常正文。
                    self._log(
                        "pilot.tester.storage.unconfirmed"
                        if isinstance(error, sqlite3.Error)
                        else "pilot.tester.check.unconfirmed"
                    )
                    result = PilotTestResult(
                        check_id=check.check_id,
                        outcome="unverified",
                        reason="evidence_unavailable",
                    )
                self._results[check.check_id] = result
                try:
                    _write_marker(self._path, self._descriptor, f"reply-{key}-{result.outcome}")
                except OSError:
                    # 等待方可回报缺证据，回显冲突不能改写宿主结果。
                    self._log("pilot.tester.check.unconfirmed")
                if not candidate_valid or len(self._results) == len(self._checks):
                    return
            self._stop.wait(_POLL_SECONDS)

    def _close(self) -> None:
        self._stop.set()
        if self._worker is not None:
            self._worker.join()
        self._closed = True

    @property
    def verified_results(self) -> tuple[PilotTestResult, ...]:
        """会话结束后供原宿主记录阶段的有序、实际逐项结果。"""
        if not self._closed:
            raise RuntimeError("须先同步关闭检查会话")
        return tuple(
            self._results[check.check_id]
            for check in self._checks
            if check.check_id in self._results
        )


@contextmanager
def open_pilot_test_checks(
    run: PilotTesterRun, checks: Sequence[PilotApprovedCheck], *, sandbox_mailbox: bool = False
) -> Iterator[PilotTestCheckSession]:
    """可信宿主在认领后、启动角色前创建一次本机信箱。"""
    require_pilot_host()
    owner = get_pilot_owner()
    verify_pilot_tester_candidate(run, owner=owner, state="claimed")
    root = pilot_developer._ROOT
    approved = _validate_checks(root, run.check_ids, checks)
    carried: dict[str, PilotTestResult] = {}
    if (retry := read_pilot_test_retry(run)) is not None:
        original, digest = retry
        if digest != _retry_budget_digest(approved) or (
            original.state == "blocked" and original.results is None
        ):
            raise TaskConflictError("续测清单或预算与已认领的续测不符")
        carried = {
            result.check_id: result
            for result in original.results or ()
            if result.outcome in ("passed", "failed")
        }
    with _SESSION_LOCK:
        if run.task_id in _OPEN_RUNS:
            raise RuntimeError("原任务已打开检查会话")
        _OPEN_RUNS.add(run.task_id)
    try:
        _bind_approved_checks(run, approved)
        with _prepare_session(
            run, owner, root, approved, carried, sandbox=sandbox_mailbox
        ) as session:
            yield session
    finally:
        with _SESSION_LOCK:
            _OPEN_RUNS.remove(run.task_id)


@contextmanager
def _create_mailbox(root: Path, *, sandbox: bool) -> Iterator[tuple[Path, int | None]]:
    prefix, directory = ("sandbox", "tests") if sandbox else ("checks", "temp")
    name = f"pilot-{prefix}-{uuid4().hex}"
    ignored = _git_commit(
        "check-ignore", "-q", "--", f"output/{directory}/{name}/request", root=root
    )
    if ignored.returncode != 0:
        raise ValueError("检查信箱必须位于项目忽略目录")
    with _mailbox_parent(root, sandbox=sandbox, create=True) as (parent, descriptor):
        path = parent / name
        item = path if descriptor is None else name
        # The native Windows restricted token needs the existing workspace ACL inheritance.
        mode = 0o777 if sandbox and sys.platform == "win32" else 0o700
        os.mkdir(item, mode=mode, dir_fd=descriptor)
        identity = os.stat(item, dir_fd=descriptor, follow_symlinks=False)
        try:
            with _open_directory(path, descriptor) as mailbox_fd:
                info = path.lstat() if mailbox_fd is None else os.fstat(mailbox_fd)
                if not os.path.samestat(info, identity):
                    raise OSError("检查信箱目录已变化")
                yield path, mailbox_fd
        finally:
            _clean_mailbox(path, descriptor, identity)


@contextmanager
def _prepare_session(
    run: PilotTesterRun,
    owner: str,
    root: Path,
    approved: tuple[PilotApprovedCheck, ...],
    carried: dict[str, PilotTestResult],
    *,
    sandbox: bool,
) -> Iterator[PilotTestCheckSession]:
    with _create_mailbox(root, sandbox=sandbox) as (path, descriptor):
        session = PilotTestCheckSession(run, owner, approved, root, path, descriptor, carried)
        try:
            yield session
        finally:
            session._close()


def probe_pilot_check_mailbox(root: Path, run_probe: Callable[[str, str], bool]) -> bool:
    """验证固定检查入口可以写入和读回信箱。探针不关联任务或检查结果。"""
    check_id = "preflight"
    key = check_id.encode("ascii").hex()
    with _create_mailbox(root, sandbox=True) as (path, descriptor):
        _write_marker(path, descriptor, f"reply-{key}-passed")
        return run_probe(path.name, check_id) and _marker(path, descriptor, f"request-{key}")


def main(argv: Sequence[str] | None = None) -> int:
    """只接收会话名和检查 ID，输出观察到的固定结果。"""
    args = sys.argv[1:] if argv is None else argv
    if (
        len(args) != 2
        or not (session := _SESSION.fullmatch(args[0]))
        or not _CHECK_ID.fullmatch(args[1])
    ):
        print("invalid_request")
        return 2
    name, check_id = args
    key = check_id.encode("ascii").hex()
    try:
        with _mailbox_parent(pilot_developer._ROOT, sandbox=session.group(1) == "sandbox") as (
            parent,
            parent_fd,
        ):
            path = parent / name
            with _open_directory(path, parent_fd) as descriptor:
                _write_marker(path, descriptor, f"request-{key}")
                deadline = monotonic() + _REPLY_SECONDS
                while monotonic() < deadline:
                    replies = [
                        outcome
                        for outcome in _OUTCOMES
                        if _marker(path, descriptor, f"reply-{key}-{outcome}")
                    ]
                    if len(replies) == 1:
                        print(replies[0])
                        return 0
                    if replies:
                        break
                    sleep(_POLL_SECONDS)
    except OSError:
        pass
    print("unverified")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
