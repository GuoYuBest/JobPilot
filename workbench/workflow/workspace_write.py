"""受管执行按工作区独占写入及后续验证。"""

import argparse
import hashlib
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from . import task_store
from .intent.task_state import WorkspaceBusyError


def workspace_scope(root: Path) -> str:
    return hashlib.sha256(os.path.normcase(str(root.resolve(strict=True))).encode()).hexdigest()


@contextmanager
def _lock_workspace(scope: str) -> Iterator[None]:
    # SQLite 文件锁随进程退出释放，任务库中的占用记录仍可阻止误接手。
    store = task_store._get_task_path()
    lock_id = hashlib.sha256(f"{store.name}/{scope}".encode()).hexdigest()[:24]
    path = store.with_name(f"write-{lock_id}.sqlite3")
    task_store._check_task_path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=0)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise WorkspaceBusyError("工作区已有受管操作") from None
            raise
        yield


@contextmanager
def workspace_write(root: Path, request_id: str) -> Iterator[None]:
    """占用整个开发、独测与审查区间，数据库事务只用于声明和释放。"""
    task_store._check_request_id(request_id)
    scope = workspace_scope(root)
    with _lock_workspace(scope):
        with task_store.lock_task_store() as db:
            reserve_workspace_writer(db, scope, request_id)
        try:
            yield
        finally:
            with task_store.lock_task_store() as db:
                db.execute(
                    "DELETE FROM workspace_writers WHERE scope=? AND request_id=?",
                    (scope, request_id),
                )


def reserve_workspace_writer(db: sqlite3.Connection, scope: str, request_id: str) -> None:
    """与调用方共用任务库事务，确保认领与占用同时提交。"""
    db.execute(
        "CREATE TABLE IF NOT EXISTS workspace_writers ("
        "scope TEXT PRIMARY KEY, request_id TEXT NOT NULL) STRICT"
    )
    inserted = db.execute(
        "INSERT INTO workspace_writers VALUES (?, ?) ON CONFLICT(scope) DO NOTHING",
        (scope, request_id),
    )
    if inserted.rowcount != 1:
        raise WorkspaceBusyError("工作区有尚未核实的执行占用")


def release_stopped_workspace(root: Path, request_id: str) -> bool:
    """可信人工核实原宿主及其子进程已退出后，按原编号释放占用。"""
    from .pilot_developer import stop_pilot_developer_on_release
    from .pilot_tester import stop_pilot_tester_on_release

    stopped_developer = False
    stopped_tester = False
    task_store._check_request_id(request_id)
    scope = workspace_scope(root)
    with _lock_workspace(scope), task_store.lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        table = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='workspace_writers'"
        ).fetchone()
        owner = (
            db.execute(
                "SELECT request_id FROM workspace_writers WHERE scope=?", (scope,)
            ).fetchone()
            if table
            else None
        )
        if owner is not None and owner[0] != request_id:
            return False
        released = False
        task = task_store.read_task_snapshot(request_id)
        if task is not None and not task.is_evaluation and task.state.status == "ready":
            handoff = task.execution_handoff
            if handoff is not None and not handoff.deferred:
                task_store.TaskSession(task).defer_execution()
                released = True
        if owner is not None:
            stopped_developer = stop_pilot_developer_on_release(db, request_id)
            if stopped_developer:
                stopped_tester = stop_pilot_tester_on_release(db, request_id)
            db.execute(
                "DELETE FROM workspace_writers WHERE scope=? AND request_id=?", (scope, request_id)
            )
            released = True
    if stopped_developer:
        from backend.config import get_development_settings
        from workbench.logger import configure_llm_logging
        from workbench.logger.llm_log import log_pilot_stage

        configure_llm_logging(get_development_settings().logging)
        if stopped_tester:
            log_pilot_stage("pilot.tester.interrupted", request_id=request_id)
        log_pilot_stage("pilot.developer.interrupted", request_id=request_id)
    return released


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, metavar="请求编号")
    parser.add_argument("--writers-stopped", action="store_true")
    args = parser.parse_args()
    if not args.writers_stopped or "JOBPILOT_CODEX_CHILD" in os.environ:
        parser.error("仅宿主在核实原执行及其子进程已经停止后可释放")
    try:
        if release_stopped_workspace(Path(__file__).resolve().parents[2], args.release):
            print("已释放原任务的工作区占用。")
            return 0
    except (OSError, ValueError, sqlite3.Error, WorkspaceBusyError):
        pass
    print("未释放。原编号、占用状态或当前宿主无法核实。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
