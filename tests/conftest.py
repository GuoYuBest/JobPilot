"""为每次 pytest 运行分配独立临时目录，保留报告及历史产物。"""

import os
import tempfile
from pathlib import Path

import pytest


def _is_legacy_path(root: Path, path: Path) -> bool:
    """只匹配根目录下的旧测试目录及其子目录。"""
    if not path.is_relative_to(root):
        return False
    parts = path.relative_to(root).parts
    return bool(parts) and parts[0].casefold().startswith(
        ("jobpilot-tests-", "jobpilot-pytest-", "pytest-of-")
    )


def _create_workspace(root: Path) -> tempfile.TemporaryDirectory[str]:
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
            base.mkdir(mode=0o700, parents=True, exist_ok=True)
            return tempfile.TemporaryDirectory(prefix="run-", dir=base.resolve(strict=True))
        except OSError:
            continue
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
    workspace = _create_workspace(root)
    location = Path(workspace.name)
    patch = pytest.MonkeyPatch()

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
    for name in ("TEMP", "TMP", "TMPDIR"):
        patch.setenv(name, str(location))
