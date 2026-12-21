"""前端受控验证的计数、覆盖范围与失败隔离。"""

import shutil
from pathlib import Path
from unittest.mock import Mock
from xml.sax.saxutils import quoteattr

import pytest

from workbench.tools import frontend_tests as checks
from workbench.tools.tool_scope import ToolError


@pytest.fixture
def frontend(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    for file in ("b.test.ts", "a.test.ts", "main.tsx"):
        (tmp_path / "src" / file).touch()
    (tmp_path / "verify-build.ts").touch()
    compiler = tmp_path / "node_modules/typescript/bin/tsc"
    compiler.parent.mkdir(parents=True)
    compiler.touch()
    return tmp_path


def _report(path: Path) -> str:
    return (
        '<testsuites><testcase name="private-title" time="0.0013" classname="test" '
        f"file={quoteattr(str(path))}/>"
        "<!-- tests 1 --><!-- suites 0 --><!-- pass 1 --><!-- fail 0 -->"
        "<!-- cancelled 0 --><!-- skipped 0 --><!-- todo 0 --><!-- duration_ms 1.3 -->"
        "</testsuites>"
    )


def test_node_uses_one_process_per_file_and_one_deadline(
    monkeypatch: pytest.MonkeyPatch, frontend: Path
) -> None:
    files = sorted((frontend / "src").glob("*.test.ts"))
    execute = Mock(side_effect=[(0, _report(path)) for path in files])
    monkeypatch.setattr(checks, "_execute", execute)
    monkeypatch.setattr(checks, "monotonic", Mock(side_effect=[0, 2, 20]))
    node = frontend.parent / "node.exe"
    assert checks.run_frontend_tests(frontend, node) == "Node OK: 2 files, 2 passed"
    for path, call, seconds in zip(files, execute.call_args_list, (83, 65), strict=True):
        assert call.args == (
            frontend,
            [
                str(node),
                "--experimental-strip-types",
                "--test",
                "--test-isolation=none",
                "--test-reporter=junit",
                str(path),
            ],
        )
        assert call.kwargs == {"git": False, "timeout_seconds": seconds}


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("tests 1", "tests 2"),
        ("pass 1", "pass 0"),
        ("pass 1", "pass 1 --><!-- pass 1"),
        ("fail 0", "fail 1"),
        ("cancelled 0", "cancelled 1"),
        ("skipped 0", "skipped 1"),
        ("todo 0", "todo 1"),
        ("duration_ms", "unknown"),
        ("a.test.ts", "other.test.ts"),
        ("/>", "><skipped/></testcase>"),
        ("</testsuites>", ""),
        ("</testsuites>", "</testsuites><!-- pass 3 -->"),
        ("private-title", 'private-title" status="skipped'),
        ("<testsuites>", "<!DOCTYPE testsuites><testsuites>"),
    ],
)
def test_invalid_or_incomplete_report_stops_before_second_file(
    monkeypatch: pytest.MonkeyPatch, frontend: Path, before: str, after: str
) -> None:
    output = _report(frontend / "src/a.test.ts").replace(before, after)
    execute = Mock(return_value=(0, output))
    monkeypatch.setattr(checks, "_execute", execute)
    with pytest.raises(ToolError) as raised:
        checks.run_frontend_tests(frontend, frontend.parent / "node.exe")
    assert raised.value.code in ("internal_error", "check_failed")
    assert "private-title" not in raised.value.detail
    execute.assert_called_once()


def test_node_requires_nonempty_targets_and_rejects_file_level_pass(tmp_path: Path) -> None:
    target = tmp_path / "src/a.test.ts"
    with pytest.raises(ToolError, match="unavailable"):
        checks.run_frontend_tests(tmp_path, tmp_path / "node")
    with pytest.raises(ToolError, match="check_failed"):
        checks._count_passes(_report(target).replace("private-title", str(target)), target)


def test_node_stops_on_expired_deadline(monkeypatch: pytest.MonkeyPatch, frontend: Path) -> None:
    execute = Mock()
    monkeypatch.setattr(checks, "_execute", execute)
    monkeypatch.setattr(checks, "monotonic", Mock(side_effect=[0, 86]))
    with pytest.raises(ToolError, match="timeout"):
        checks.run_frontend_tests(frontend, frontend.parent / "node.exe")
    execute.assert_not_called()


def test_type_check_requires_all_source_files(
    monkeypatch: pytest.MonkeyPatch, frontend: Path
) -> None:
    node = frontend.parent / "node.exe"
    files = sorted((frontend / "src").iterdir()) + [frontend / "verify-build.ts"]
    execute = Mock(return_value=(0, "\n".join(path.as_posix() for path in files)))
    monkeypatch.setattr(checks, "_execute", execute)
    assert checks.check_frontend_types(frontend, node) == "tsc OK"
    args = execute.call_args.args[1]
    assert args[:2] == [str(node), str(frontend / "node_modules/typescript/bin/tsc")]
    assert {"--strict", "--noEmit", "--listFiles"}.issubset(args)
    for missing in files:
        execute.return_value = 0, "\n".join(str(path) for path in files if path != missing)
        with pytest.raises(ToolError, match="internal_error"):
            checks.check_frontend_types(frontend, node)


def test_failure_omits_raw_output(monkeypatch: pytest.MonkeyPatch, frontend: Path) -> None:
    execute = Mock(return_value=(2, "private-name private-data"))
    monkeypatch.setattr(checks, "_execute", execute)
    for step in (checks.run_frontend_tests, checks.check_frontend_types):
        with pytest.raises(ToolError, match="check_failed") as raised:
            step(frontend, frontend.parent / "node.exe")
        assert raised.value.exit_code == 2
        assert "private-" not in raised.value.detail
    assert execute.call_count == 2


def test_real_node_isolation_and_empty_file(frontend: Path) -> None:
    executable = shutil.which("node")
    if not executable:
        pytest.skip("Node 24 unavailable")
    node = Path(executable)
    code = (
        "import {test} from 'node:test';import assert from 'node:assert/strict';"
        "test('isolated',()=>{assert.equal(globalThis.marker,undefined);globalThis.marker=1})"
    )
    for file in (frontend / "src").glob("*.test.ts"):
        file.write_text(code, encoding="utf-8")
    assert checks.run_frontend_tests(frontend, node) == "Node OK: 2 files, 2 passed"
    (frontend / "src/a.test.ts").write_text("", encoding="utf-8")
    with pytest.raises(ToolError, match="check_failed"):
        checks.run_frontend_tests(frontend, node)
