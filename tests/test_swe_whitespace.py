"""用独立 Git 仓库验证 SWE 副本的行尾与空白检查。"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.evaluation import swe_dataset
from workbench.evaluation.swe_dataset import command


@pytest.fixture
def snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    root = tmp_path / "snapshot"
    root.mkdir()
    return root


def _prepare_snapshot(root: Path) -> None:
    def run(path: Path, *args: str, timeout: int = 60) -> bytes:
        if args[0] == "uv":
            return b""
        return command(path, *args, timeout=timeout)

    with patch.object(swe_dataset, "export_snapshot"), patch.object(swe_dataset, "command", run):
        swe_dataset.prepare(root, "base")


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
    _prepare_snapshot(snapshot)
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
    _prepare_snapshot(snapshot)
    assert b"core.whitespace=" not in command(snapshot, "git", "config", "--local", "--list")
