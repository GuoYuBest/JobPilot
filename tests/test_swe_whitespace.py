"""用独立 Git 仓库验证 SWE 副本的行尾与空白检查。"""

import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.evaluation import swe_dataset
from workbench.evaluation.swe_dataset import TASKS, Task, command, extract_patch


@pytest.fixture
def snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    root = tmp_path / "snapshot"
    root.mkdir()
    return root


def _prepare_snapshot(root: Path, task: Task) -> None:
    def run(path: Path, *args: str, timeout: int = 60) -> bytes:
        if args[0] == "uv":
            return b""
        return command(path, *args, timeout=timeout)

    with patch.object(swe_dataset, "export_snapshot"), patch.object(swe_dataset, "command", run):
        swe_dataset.prepare(root, "base", task)


def _apply_to_original(grading: Path, snapshot: Path, task: Task) -> None:
    subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        input=extract_patch(snapshot, task),
        cwd=grading,
        capture_output=True,
        check=True,
        timeout=15,
    )


def test_reject_mixed_rule_endings_before_replacing_workspace_documents(snapshot: Path) -> None:
    rules = snapshot / "AGENTS.md"
    rules.write_bytes(b"old\r\nmixed\n")
    (snapshot / "core").mkdir()
    with pytest.raises(ValueError, match="题目规则的行尾不一致"):
        _prepare_snapshot(snapshot, TASKS[0])
    assert rules.read_bytes() == b"old\r\nmixed\n"
    assert not (snapshot / ".git").exists()


@pytest.mark.parametrize(("ending", "host_ending"), [(b"\r\n", b"\n"), (b"\n", b"\r\n")])
def test_workspace_documents_follow_snapshot_and_patch_applies_to_original(
    snapshot: Path, ending: bytes, host_ending: bytes
) -> None:
    task = TASKS[0]
    original = Path("core/monitor/backend/quiz_models.py")
    model = snapshot / original
    model.parent.mkdir(parents=True)
    before = b"class Run:" + ending + b'    value = "core.monitor"' + ending
    model.write_bytes(before)
    (snapshot / "AGENTS.md").write_bytes(b"old" + ending)
    caller = snapshot / "tests/test_model.py"
    caller.parent.mkdir()
    caller.write_bytes(b"from core.monitor.backend.quiz_models import Run" + ending)
    docs = {
        "AGENTS.md": b"rules" + host_ending,
        "workbench/ARCHITECTURE.md": b"architecture" + host_ending,
    }
    with patch.object(swe_dataset, "_workspace_documents", return_value=docs):
        _prepare_snapshot(snapshot, task)

    assert not (snapshot / "core").exists()
    assert task.production_paths == ("workbench/monitor/backend/quiz_models.py",)
    source = snapshot / task.production_paths[0]
    assert source.read_bytes() == before
    assert caller.read_bytes() == b"from workbench.monitor.backend.quiz_models import Run" + ending
    for name, data in docs.items():
        assert (snapshot / name).read_bytes() == data.replace(host_ending, ending)
    assert command(snapshot, "git", "status", "--porcelain") == b""

    # 同样的新增行只有在实际包含尾空格时才能报错。
    changed = before + b'    path = "workbench/monitor/backend/quiz_models.py"'
    source.write_bytes(changed + b" " + ending)
    with pytest.raises(subprocess.CalledProcessError) as error:
        command(snapshot, "git", "diff", "--check")
    assert error.value.returncode == 2 and b"quiz_models.py:3:" in error.value.stdout
    source.write_bytes(changed + ending)
    assert command(snapshot, "git", "diff", "--check") == b""

    # 仅补丁头使用原路径，新增的源码正文即使含相同路径也必须逐字保留。
    grading = snapshot.parent / "grading"
    frozen = grading / original
    frozen.parent.mkdir(parents=True)
    frozen.write_bytes(before)
    _apply_to_original(grading, snapshot, task)
    assert frozen.read_bytes() == source.read_bytes()
    caller.write_bytes(b"changed" + ending)
    with pytest.raises(ValueError, match="补丁超出范围"):
        extract_patch(snapshot, task)


@pytest.mark.parametrize("task", TASKS[1:], ids=lambda task: task.id)
def test_workspace_targets_round_trip_to_frozen_package(snapshot: Path, task: Task) -> None:
    grading = snapshot.parent / "grading"
    original = Path("core/monitor/backend")
    for root in (snapshot, grading):
        backend = root / original
        backend.mkdir(parents=True)
        (backend / "quiz_api.py").write_bytes(b"import core.monitor\n")
        for name in task.files:
            if name != "json_body.py":
                (backend / name).write_bytes(b'package = "core.monitor"\n')
    (snapshot / "AGENTS.md").write_bytes(b"rules\n")
    with patch.object(swe_dataset, "_workspace_documents", return_value={}):
        _prepare_snapshot(snapshot, task)

    assert not (snapshot / "core").exists()
    backend = snapshot / "workbench/monitor/backend"
    assert (backend / "quiz_api.py").read_bytes() == b"import workbench.monitor\n"
    for name in task.files:
        target = backend / name
        assert target.relative_to(snapshot).as_posix() in task.prompt
        frozen = grading / original / name
        if frozen.exists():
            assert target.read_bytes() == frozen.read_bytes()
        else:
            assert not target.exists()
        with target.open("ab") as stream:
            stream.write(f'file = "{name}"\n'.encode())
    _apply_to_original(grading, snapshot, task)
    for name in task.files:
        assert (grading / original / name).read_bytes() == (backend / name).read_bytes()
    (backend / "quiz_api.py").write_bytes(b"changed\n")
    with pytest.raises(ValueError, match="补丁超出范围"):
        extract_patch(snapshot, task)


@pytest.mark.parametrize("extra_rule", ["", "tab-in-indent"])
def test_crlf_snapshot_still_rejects_real_whitespace(snapshot: Path, extra_rule: str) -> None:
    config = snapshot.parent / "gitconfig"
    original = f"[core]\n\twhitespace = {extra_rule}\n" if extra_rule else ""
    config.write_text(original, encoding="utf8")
    source = snapshot / "example.py"
    before = b"one = 1\r\n"
    source.write_bytes(before)
    (snapshot / "empty").touch()
    (snapshot / "data.bin").write_bytes(b"\0binary\r\n")
    _prepare_snapshot(snapshot, replace(TASKS[1], workbench_layout=False))
    assert config.read_text(encoding="utf8") == original
    assert command(snapshot, "git", "show", "HEAD:example.py") == before
    source.write_bytes(before + b"two = 2\r\n")
    assert command(snapshot, "git", "diff", "--check") == b""
    invalid = [b"x \r\n", b"x\t\r\n", b"x\r\r\n", b"x\r\n\r\n", b"x \n"]
    if extra_rule:
        invalid.append(b"\tx\r\n")
    for line in invalid:
        source.write_bytes(before + line)
        with pytest.raises(subprocess.CalledProcessError) as error:
            command(snapshot, "git", "diff", "--check")
        assert error.value.returncode == 2 and b"example.py" in error.value.stdout


@pytest.mark.parametrize("contents", [(b"x\n",), (b"x\r\ny\n",), (b"x\n", b"y\r\n"), (b"x",)])
def test_other_snapshots_keep_original_whitespace(
    snapshot: Path, contents: tuple[bytes, ...]
) -> None:
    for index, data in enumerate(contents):
        (snapshot / f"{index}.txt").write_bytes(data)
    _prepare_snapshot(snapshot, replace(TASKS[1], workbench_layout=False))
    assert b"core.whitespace=" not in command(snapshot, "git", "config", "--local", "--list")
