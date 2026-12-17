"""为每次 pytest 运行分配独立临时目录，保留报告及历史产物。"""

import os
import tempfile
from pathlib import Path

import pytest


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
            if base.parent == root or base.is_symlink() or base.is_junction():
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
    if explicit and Path(explicit).resolve().parent == root:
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
