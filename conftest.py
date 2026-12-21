"""为业务与工作台的每次 pytest 运行分配独立临时目录，保留历史产物。"""

import os
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest


def _is_legacy_path(root: Path, path: Path) -> bool:
    """只匹配根目录下的旧测试目录及其子目录。"""
    if not path.is_relative_to(root):
        return False
    parts = path.relative_to(root).parts
    return bool(parts) and parts[0].casefold().startswith(
        ("jobpilot-tests-", "jobpilot-pytest-", "pytest-of-")
    )


def _sandbox_workspace(base: Path, patch: pytest.MonkeyPatch) -> tempfile.TemporaryDirectory[str]:
    """受限 Windows 子进程只在本次虚构数据目录内继承工作区权限。"""
    if base.parent.resolve() != base.parent or base.resolve() != base:
        raise OSError("测试输出目录被重定向")
    base.mkdir(parents=True, exist_ok=True)
    prefix = f"run-{uuid4().hex}-"
    # Windows 的 os.access 可能忽略受限令牌，mkdtemp 会把拒绝访问当成重名反复尝试。
    probe = base / prefix
    probe.mkdir()
    probe.rmdir()
    workspace: Path | None = None
    mkdir = os.mkdir

    def make_directory(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> None:
        # Python 在 Windows 对 0700 设置仅属主可用的 ACL，受限令牌连刚创建的
        # pytest 子目录也不能写。仅对本次绝对路径生效，不接管外部目录或链接。
        if mode == 0o700 and dir_fd is None:
            target = Path(os.fsdecode(path))
            if target.is_absolute() and target.parent.resolve() == target.parent:
                if workspace is None:
                    if target.parent == base and target.name.startswith(prefix):
                        mode = 0o777
                elif target.is_relative_to(workspace) and ".." not in target.parts:
                    mode = 0o777
        mkdir(path, mode, dir_fd=dir_fd)

    patch.setattr(os, "mkdir", make_directory)
    try:
        folder = tempfile.TemporaryDirectory(prefix=prefix, dir=base)
    except BaseException:
        patch.undo()
        raise
    workspace = Path(folder.name)
    return folder


def _create_workspace(root: Path, patch: pytest.MonkeyPatch) -> tempfile.TemporaryDirectory[str]:
    sandbox = os.name == "nt" and os.environ.get("JOBPILOT_CODEX_CHILD") == "1"
    # Windows 无权写系统临时目录时，tempfile 的自动探测可能退到当前目录。
    system = os.environ.get("TEMP" if os.name == "nt" else "TMPDIR")
    bases = []
    if system and Path(system).is_absolute():
        bases.append(Path(system) / "JobPilot")
    elif os.name != "nt":
        bases.append(Path("/tmp/JobPilot"))
    bases.append(root / "output" / "temp")
    for base in bases:
        try:
            if base.is_symlink() or base.is_junction():
                continue
            if base.parent.resolve() == root or _is_legacy_path(root, base.resolve()):
                continue
            if base == bases[-1] and base.parent.resolve() != root / "output":
                continue
            if sandbox:
                if not base.resolve().is_relative_to(root):
                    continue
                try:
                    return _sandbox_workspace(base, patch)
                except PermissionError:
                    if base == bases[-1]:
                        return _sandbox_workspace(root / "output" / "tests", patch)
                    continue
            base.mkdir(mode=0o700, parents=True, exist_ok=True)
            return tempfile.TemporaryDirectory(prefix="run-", dir=base.resolve(strict=True))
        except OSError:
            continue
    if sandbox:
        raise pytest.UsageError("受限测试目录不可用，未启动测试。请检查 output 下的临时目录。")
    raise pytest.UsageError("系统临时目录和 output/temp 均不可用，未启动测试。")


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """在 pytest 创建 TempPathFactory 前给它分配一个尚不存在的子目录。"""
    root = config.rootpath.resolve()
    explicit = config.getoption("basetemp")
    if explicit:
        requested = Path(os.path.abspath(explicit))
        target = requested.resolve()
        if _is_legacy_path(root, requested) or _is_legacy_path(root, target):
            # pytest 会先清空显式目录。旧命令指定新路径时复用隔离目录，已有目标不动。
            if os.path.lexists(requested):
                raise pytest.UsageError("旧测试目录已存在，请省略 --basetemp，避免清空原文件。")
            explicit = None
        elif target == root or root in (target.parent, requested.parent):
            raise pytest.UsageError("请勿在项目根目录创建测试目录，请使用默认临时目录。")
    patch = pytest.MonkeyPatch()
    workspace = _create_workspace(root, patch)
    location = Path(workspace.name)

    def cleanup() -> None:
        try:
            workspace.cleanup()
        except OSError as error:
            raise pytest.UsageError(f"本次测试临时目录清理失败，请核实 {location}") from error

    config.add_cleanup(cleanup)
    config.add_cleanup(patch.undo)
    if not explicit:
        patch.setattr(config.option, "basetemp", str(location / "pytest"))
    patch.setattr(tempfile, "tempdir", str(location))
    # 恢复、取消、确认也可能检查样本库。独立的 pytest 小项目不加载工作台。
    if (root / "workbench/capture/sample_store.py").is_file():
        patch.setattr(
            "workbench.capture.sample_store._get_sample_path",
            lambda: location / "capture" / "samples.sqlite3",
        )
    if (root / "workbench/evaluation/issue_store.py").is_file():
        patch.setattr(
            "workbench.evaluation.issue_store.issue_path",
            lambda: location / "evaluation-issues" / "issues.sqlite3",
        )
    for name in ("TEMP", "TMP", "TMPDIR"):
        patch.setenv(name, str(location))
