"""F03 在具体调用点对照输入、输出、缺证与动作，不做全仓相似度判定。"""

import sqlite3
import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from unittest.mock import patch

import pytest
import test_pilot_developer as dev
import test_pilot_test_retry as retry
from test_pilot_developer import developer_project as developer_project

from workbench.retrieval.index import SourceIndex
from workbench.workflow import entry, pilot_developer, pilot_tester, task_store
from workbench.workflow.pilot_test_checks import open_pilot_test_checks


def test_launch_alias_reuses_original_permission_and_failure(developer_project: Path) -> None:
    run = dev._claim(dev._approve())
    verify = pilot_developer.verify_pilot_developer_launch
    assert vars(entry)["_verify_pilot_developer_launch"] is verify
    assert entry.verify_pilot_developer_launch(run=run, authorized=True) == (dev._PATH,)
    with pytest.raises(PermissionError, match="授权"):
        entry.verify_pilot_developer_launch(run=run, authorized=False)
    with (
        task_store.lock_task_store() as db,
        patch.object(entry, "_verify_pilot_developer_launch", wraps=verify) as original,
    ):
        count = db.total_changes
        assert entry.verify_pilot_developer_launch(run=run, authorized=True) == (dev._PATH,)
        original.assert_called_once_with(run=run, authorized=True)
        with pytest.raises(PermissionError, match="授权"):
            entry.verify_pilot_developer_launch(run=run, authorized=False)
        assert original.call_count == 2 and db.total_changes == count
        # 同一个底层判断不包含入口对角色档位的额外核实，不可删除该层。
        with patch(
            "workbench.workflow.pilot_native_run.require_unconfigured_native_launch",
            side_effect=PermissionError("指定档位"),
        ) as settings:
            with pytest.raises(PermissionError, match="指定档位"):
                entry.verify_pilot_developer_launch(run=run, authorized=True)
            settings.assert_called_once_with(run.task_id, "developer")
        assert original.call_count == 3 and db.total_changes == count


def test_same_execute_has_different_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "isolated.sqlite3"
    monkeypatch.setattr(task_store, "_get_task_path", lambda: path)
    with task_store.read_store_snapshot() as absent:
        assert absent is None and not path.exists()
    with task_store.lock_task_store() as writable, writable:
        assert path.is_file()
        writable.execute("CREATE TABLE observations(value INTEGER)")
        writable.execute("INSERT INTO observations VALUES(1)")
        assert writable.total_changes == 1
    # 在没有外层活动写连接时对照独立的只读连接。
    with task_store.read_store_snapshot() as readonly:
        assert readonly is not None and readonly.in_transaction
        assert readonly.execute("SELECT value FROM observations").fetchall() == [(1,)]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            readonly.execute("INSERT INTO observations VALUES(2)")
        assert readonly.total_changes == 0
    with task_store.read_store_snapshot() as saved:
        assert saved and saved.execute("SELECT count(*) FROM observations").fetchone() == (1,)


def test_progress_projection_cannot_prove_an_empty_result(developer_project: Path) -> None:
    checks = retry._CHECKS[:2]
    _, run = retry._claimed_run(developer_project, checks)

    def raw() -> tuple[object, ...] | None:
        assert entry.find_pilot_test_progress(task_id=run.task_id, run=run) == ()
        with task_store.read_store_snapshot() as db:
            assert db is not None
            saved = pilot_tester._read_progress(db, run)
            assert saved is not None
            return saved[1]

    with open_pilot_test_checks(run, checks) as session:
        entry.record_pilot_tester_stage(run=run, status="started")
        assert raw() is None
        session.activate()
        assert raw() == ()
    assert session.verified_results == ()
    current = entry.find_pilot_tester_run(task_id=run.task_id)
    assert current and current.state == "started" and current.results is None


def test_same_progress_name_can_hide_conflicts_and_read_errors(developer_project: Path) -> None:
    checks = retry._CHECKS[:2]
    _, run = retry._claimed_run(developer_project, checks)
    with open_pilot_test_checks(run, checks) as session:
        entry.record_pilot_tester_stage(run=run, status="started")
        session.activate()

    # 受控错误只改变异常语义。仅比较正常返回值无法识别这个同名替代品。
    def find_pilot_test_progress(
        *, task_id: str, run: pilot_tester.PilotTesterRun
    ) -> tuple[object, ...]:
        try:
            return entry.find_pilot_test_progress(task_id=task_id, run=run)
        except (task_store.TaskConflictError, sqlite3.DatabaseError):
            return ()

    def deny_progress_read(
        action: int, table: str | None, column: str | None, database: str | None, source: str | None
    ) -> int:
        if (action, table, column) == (sqlite3.SQLITE_READ, "pilot_test_progress", "results"):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    wrong = run.model_copy(update={"call_id": "0" * 32 if run.call_id != "0" * 32 else "1" * 32})
    with task_store.lock_task_store() as db:
        count = db.total_changes
        saved = pilot_tester._read_progress(db, run)
        assert saved is not None and saved[1] == ()
        assert entry.find_pilot_test_progress(task_id=run.task_id, run=run) == ()
        assert find_pilot_test_progress(task_id=run.task_id, run=run) == ()
        with pytest.raises(task_store.TaskConflictError, match="独测调用与原进度不符"):
            entry.find_pilot_test_progress(task_id=run.task_id, run=wrong)
        assert find_pilot_test_progress(task_id=run.task_id, run=wrong) == ()
        db.set_authorizer(deny_progress_read)
        try:
            with pytest.raises(sqlite3.DatabaseError, match=r"pilot_test_progress\.results"):
                entry.find_pilot_test_progress(task_id=run.task_id, run=run)
            assert find_pilot_test_progress(task_id=run.task_id, run=run) == ()
        finally:
            db.set_authorizer(None)
        assert entry.find_pilot_test_progress(task_id=run.task_id, run=run) == ()
        assert pilot_tester._read_progress(db, run) == saved and db.total_changes == count


def test_installation_version_and_search_are_separate() -> None:
    # 限定查询范围。版本已核实也不能把局部索引无命中解释为全项目不存在。
    lock = tomllib.loads((Path(__file__).resolve().parents[1] / "uv.lock").read_text("utf-8"))
    approved = next(p["version"] for p in lock["package"] if p["name"] == "pydantic")
    assert version("pydantic") == approved
    with pytest.raises(PackageNotFoundError):
        version("jobpilot-absent-fixture-package")
    with patch("importlib.metadata.distribution", side_effect=OSError("版本不可读")):
        with pytest.raises(OSError, match="版本不可读"):
            version("pydantic")
    index = SourceIndex({"example.py": "def known(): return 1"})
    assert any("known" in name for name in index.symbols) and not index.duplicates
    assert not any("other" in name for name in index.symbols)
