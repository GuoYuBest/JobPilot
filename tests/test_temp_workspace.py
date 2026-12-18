"""在小型独立测试项目中验证 pytest 生命周期，不接触真实的历史目录。"""

import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest


@pytest.fixture
def project(tmp_path: Path) -> Path:
    # 嵌套工作区也必须以模拟项目为根，避免向外层仓库的 output 写入。
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    shutil.copyfile(Path(__file__).parents[1] / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_sample.py").write_text(
        """import os
import tempfile
from pathlib import Path

def test_isolated(tmp_path):
    folder = Path(tempfile.gettempdir())
    name = os.environ["SAMPLE"]
    Path(name).write_text(str(folder), encoding="utf-8")
    assert folder in tmp_path.parents
    assert Path(os.environ["TEMP"]) == folder
    assert name != "failed"
""",
        encoding="utf-8",
    )
    return tmp_path


def _run(
    root: Path, sample: str, *args: str, system: str = "system"
) -> subprocess.CompletedProcess[str]:
    env = dict(
        os.environ,
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTHONIOENCODING="utf-8",
        PYTEST_ADDOPTS="-p no:cacheprovider",
        SAMPLE=sample,
    )
    env["TEMP" if os.name == "nt" else "TMPDIR"] = str(root / system)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", f"--junitxml=output/tests/{sample}.xml", *args],
        cwd=root,
        capture_output=True,
        env=env,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def test_simultaneous_runs_keep_reports_and_clean_only_their_directory(project: Path) -> None:
    base = project / "system" / "JobPilot"
    existing = base / "run-existing"
    existing.mkdir(parents=True)
    marker = existing / "user.txt"
    marker.write_text("keep", encoding="utf-8")
    with ThreadPoolExecutor(max_workers=2) as pool:
        success, failure = pool.map(lambda name: _run(project, name), ["passed", "failed"])
    assert success.returncode == 0 and failure.returncode == 1
    paths = [(project / name).read_text(encoding="utf-8") for name in ("passed", "failed")]
    assert paths[0] != paths[1]
    for name, location in zip(("passed", "failed"), paths, strict=True):
        assert Path(location).parent == base and not Path(location).exists()
        assert (project / "output" / "tests" / f"{name}.xml").is_file()
    assert marker.read_text(encoding="utf-8") == "keep"


def test_temp_fallback_then_stop_without_using_project_root(project: Path) -> None:
    (project / "system").write_text("blocked", encoding="utf-8")
    assert _run(project, "fallback").returncode == 0
    location = Path((project / "fallback").read_text(encoding="utf-8"))
    assert location.parent == project / "output" / "temp" and not location.exists()
    assert not list(project.glob("run-*"))
    location.parent.rmdir()
    location.parent.write_text("blocked", encoding="utf-8")
    assert _run(project, "blocked").returncode == pytest.ExitCode.USAGE_ERROR
    assert not (project / "blocked").exists() and not list(project.glob("run-*"))


@pytest.mark.skipif(os.name != "nt", reason="仅验证 Windows 受限子进程")
def test_restricted_child_checks_access_before_creating_a_workspace(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JOBPILOT_CODEX_CHILD", "1")
    # os.access 在 Windows 上可能报告可写，但真实 mkdir 被拒绝。
    with (project / "conftest.py").open("a", encoding="utf-8") as stream:
        stream.write(
            """
original_mkdir = os.mkdir
def deny_temp(path, mode=0o777, **kwargs):
    folder = Path(path)
    if folder.name.startswith("run-") and folder.parent.name == "temp":
        raise PermissionError("simulated")
    original_mkdir(path, mode, **kwargs)
os.mkdir = deny_temp
"""
        )
    (project / "system").write_text("blocked", encoding="utf-8")
    result = _run(project, "restricted")
    assert result.returncode == 0
    location = Path((project / "restricted").read_text(encoding="utf-8"))
    assert location.parent == project / "output" / "tests"
    assert not location.exists() and not list((project / "output" / "temp").iterdir())


@pytest.mark.parametrize(
    "legacy", ["jobpilot-tests-abc", "jobpilot-pytest-c08-abc/cases", "pytest-of-demo/pytest-1"]
)
def test_legacy_basetemp_uses_managed_directory(project: Path, legacy: str) -> None:
    result = _run(project, "legacy", f"--basetemp={legacy}")
    assert result.returncode == 0
    location = Path((project / "legacy").read_text(encoding="utf-8"))
    assert location.parent == project / "system" / "JobPilot" and not location.exists()
    assert not (project / Path(legacy).parts[0]).exists()


@pytest.mark.parametrize("system", [".", "jobpilot-tests-abc", "jobpilot-pytest-old/cases"])
def test_legacy_environment_falls_back_to_output(project: Path, system: str) -> None:
    assert _run(project, "legacy", system=system).returncode == 0
    location = Path((project / "legacy").read_text(encoding="utf-8"))
    assert location.parent == project / "output" / "temp" and not location.exists()
    assert not (project / "JobPilot").exists() and not list(project.glob("jobpilot-*"))


@pytest.mark.parametrize("legacy", ["jobpilot-tests-existing", "jobpilot-pytest-old/cases"])
def test_explicit_root_directory_is_protected_before_pytest_can_clear_it(
    project: Path, legacy: str
) -> None:
    previous = project / legacy
    previous.mkdir(parents=True)
    marker = previous / "user.txt"
    marker.write_text("keep", encoding="utf-8")
    result = _run(project, "blocked", f"--basetemp={previous}")
    assert result.returncode == pytest.ExitCode.USAGE_ERROR
    assert marker.read_text(encoding="utf-8") == "keep"


def test_cleanup_failure_is_reported_and_preserves_report(project: Path) -> None:
    with (project / "test_sample.py").open("a", encoding="utf-8") as sample:
        sample.write(
            """
def test_cleanup_error():
    def denied(self):
        raise PermissionError("simulated")
    tempfile.TemporaryDirectory.cleanup = denied
"""
        )
    result = _run(project, "cleanup")
    assert result.returncode != 0
    assert "清理失败" in result.stderr + result.stdout
    assert (project / "output" / "tests" / "cleanup.xml").is_file()
