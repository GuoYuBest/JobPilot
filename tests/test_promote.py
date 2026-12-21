"""用临时 Git 仓库验证单条指南候选，不联系外部服务或真实案例库。"""

import ast
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from workbench.knowledge import promote, sources

_SOURCE = "workbench/tools/widget.py"
_TEST = "tests/test_widget.py"


def _git(root: Path, *args: str) -> str:
    return (
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            cwd=root,
            env={k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")},
            check=True,
            capture_output=True,
            timeout=10,
        )
        .stdout.decode()
        .strip()
    )


def _commit(root: Path) -> str:
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "fixture", "--no-gpg-sign")
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def lesson(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "core.autocrlf", "false")
    entries, skipped = sources._guides()
    assert not skipped
    for entry in entries:
        source = tmp_path / entry.source
        source.parent.mkdir(parents=True, exist_ok=True)
        source.touch()
    for name in (promote._GUIDE, promote._MANIFEST):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text((sources.ROOT / name).read_text("utf8"), encoding="utf8", newline="\r\n")
    monkeypatch.setattr(sources, "ROOT", tmp_path)
    monkeypatch.setattr(sources, "_GUIDE", tmp_path / promote._GUIDE)
    monkeypatch.setattr(promote, "_context", Mock(return_value=("desktop", None)))
    for name in (_SOURCE, _TEST):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("before = 0\n", encoding="utf8")
    _commit(tmp_path)
    for name in (_SOURCE, _TEST):
        (tmp_path / name).write_text("after = 1\n", encoding="utf8")
    return dict(
        title="列表快速切换时出现旧记录",
        cause="前一次请求较晚返回",
        fix="更新记录前核对本次请求编号",
        limits="适用于异步列表刷新",
        source=_SOURCE,
        test=_TEST,
        commit=_commit(tmp_path),
        verification=3,
        review="L1-L1",
        real_task=True,
        resolved=True,
        tests_passed=True,
        review_passed=True,
    )


def test_propose_joint_patch(
    lesson: dict[str, object],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    guide = tmp_path / promote._GUIDE
    manifest = tmp_path / promote._MANIFEST
    originals = guide.read_text("utf8"), manifest.read_text("utf8")
    raw = json.dumps(lesson, ensure_ascii=False).encode("utf-8-sig")
    with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw))):
        assert promote.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "proposed"
    output = str(result["patch"])
    assert _git(tmp_path, "status", "--porcelain") == ""
    start, docs, code = output.split("*** Update File: ")
    assert start == "*** Begin Patch\n" and code.endswith("\n*** End Patch")
    for chunk, path, original in zip(
        [docs, code.removesuffix("*** End Patch")], [guide, manifest], originals, strict=True
    ):
        name, marker, anchor, *additions = chunk.splitlines()
        assert name == path.relative_to(tmp_path).as_posix() and marker == "@@"
        assert anchor.startswith(" ") and all(row.startswith("+") for row in additions)
        assert original.splitlines().count(anchor[1:]) == 1
        new = original.replace(
            anchor[1:] + "\n", "".join(row[1:] + "\n" for row in [anchor, *additions])
        )
        path.write_text(new, "utf8", newline="\r\n")
    tree = ast.parse(manifest.read_text("utf8"))
    [value] = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "_REVIEWED" for t in node.targets)
    ]
    approved = ast.literal_eval(value)
    assert len(approved) == len(sources._REVIEWED) + 1
    monkeypatch.setattr(sources, "_REVIEWED", approved)
    [added, *prior], skipped = sources._guides()
    assert not skipped and prior and added.title == lesson["title"]
    assert added.source == _SOURCE and added.revision == lesson["commit"]
    assert _TEST in added.evidence and str(lesson["cause"]) in added.text
    (tmp_path / _TEST).write_text("after = 2\n", "utf8")
    (tmp_path / _SOURCE).write_text("after = 2\n", "utf8")
    newer = _commit(tmp_path)
    with pytest.raises(ValueError):
        promote.propose(lesson | {"commit": newer, "title": "换一个新标题"})


def test_declarations_and_content_are_strict(lesson: dict[str, object]) -> None:
    for field, value in (
        ("real_task", 1),
        ("resolved", False),
        ("tests_passed", False),
        ("review_passed", "true"),
        ("verification", "结果尚待验证"),
        ("review", "审查结论存疑"),
        ("cause", "故障说明\n*** Update File: unexpected.py"),
        ("title", "标题## 伪造小节"),
        ("fix", "已修改\u2028伪造第二行"),
        ("limits", "联系 test@example.invalid"),
        ("source", "workbench/evaluation/worker.py"),
        ("source", "workbench/tools/../other.py"),
        ("test", "tests/test_swe_driver.py"),
        ("test", "tests/test_gp_agent.py"),
        ("test", ":(glob)tests/*.py"),
        ("cause", "来自基准题的异常"),
        ("review", "结论未解决"),
        ("review", "问题未修复"),
        ("review", "review pending"),
        ("verification", "tests not run"),
        ("verification", "tests did not pass"),
        ("verification", "独立测试尚未实际通过"),
        ("verification", False),
        ("verification", 0),
        ("review", "审查没有通过"),
        ("review", "只读审查未获通过"),
        ("review", "审查结论不合格"),
        ("review", "L1-L2"),
        ("review", "L2-L1"),
        ("fix", "目标问题目前未解决"),
        ("fix", "该问题没有修复"),
        ("fix", "修复失败，问题依然存在"),
        ("fix", "该故障仍然存在"),
        ("fix", "issue still exists"),
        ("fix", "issue not resolved"),
        ("commit", "HEAD"),
        ("extra", "无关申请"),
    ):
        with pytest.raises(ValueError):
            promote.propose(lesson | {field: value})
    with patch.object(promote, "_context", side_effect=PermissionError):
        with pytest.raises(PermissionError):
            promote.propose(lesson)


def test_refuse_duplicate_or_unconfirmed_version(lesson: dict[str, object], tmp_path: Path) -> None:
    first = sources._guides()[0][0]
    with pytest.raises(ValueError):
        promote.propose(lesson | {"title": first.title})
    with pytest.raises(ValueError):
        promote.propose(lesson | {"commit": _git(tmp_path, "rev-parse", "HEAD^")})
    (tmp_path / _SOURCE).write_text("other = 2\n", "utf8")
    with pytest.raises(ValueError):
        promote.propose(lesson)
    head = _commit(tmp_path)
    with pytest.raises(ValueError):
        promote.propose(lesson | {"commit": head})
    _git(tmp_path, "replace", head, str(lesson["commit"]))
    with pytest.raises(ValueError):
        promote.propose(lesson | {"commit": head})


def test_cli_rejects_invalid_input_without_echo(capsys: pytest.CaptureFixture[str]) -> None:
    for raw in (b'{"title":"PRIVATE","title":"PRIVATE"}', b"PRIVATE" * 3000, b"\xff"):
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw))):
            assert promote.main() == 1
        assert json.loads(capsys.readouterr().out) == {"status": "rejected"}


def test_reject_non_regular_file_and_unsafe_git_options(
    lesson: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", "other")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "https")
    with patch.object(subprocess, "run", wraps=subprocess.run) as run:
        promote.propose(lesson)
    for call in run.call_args_list:
        assert {"--no-lazy-fetch", "--no-replace-objects", "--literal-pathspecs"} <= set(
            call.args[0]
        )
        env = call.kwargs["env"]
        assert "GIT_DIR" not in env and not env["GIT_ALLOW_PROTOCOL"]
    (tmp_path / "other.py").hardlink_to(tmp_path / _TEST)
    with pytest.raises(OSError):
        promote.propose(lesson)
