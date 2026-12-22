"""用临时任务库验证同一工作区的受管写入占用和中断恢复。"""

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from workbench.workflow.intent.task_state import WorkspaceBusyError
from workbench.workflow.workspace_write import release_stopped_workspace, workspace_write

_OWNER = "a" * 32
_OTHER = "b" * 32


@pytest.fixture
def isolated_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "tasks.sqlite3"
    monkeypatch.setattr("workbench.workflow.task_store._get_task_path", lambda: path)
    yield path


def test_workspace_contention_fences_active_owner(isolated_store: Path, tmp_path: Path) -> None:
    other_root = tmp_path / "other"
    other_root.mkdir()
    with workspace_write(tmp_path, _OWNER):
        assert len(list(tmp_path.glob("write-*.sqlite3"))) == 1
        with pytest.raises(WorkspaceBusyError), workspace_write(tmp_path, _OTHER):
            pytest.fail("另一个任务不应获得同一个工作区")
        with pytest.raises(WorkspaceBusyError):
            release_stopped_workspace(tmp_path, _OWNER)
        with workspace_write(other_root, _OTHER):
            assert isolated_store.is_file()
    with workspace_write(tmp_path, _OTHER):
        assert isolated_store.is_file()


def test_killed_host_leaves_original_owner_for_reconciliation(
    isolated_store: Path, tmp_path: Path
) -> None:
    script = """
import os
import sys
from pathlib import Path
from workbench.workflow import task_store
from workbench.workflow.workspace_write import workspace_write
task_store._get_task_path = lambda: Path(sys.argv[1])
with workspace_write(Path(sys.argv[2]), sys.argv[3]):
    os._exit(0)
"""
    environment = {
        key: os.environ[key]
        for key in ("SystemRoot", "WINDIR", "PATH", "TEMP", "TMP", "TMPDIR", "USERPROFILE", "HOME")
        if key in os.environ
    }
    result = subprocess.run(
        [sys.executable, "-c", script, str(isolated_store), str(tmp_path), _OWNER],
        capture_output=True,
        env=environment,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0
    with pytest.raises(WorkspaceBusyError), workspace_write(tmp_path, _OTHER):
        pytest.fail("退出宿主的执行结果待核实时，不应放行下一个任务")
    assert not release_stopped_workspace(tmp_path, _OTHER)
    assert release_stopped_workspace(tmp_path, _OWNER)
    with workspace_write(tmp_path, _OTHER):
        assert isolated_store.is_file()
