"""标准验证命令只用临时 Git 副本或假执行器，不接收任意选项。"""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from librt.internal import cache_version
from mypy.cache import CACHE_VERSION
from mypy.util import hash_digest

from workbench.tools import agent_tools, tool_cache
from workbench.tools import check_tools as tools
from workbench.tools.tool_scope import ToolError


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_sample.py").write_text("x = 1\n", encoding="utf8", newline="\n")
    (tmp_path / "secrets.txt").write_text("PRIVATE\n", encoding="utf8")
    _git(tmp_path, "add", ".")
    _git(
        tmp_path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "base",
        "--no-gpg-sign",
    )
    return tmp_path


def test_git_limits_status_and_diff_to_visible_sources(project: Path) -> None:
    _git(project, "config", "diff.external", "not-an-executable")
    assert tools.git_status(project) == tools.git_diff(project) == ""
    assert tools.git_diff(project, include_status=True) == ""
    assert "未执行" in tools.check_diff(project)
    tracked = "tests/test_sample.py"
    (project / tracked).write_text("x = 2\n", encoding="utf8", newline="\n")
    _git(project, "add", tracked)
    (project / "tests/test_new.py").write_text("y = 3\n", encoding="utf8")
    (project / "secrets.txt").write_text("PRIVATE new\n", encoding="utf8")
    assert set(tools.git_status(project).splitlines()) == {
        "M  tests/test_sample.py",
        "?? tests/test_new.py",
    }
    diff = tools.git_diff(project)
    assert diff == tools.git_diff(project, tracked)
    assert diff == tools.git_diff(project, r".\tests\test_sample.py")
    assert "+x = 2" in diff and "PRIVATE" not in diff and "test_new" not in diff
    with patch.object(tools, "_changes", wraps=tools._changes) as changes:
        combined = tools.git_diff(project, include_status=True)
        changes.assert_called_once_with(project)
    assert combined == tools.git_diff(project, tracked, include_status=True)
    assert "?? tests/test_new.py" in combined and diff in combined and "PRIVATE" not in combined
    assert "OK" in tools.check_diff(project, tracked)
    with pytest.raises(ToolError):
        tools.check_diff(project, "tests/test_new.py")
    for unsafe in ("secrets.txt", "../README.md", ":(glob)*", "--stat"):
        with pytest.raises(ToolError):
            tools.git_diff(project, unsafe)


def test_long_git_diff_pages_preserve_text_and_digest(project: Path) -> None:
    path = "tests/test_sample.py"
    # 超长单行同时跨越多字节字符，分割后仍须原样拼回。
    (project / path).write_bytes(('x = "' + "例🐈" * 4900 + '"\r\n').encode())
    full = tools.git_diff(project, path)
    assert len(full) > 9_700
    digest = sha256(full.encode()).hexdigest()
    parts: list[str] = []
    start = 0
    while start < len(full):
        reply = tools.git_diff(project, path, page_start=start, page_digest=digest if start else "")
        assert len(reply) <= 4000
        page = tools.parse_diff_page(reply)
        assert page and (page.start, page.total, page.digest) == (start, len(full), digest)
        parts.append(page.text)
        start = page.end
    assert len(parts) >= 3 and "".join(parts) == full
    first = tools.git_diff(project, path, page_start=0)
    assert tools.git_diff(project, path, page_start=0, page_digest=digest) == first
    assert tools.parse_diff_page(first + "extra") is None
    for bad in (f"[git_diff_page {digest} 1 0 8]\n", f"[git_diff_page {digest} 0 9 8]\n123456789"):
        assert tools.parse_diff_page(bad) is None
    with pytest.raises(ToolError, match="out_of_range"):
        tools.git_diff(project, path, page_start=start, page_digest=digest)


@pytest.mark.parametrize("marker", ["… [truncated]", "[1 truncated]"])
def test_page_boundary_preserves_literal_truncation_markers(project: Path, marker: str) -> None:
    path = "tests/test_sample.py"
    header = f"diff --git a/{path} b/{path}\n@@ -1 +1 @@\n-old\n+"
    diff = header.ljust(3800, "x") + marker + "\n"
    with patch.object(tools, "_diff", return_value=diff):
        first = tools.parse_diff_page(tools.git_diff(project, path, page_start=0))
        assert first
        text = tools.git_diff(project, path, page_start=first.end, page_digest=first.digest)
    reply = agent_tools._result(text, name="git_diff")
    body = agent_tools.decode_reply("git_diff", reply)
    last = tools.parse_diff_page(body.text)
    assert not body.truncated and last and first.text + last.text == diff


def test_git_diff_pages_require_same_snapshot_even_on_first_page(project: Path) -> None:
    path = "tests/test_sample.py"
    file = project / path
    file.write_text("# " + "a" * 4500 + "\n", encoding="utf8")
    page = tools.parse_diff_page(tools.git_diff(project, path, page_start=0))
    assert page and page.end < page.total
    for replacement in ("# " + "b" * 4500 + "\n", "x = 1\n"):
        file.write_text(replacement, encoding="utf8")
        for start in (0, page.end):
            with pytest.raises(ToolError, match="invalid_arguments"):
                tools.git_diff(project, path, page_start=start, page_digest=page.digest)


def test_git_diff_pages_reject_sensitive_content_in_a_later_page(project: Path) -> None:
    path = "tests/test_sample.py"
    fake_value = "fixture-value"
    (project / path).write_text(
        "# " + "a" * 4500 + f'\napi_key = "{fake_value}"\n', encoding="utf8"
    )
    with pytest.raises(ToolError, match="access_denied") as error:
        tools.git_diff(project, path, page_start=0)
    assert fake_value not in error.value.detail


def test_git_diff_pages_only_allow_one_tracked_safe_text_file(project: Path) -> None:
    path = "tests/test_sample.py"
    (project / "tests/test_new.py").write_text("x = 3\n", encoding="utf8")
    for target in ("", "tests/test_new.py", "../x.py", "secrets.txt", "tests/*.py"):
        with pytest.raises(ToolError):
            tools.git_diff(project, target, page_start=0)
    with pytest.raises(ToolError, match="invalid_arguments"):
        tools.git_diff(project, path, include_status=True, page_start=0)
    with pytest.raises(ToolError, match="invalid_arguments"):
        tools.git_diff(project, path, page_start=1)
    (project / path).write_bytes(b"\x00binary")
    with pytest.raises(ToolError, match="unsupported_file"):
        tools.git_diff(project, path, page_start=0)
    (project / path).write_text("# " + "a" * 65_000 + "\n", encoding="utf8")
    with pytest.raises(ToolError, match="output_limit"):
        tools.git_diff(project, path, page_start=0)


def test_check_preserves_whitespace_policy_and_redacts_source(project: Path) -> None:
    _git(project, "config", "core.whitespace", "cr-at-eol")
    path = project / "tests/test_sample.py"
    path.write_bytes(b"x = 2\r\n")
    assert "OK" in tools.check_diff(project)
    path.write_bytes(b"x = 3  # PRIVATE  \r\n")
    with pytest.raises(ToolError, match="check_failed") as error:
        tools.check_diff(project)
    assert error.value.exit_code
    assert "tests/test_sample.py:1" in error.value.detail
    assert "PRIVATE" not in error.value.detail


def test_only_explicit_python_targets_and_no_argument_files(project: Path) -> None:
    with patch.object(tools, "_python", side_effect=AssertionError):
        for target in (
            "tests",
            "",
            "tests/test_sample.py::-q",
            "tests/test_sample.py::Bad[1]",
            "tests/test_sample.py::test_x -q",
            "tests/../tests/test_sample.py",
        ):
            with pytest.raises(ToolError, match="invalid_test"):
                tools.run_tests(project, target)
        for target in ("@args.py", "--fix.py", "README.md", "tests/test_missing.py"):
            with pytest.raises(ToolError):
                tools.run_lint(project, target)
    with pytest.raises(ToolError, match="unavailable"):
        tools.type_check(project, "tests/test_sample.py")


def test_verification_only_reports_approved_diagnostics(project: Path) -> None:
    node = "tests/test_sample.py::Suite::test_case"
    output = f"PRIVATE\n=== short test summary info ===\nPASSED {node}\n1 passed in 0.3s"
    with patch.object(tools, "_python", return_value=(0, output)) as run:
        assert tools.run_tests(project, node) == f"{node}: 1 passed"
        assert tools.run_tests(project, node.replace("/", "\\")) == f"{node}: 1 passed"
        assert run.call_args.args[-2:] == ("--", node)
        assert "-rfEp" in run.call_args.args
        assert "--show-capture=no" in run.call_args.args
    for code, report in (
        (1, "FAILED tests/test_sample.py::test_bad - PRIVATE\n1 failed in 0.1s"),
        (0, "1 skipped in 0.1s"),
        (5, "no tests ran in 0.2s"),
    ):
        with (
            patch.object(tools, "_python", return_value=(code, report)),
            pytest.raises(ToolError) as err,
        ):
            tools.run_tests(project, node)
        assert err.value.exit_code == code and "PRIVATE" not in err.value.detail
    for method, label in ((tools.run_lint, "F401"), (tools.type_check, "[arg-type]")):
        path = "tests/test_sample.py"
        with patch.object(tools, "_python", return_value=(0, "PRIVATE")):
            assert method(project, path).endswith("OK: " + path)
            assert method(project, path.replace("/", "\\")).endswith("OK: " + path)
        output = f"{path}:2:2: F401 PRIVATE\n{path}:3: error: PRIVATE [arg-type]"
        with (
            patch.object(tools, "_python", return_value=(1, output)),
            pytest.raises(ToolError) as err,
        ):
            method(project, path)
        assert label in err.value.detail and "PRIVATE" not in err.value.detail
        assert err.value.exit_code == 1


def test_explicit_test_node_requires_matching_passed_line(project: Path) -> None:
    node = "tests/test_sample.py::test_case"
    for prefix in ("", f"=== short test summary info ===\nPASSED {node}_other\n"):
        with (
            patch.object(tools, "_python", return_value=(0, prefix + "1 passed")),
            pytest.raises(ToolError, match="check_failed"),
        ):
            tools.run_tests(project, node)


def test_real_pytest_diagnostics_keep_only_approved_facts(project: Path) -> None:
    path = "tests/test_sample.py"
    (project / path).write_text(
        "def test_numeric():\n    assert 321 == 123\n"
        "def test_boolean():\n    assert None is False\n"
        "def test_message():\n    assert 'PRIVATE' == 'SECRET'\n"
        "def test_error():\n    raise ValueError('PRIVATE')\n",
        encoding="utf8",
    )

    detail = _real_pytest_failure(project, path).detail
    nodes = [f"{path}::test_{name}" for name in ("numeric", "boolean", "message", "error")]
    assert detail.splitlines() == [
        "4 failed",
        *nodes,
        "[1] L2 AssertionError == 未成立",
        "[2] L4 AssertionError None is False",
        "[3] L6 AssertionError",
        "[4] L8 ValueError",
    ]
    assert tools.split_test_failure(detail.partition("\n")[2]) == (nodes, False)
    subset = _real_pytest_failure(project, nodes[:2]).detail
    assert tools.split_test_failure(subset.partition("\n")[2]) == (nodes[:2], True)


def _real_pytest_failure(project: Path, target: str | list[str]) -> ToolError:
    def run(root: Path, *args: str) -> tuple[int, str]:
        return tools._execute(
            root, [sys.executable, "-I", "-B", "-X", "utf8", "-m", *args], git=False
        )

    with patch.object(tools, "_python", side_effect=run), pytest.raises(ToolError) as caught:
        tools.run_tests(project, target)
    return caught.value


@pytest.fixture
def narrow_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    # pytest 在 CI 中不裁剪短摘要，即使终端宽度有限。
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("BUILD_NUMBER", raising=False)
    monkeypatch.setenv("COLUMNS", "80")


@pytest.mark.usefixtures("narrow_terminal")
@pytest.mark.parametrize(
    ("ids", "second_category"),
    [("['id - a', 'id - b']", " ValueError"), ("['id - a', 'long' * 25]", "")],
)
def test_parameter_failures_keep_positions_without_values(
    project: Path, ids: str, second_category: str
) -> None:
    path = "tests/test_sample.py"
    node = f"{path}::test_pair"
    (project / path).write_text(
        "import pytest\n"
        f"@pytest.mark.parametrize('n', [317, 319], ids={ids})\n"
        "def test_pair(n):\n"
        "    if n == 317:\n        assert n == 912\n"
        "    raise ValueError('PRIVATE')\n",
        encoding="utf8",
    )
    failure = _real_pytest_failure(project, path)
    assert failure.detail.splitlines() == [
        "2 failed",
        node,
        node,
        "[1] ? 未定位（参数化排查 L5 AssertionError）",
        f"[2] ? 未定位（参数化排查 L6{second_category}）",
    ]
    with pytest.raises(ToolError) as combined:
        tools.format_python_checks(["diff OK", "ruff OK", "mypy OK"], failure)
    assert combined.value.detail.endswith("[run_tests] 失败\n" + failure.detail)
    with pytest.raises(ValueError):
        tools.split_test_failure(failure.detail.partition("\n")[2])


@pytest.mark.usefixtures("narrow_terminal")
def test_parameter_assertion_explanations_never_leave_the_sandbox(project: Path) -> None:
    path = "tests/test_sample.py"
    expressions = [
        "get(n).real == 0",
        "int(str(n)) == 0",
        "dict(size=n).get('size') == 0",
        "n == 0, 'PRIVATE'",
        "n == [1, 22]",
    ]
    source = "import pytest\ndef get(n): return n\n"
    nodes, details = [], []
    for i, expression in enumerate(expressions):
        source += (
            "@pytest.mark.parametrize('n', [317, 319])\n"
            f"def test_{i}(n):\n    assert {expression}\n"
        )
        for _ in range(2):
            nodes.append(f"{path}::test_{i}")
            details.append(f"[{len(nodes)}] ? 未定位（参数化排查 L{5 + i * 3} AssertionError）")
    (project / path).write_text(source, encoding="utf8")
    detail = _real_pytest_failure(project, path).detail
    assert detail.splitlines() == ["10 failed", *nodes, *details]
    with pytest.raises(ValueError):
        tools.split_test_failure(detail.partition("\n")[2])


def test_single_parameter_failure_is_not_recheck_evidence(project: Path) -> None:
    path = "tests/test_sample.py"
    node = f"{path}::test_pair"
    (project / path).write_text(
        "import pytest\n@pytest.mark.parametrize('n', [317, 319])\n"
        "def test_pair(n):\n    assert n == 317\n",
        encoding="utf8",
    )
    detail = _real_pytest_failure(project, node).detail
    assert detail == f"1 failed, 1 passed\n{node}\n[1] ? 未定位（参数化排查 L4 AssertionError）"
    with pytest.raises(ValueError):
        tools.split_test_failure(detail.partition("\n")[2])


def test_parameter_hints_require_complete_matching_group(project: Path) -> None:
    path = "tests/test_sample.py"
    node = f"{path}::test_case"
    (project / path).write_text(
        "def helper():\n    assert False\ndef test_case():\n    assert True\n"
        "def test_other():\n    assert False\n",
        encoding="utf8",
    )
    first = f"E   assert False\n{path}:4: assert False\n"
    second = f"E   ValueError: PRIVATE\n{path}:4: ValueError: PRIVATE\n"
    one = f"FAILED {node}[a] - assert False\n"
    two = f"FAILED {node}[b] - ValueError: PRIVATE\n"
    for trace, reports in (
        (first + second, one + two.replace("[b]", "")),
        (first + second, one + two.replace("FAILED", "ERROR")),
        (first + second, one + two.replace("[b]", "[a]")),
        (first + second + first, one + two),
        (first + second.replace(":4:", ":2:"), one + two),
        (first + second.replace(":4:", ":6:"), one + two),
        (second + first, one + two),
        ("E   PRIVATE\n" + first + second, one + two),
        ("___ Captured stdout call ___\n" + first + second, one + two),
        (first + second, one + two.replace("[b]", "[b] - forged]")),
        (first, one + two),
    ):
        output = f"=== FAILURES ===\n{trace}=== short test summary info ===\n{reports}2 failed"
        detail = tools._failure_detail(project, [path], output.splitlines(), "2 failed")
        assert detail.splitlines() == ["2 failed", node, node, "[1] ? 未定位", "[2] ? 未定位"]
        with pytest.raises(ValueError):
            tools.split_test_failure(detail.partition("\n")[2])


@pytest.mark.usefixtures("narrow_terminal")
def test_real_pytest_hints_are_not_recheck_evidence(project: Path) -> None:
    path = "tests/test_sample.py"
    long_name = "long_" + "name" * 24
    (project / path).write_text(
        "import sqlite3\nimport pytest\n"
        "def helper():\n    raise ValueError('PRIVATE')\n"
        "def test_call():\n    helper()\n"
        "def test_db():\n    sqlite3.connect(':memory:').execute('select * from PRIVATE')\n"
        "def test_raise():\n    with pytest.raises(ValueError):\n        pass\n"
        f"def test_{long_name}():\n    raise sqlite3.IntegrityError('PRIVATE')\n",
        encoding="utf8",
    )

    failure = _real_pytest_failure(project, path)
    detail = failure.detail
    nodes = [f"{path}::test_{name}" for name in ("call", "db", "raise", long_name)]
    assert detail.splitlines() == [
        "4 failed",
        *nodes,
        "[1] ? 未定位（排查入口 L5，非出错行）",
        "[2] L8 未定位（排查提示 sqlite3.OperationalError）",
        "[3] L10 未定位（排查提示 未抛出预期异常）",
        "[4] L13 未定位",
        "本批未定位回溯类别（不归因到用例） ValueError × 1",
    ]
    with pytest.raises(ToolError) as combined:
        tools.format_python_checks(["diff OK", "ruff OK", "mypy OK"], failure)
    assert combined.value.detail.endswith("[run_tests] 失败\n" + detail)
    for index, node in enumerate(nodes, 1):
        with pytest.raises(ValueError):
            tools.split_test_failure(
                node + "\n" + detail.splitlines()[len(nodes) + index].replace(f"[{index}]", "[1]")
            )
    single = _real_pytest_failure(project, nodes[-1]).detail
    assert single == f"1 failed\n{nodes[-1]}\n[1] L13 未定位（排查提示 sqlite3.IntegrityError）"
    with pytest.raises(ValueError):
        tools.split_test_failure(single.partition("\n")[2])


@pytest.mark.parametrize(
    ("test_body", "name", "entry"),
    [
        ("def test_case():\n    denied()\n", "test_case", 3),
        (
            "class TestGroup:\n    def test_case(self):\n        denied()\n",
            "TestGroup::test_case",
            4,
        ),
    ],
)
def test_exact_pytest_node_keeps_unlocated_environment_category(
    project: Path, test_body: str, name: str, entry: int
) -> None:
    path = "tests/test_sample.py"
    (project / path).write_text(
        "def denied():\n    raise PermissionError('PRIVATE')\n" + test_body, encoding="utf8"
    )
    node = f"{path}::{name}"
    failure = _real_pytest_failure(project, node)
    assert failure.detail == (
        f"1 failed\n{node}\n[1] ? 未定位（排查入口 L{entry}，非出错行，环境异常 PermissionError）"
    )
    with pytest.raises(ValueError):
        tools.split_test_failure(failure.detail.partition("\n")[2])
    by_file = _real_pytest_failure(project, path)
    assert by_file.detail == f"1 failed\n{node}\n[1] ? 未定位（排查入口 L{entry}，非出错行）"


def test_exact_pytest_environment_hint_requires_complete_matching_evidence(project: Path) -> None:
    path = "tests/test_sample.py"
    node = f"{path}::test_case"
    (project / path).write_text("def test_case():\n    pass\n", encoding="utf8")
    message = "PermissionError: PRIVATE"
    frame = f"E   {message}\nbackend/helper.py:4: {message}\n"
    cropped = (
        f"=== FAILURES ===\n{frame}=== short test summary info ===\n"
        f"FAILED {node} - PermissionError: PRI...\n1 failed"
    )
    assert tools._failure_detail(project, [node], cropped.splitlines(), "1 failed") == (
        f"1 failed\n{node}\n[1] ? 未定位（排查入口 L1，非出错行，环境异常 PermissionError）"
    )
    other = "tests/test_other.py::test_other"
    for targets, trace, outcome, report, summary in (
        ([node, other], frame, f"FAILED {node}", message, "1 failed"),
        ([node], frame, f"FAILED {node}[PRIVATE]", message, "1 failed"),
        ([node], frame, f"ERROR {node}", message, "1 error"),
        ([node], frame, f"ERROR {other}\nFAILED {node}", message, "1 failed"),
        ([node], frame, f"FAILED {node}", "", "1 failed"),
        ([node], frame, f"FAILED {node}", "PermissionError...", "1 failed"),
        ([node], frame, f"FAILED {node}", "PermissionErro...", "1 failed"),
        ([node], frame, f"FAILED {node}", "PermissionError: OTHER...", "1 failed"),
        (
            [node],
            frame.replace("PRIVATE", "PRI..."),
            f"FAILED {node}",
            "PermissionError: PRI...",
            "1 failed",
        ),
        ([node], frame, f"FAILED {node}", "FileNotFoundError: PRIVATE", "1 failed"),
        ([node], frame.split("\n", 1)[1], f"FAILED {node}", message, "1 failed"),
        ([node], frame + "E   PRIVATE\n", f"FAILED {node}", message, "1 failed"),
        ([node], frame + frame, f"FAILED {node}", message, "1 failed"),
        (
            [node],
            frame.replace("backend/helper.py", "tests/test_other.py"),
            f"FAILED {node}",
            message,
            "1 failed",
        ),
    ):
        output = (
            f"=== FAILURES ===\n{trace}=== short test summary info ===\n"
            f"{outcome} - {report}\n{summary}"
        )
        detail = tools._failure_detail(project, targets, output.splitlines(), summary)
        assert "未定位" in detail
        assert "PermissionError" not in detail and "PRIVATE" not in detail


def test_desktop_preflight_distinguishes_test_identity_from_old_behavior(project: Path) -> None:
    path = "tests/test_sample.py"
    node = f"{path}::test_elapsed"
    repository = Path(__file__).resolve().parents[1]
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf8")
    source = f"""\
import sys
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, {str(repository)!r})
from backend.config.settings import DevelopmentSettings
from workbench.models.codex_workspace import CHILD_MARKER
from workbench.workflow import desktop_delivery, task_store


def test_elapsed(monkeypatch):
    root = Path.cwd().resolve()
    monkeypatch.setattr(desktop_delivery, '_ROOT', root)
    monkeypatch.setattr(desktop_delivery, 'get_development_settings',
                        lambda: DevelopmentSettings(enabled=True))
    monkeypatch.setattr(task_store, '_get_task_path', lambda: root / 'fixture.sqlite3')
    monkeypatch.setenv(CHILD_MARKER, '1')
    monkeypatch.setenv('CODEX_THREAD_ID', uuid4().hex)
    # DESKTOP_FIXTURE
    desktop_delivery.start_desktop_task(desktop_delivery.DesktopTaskStart(
        task_id=uuid4().hex, summary='Synthetic fixture', real_task=True))
    assert int(timedelta(milliseconds=1001).total_seconds() * 1000) == 1001
"""
    test_file = project / path
    test_file.write_text(source, encoding="utf8")
    denied = _real_pytest_failure(project, node).detail
    assert "PermissionError" in denied and "非出错行" in denied, denied
    assert not (project / "fixture.sqlite3").exists()
    with pytest.raises(ValueError):
        tools.split_test_failure(denied.partition("\n")[2])

    test_file.write_text(
        source.replace("# DESKTOP_FIXTURE", "monkeypatch.delenv(CHILD_MARKER)"), encoding="utf8"
    )
    baseline = _real_pytest_failure(project, node).detail
    assert "AssertionError == 未成立" in baseline and "PermissionError" not in baseline, baseline
    assert (project / "fixture.sqlite3").is_file()
    assert tools.split_test_failure(baseline.partition("\n")[2]) == ([node], True)


@pytest.mark.usefixtures("narrow_terminal")
def test_unlocated_failures_only_summarize_approved_categories(project: Path) -> None:
    path = "tests/test_sample.py"
    source = (
        "from pydantic import BaseModel\nimport sqlite3\n"
        "class Model(BaseModel):\n    quantity: int\n"
        "def validate():\n    Model.model_validate({'quantity': 'PRIVATE'})\n"
        "def query():\n    sqlite3.connect(':memory:').execute('select * from PRIVATE')\n"
        "def compare():\n    assert 812 == 403\n"
        "def denied():\n    raise PermissionError('PRIVATE')\n"
        "def unknown():\n    raise RuntimeError('PRIVATE')\n"
    )
    names = ["validate", "query", "compare", "denied", "unknown", "query"]
    for i, name in enumerate(names):
        source += f"def test_{i}():\n    {name}()\n"
    (project / path).write_text(source, encoding="utf8")
    failure = _real_pytest_failure(project, path)
    details = [f"[{i + 1}] ? 未定位（排查入口 L{15 + i * 2}，非出错行）" for i in range(len(names))]
    assert failure.detail.splitlines() == [
        "6 failed",
        *(f"{path}::test_{i}" for i in range(len(names))),
        *details,
        "本批未定位回溯类别（不归因到用例） AssertionError × 1、ValidationError × 1、"
        "sqlite3.OperationalError × 2",
    ]
    with pytest.raises(ValueError):
        tools.split_test_failure(failure.detail.partition("\n")[2])
    # 组合回执只剩下原详情的空间时，整行舍弃可选汇总。
    completed = ["diff OK", "ruff OK", "mypy OK"]
    base, _, hint = failure.detail.rpartition("\n")
    budget = 4000 - len(tools._check_summary(completed)) - 1
    padded = base.ljust(budget)
    with pytest.raises(ToolError) as combined:
        tools.format_python_checks(completed, ToolError("check_failed", padded + "\n" + hint, 1))
    assert combined.value.detail.endswith(padded)


def test_unlocated_failure_summary_excludes_unverified_traces(project: Path) -> None:
    path = "tests/test_sample.py"
    node = f"{path}::test_case"
    (project / path).write_text("def test_case():\n    pass\n", encoding="utf8")
    message = "ValueError: PRIVATE"
    frame = f"E   {message}\nbackend/helper.py:4: {message}\n"
    for trace, suffix, report in (
        (frame, "[PRIVATE]", message),
        (frame, "", "KeyError: PRIVATE"),
        (frame.replace("E   Value", "E   Key"), "", message),
        (frame + "E   PRIVATE\n", "", message),
        (frame + frame, "", message),
        (frame.replace("backend/helper.py", "tests/test_other.py"), "", message),
        ("___ Captured stdout call ___\n" + frame, "", message),
    ):
        output = (
            f"=== FAILURES ===\n{trace}=== short test summary info ===\n"
            f"FAILED {node}{suffix} - {report}\n1 failed"
        )
        detail = tools._failure_detail(project, [path], output.splitlines(), "1 failed")
        assert "未定位" in detail and "本批" not in detail and "PRIVATE" not in detail
        with pytest.raises(ValueError):
            tools.split_test_failure(detail.partition("\n")[2])


@pytest.mark.usefixtures("narrow_terminal")
@pytest.mark.parametrize("both_assert", [False, True])
def test_cross_called_tests_cannot_claim_another_failure(project: Path, both_assert: bool) -> None:
    path = "tests/test_sample.py"
    name = "test_a_" + "long" * 24
    inner = "assert 1 == 2" if both_assert else "raise sqlite3.OperationalError('PRIVATE')"
    outer = "test_b(True)" if both_assert else "helper()"
    (project / path).write_text(
        "import sqlite3\ndef helper():\n    raise ValueError('PRIVATE')\n"
        f"def {name}(nested=False):\n    if nested:\n        {inner}\n    {outer}\n"
        f"def test_b(nested=False):\n    if nested:\n        assert 2 == 3\n    {name}(True)\n"
        "def test_other():\n    assert None is False\n",
        encoding="utf8",
    )
    detail = _real_pytest_failure(project, path).detail
    assert detail.splitlines() == [
        "3 failed",
        f"{path}::{name}",
        f"{path}::test_b",
        f"{path}::test_other",
        "[1] ? 未定位（排查入口 L4，非出错行）",
        "[2] ? 未定位（排查入口 L8，非出错行）",
        "[3] L13 AssertionError None is False",
    ]
    with pytest.raises(ValueError):
        tools.split_test_failure(detail.partition("\n")[2])


def test_real_pytest_keeps_failure_order_across_files(project: Path) -> None:
    paths = ["tests/test_z.py", "tests/test_a.py"]
    for path, assertion in zip(paths, ["None is False", "True is None"], strict=True):
        (project / path).write_text(f"def test_case():\n    assert {assertion}\n", encoding="utf8")
    detail = _real_pytest_failure(project, paths).detail
    nodes = [f"{path}::test_case" for path in paths]
    assert detail.splitlines() == [
        "2 failed",
        *nodes,
        "[1] L2 AssertionError None is False",
        "[2] L2 AssertionError True is None",
    ]
    assert tools.split_test_failure(detail.partition("\n")[2]) == (nodes, True)


def test_incomplete_failure_lists_do_not_reassign_frames(project: Path) -> None:
    path = "tests/test_sample.py"
    node = f"{path}::test_case"
    (project / path).write_text("def test_case():\n    assert False\n", encoding="utf8")
    frame = f"{path}:2: assert False"
    failed = f"FAILED {node}"
    for locations, reports, summary in (
        ([frame, "other.py:2: assert False"], [failed], "1 failed"),
        ([], [failed], "1 failed"),
        ([frame], [failed], "2 failed"),
        ([frame], ["FAILED tests/test_other.py::test_other", failed], "1 failed"),
    ):
        lines = [
            "=== FAILURES ===",
            *locations,
            "=== short test summary info ===",
            *reports,
            summary,
        ]
        detail = tools._failure_detail(project, [path], lines, summary)
        assert detail == f"{summary}\n{node}\n[1] ? 未定位"
        with pytest.raises(ValueError):
            tools.split_test_failure(detail.partition("\n")[2])


def test_pytest_hints_require_matching_frame_and_summary(project: Path) -> None:
    path = "tests/test_sample.py"
    node = f"{path}::test_case"
    (project / path).write_text(
        "def test_case():\n    pass\ndef test_other():\n    pass\n", encoding="utf8"
    )
    message = "sqlite3.OperationalError: PRIVATE"
    frame = f"E   {message}\n{path}:2: {message}\n"
    for trace, suffix, report in (
        (frame, "", "sqlite3.DatabaseError: PRIVATE"),
        (frame.partition("\n")[2], "", message),
        (frame, "[PRIVATE]", "sqlite3.DatabaseError: PRIVATE"),
        (frame + frame, "", message),
        (frame.replace(":2:", ":4:"), "", message),
        ("___ Captured stdout call ___\n" + frame, "", message),
        ("=== warnings summary ===\n" + frame, "", message),
        (frame.replace("OperationalError", "PRIVATE"), "", "sqlite3.PRIVATE: PRIVATE"),
    ):
        output = (
            f"=== FAILURES ===\n{trace}=== short test summary info ===\n"
            f"FAILED {node}{suffix} - {report}\n1 failed"
        )
        with (
            patch.object(tools, "_python", return_value=(1, output)),
            pytest.raises(ToolError) as caught,
        ):
            tools.run_tests(project, path)
        detail = caught.value.detail
        assert "PRIVATE" not in detail and "sqlite3" not in detail and "排查提示" not in detail
        if ":4:" not in trace:
            assert "排查入口" not in detail
        with pytest.raises(ValueError):
            tools.split_test_failure(detail.partition("\n")[2])
    # 参数化单例在三处信息一致时也只传固定类型，不泄漏 ID 或开放复验。
    output = (
        f"=== FAILURES ===\n{frame}=== short test summary info ===\n"
        f"FAILED {node}[PRIVATE] - {message}\n1 failed"
    )
    detail = tools._failure_detail(project, [path], output.splitlines(), "1 failed")
    assert detail == f"1 failed\n{node}\n[1] ? 未定位（参数化排查 L2 sqlite3.OperationalError）"
    with pytest.raises(ValueError):
        tools.split_test_failure(detail.partition("\n")[2])


@pytest.mark.parametrize(
    ("suffix", "message", "label"),
    [
        ("", "PermissionError: PRIVATE", "L2 PermissionError"),
        ("", "UnknownError: PRIVATE", "L2 未定位"),
        ("[PRIVATE]", "assert 2 == 3", "? 未定位"),
        ("", "assert True\ntests/test_sample.py:2: assert True", "? 未定位"),
    ],
)
def test_pytest_ambiguous_and_environment_failures(
    project: Path, suffix: str, message: str, label: str
) -> None:
    path = "tests/test_sample.py"
    node = path + "::test_case"
    (project / path).write_text("def test_case():\n    assert False\n", encoding="utf8")
    report = (
        f"=== FAILURES ===\n{path}:2: {message}\n=== short test summary info ===\n"
        f"FAILED {node}{suffix} - PRIVATE\n1 failed"
    )
    with (
        patch.object(tools, "_python", return_value=(1, report)),
        pytest.raises(ToolError) as caught,
    ):
        tools.run_tests(project, path)
    assert caught.value.detail == f"1 failed\n{node}\n[1] {label}"
    with pytest.raises(ValueError):
        tools.split_test_failure(caught.value.detail.partition("\n")[2])


def test_rejects_unverified_or_arbitrary_diagnostic_lines() -> None:
    node = "tests/test_sample.py::test_case"
    assert tools.split_test_failure(node) == ([node], False)
    for extra in (
        "[1] L0 AssertionError",
        "[1] L8 AssertionError PRIVATE",
        "[1] L3 ValueError == 未成立",
        "[2] L4 AssertionError",
        "[1] L2 AssertionError\n[2] L3 AssertionError",
        f"{node}\n[1] L2 AssertionError\n[2] L3 AssertionError",
    ):
        with pytest.raises(ValueError):
            tools.split_test_failure(node + "\n" + extra)


def test_diagnostics_ignore_untrusted_sections_and_mismatched_frames(project: Path) -> None:
    path = "tests/test_sample.py"
    (project / path).write_text(
        "def test_one():\n    assert 1 == 2\ndef test_two():\n    assert 2 == 3\n",
        encoding="utf8",
    )
    footer = f"=== short test summary info ===\nFAILED {path}::test_one\n1 failed"
    frame = f"{path}:2: assert 1 == 2\n"
    for prefix in (
        frame,
        frame + "=== FAILURES ===\n",
        "=== FAILURES ===\n___ Captured stdout call ___\n" + frame,
        "=== FAILURES ===\n=== warnings summary ===\n" + frame,
        f"=== FAILURES ===\n{path}:4: assert 2 == 3\n",
        "=== FAILURES ===\n" + frame + "=== short test summary info ===\n",
    ):
        with (
            patch.object(tools, "_python", return_value=(1, prefix + footer)),
            pytest.raises(ToolError) as caught,
        ):
            tools.run_tests(project, path)
        assert "AssertionError" not in caught.value.detail
        with pytest.raises(ValueError):
            tools.split_test_failure(caught.value.detail.partition("\n")[2])


def test_combined_diff_preserves_both_sections_and_truncation(project: Path) -> None:
    (project / "tests/test_sample.py").write_text("x = 2\n" * 1200, encoding="utf8")
    (project / "tests/test_new.py").touch()
    text = tools.git_diff(project, include_status=True)
    assert len(text) <= 4000 and "?? tests/test_new.py" in text
    assert "+x = 2" in text and text.endswith("… [truncated]")


def test_batch_checks_validate_before_running_and_deduplicate(project: Path) -> None:
    first, second = "tests/test_sample.py", "tests/test_new.py"
    (project / second).touch()
    for check in (tools.run_tests, tools.run_lint, tools.type_check):
        with patch.object(tools, "_python") as run:
            for paths in ([], [first] * 9, [first, "@args.py"], [first, "../outside.py"]):
                with pytest.raises(ToolError):
                    check(project, paths)
            run.assert_not_called()
            run.return_value = (
                0,
                "=== short test summary info ===\n"
                f"PASSED {first}::test_a\nPASSED {second}::test_b\n2 passed in 1s",
            )
            result = check(project, [first, second, first.replace("/", "\\")])
            assert first in result and second in result
            run.assert_called_once()
            assert run.call_args.args[-3:] == ("--", first, second)


def test_batch_requires_pass_evidence_for_each_pytest_target(project: Path) -> None:
    path = "tests/test_sample.py"
    targets = [path, f"{path}::test_one"]
    header = "=== short test summary info ===\n"
    with patch.object(tools, "_python") as run:
        warning = "=== warnings summary (final) ===\nPRIVATE\n"
        run.return_value = (0, f"{header}PASSED {path}::test_one[0]\n{warning}1 passed in 1s")
        assert "1 passed" in tools.run_tests(project, targets)
        for details in ("", header + f"PASSED {path}::test_one_more\n"):
            run.return_value = (0, details + "1 passed, 1 skipped in 1s")
            with pytest.raises(ToolError, match="check_failed"):
                tools.run_tests(project, targets)


def test_child_output_cap_and_deadline(tmp_path: Path) -> None:
    command = [sys.executable, "-I", "-B", "-c", "print('x' * 200)"]
    with patch.object(tools, "_MAX_OUTPUT", 64), pytest.raises(ToolError, match="output_limit"):
        tools._execute(tmp_path, command, git=False)
    with (
        patch.object(tools, "monotonic", side_effect=[0, 91]),
        pytest.raises(ToolError, match="timeout"),
    ):
        tools._execute(tmp_path, command, git=False)


def test_verify_python_validates_all_targets_before_any_check(project: Path) -> None:
    path = "tests/test_sample.py"
    with patch.object(tools, "_execute", side_effect=AssertionError):
        for invalid in (
            [],
            [path] * 9,
            [path, "../outside.py"],
            [path, "tests/test_missing.py"],
            [path, "tests/test_swe_hidden.py"],
            [path, "@args.py"],
        ):
            with pytest.raises(ToolError):
                tools.verify_python(project, invalid, path)
            with pytest.raises(ToolError):
                tools.verify_python(project, path, invalid)
        with pytest.raises(ToolError, match="invalid_test"):
            tools.verify_python(project, path, [path, path + "::--collect-only"])


def test_verify_python_first_step_is_read_only_and_checks_all_changes(project: Path) -> None:
    path = "tests/test_sample.py"
    other = "tests/test_other.py"
    (project / other).touch()
    with patch.object(tools, "_python", side_effect=AssertionError):
        assert "未执行" in tools.verify_python(project, other, [other + "::test_case"])
        (project / path).write_bytes(b"x = 2  # PRIVATE   \n")
        with pytest.raises(ToolError, match="check_failed") as error:
            tools.verify_python(project, [other], other)
        assert path in error.value.detail and "PRIVATE" not in error.value.detail


def test_python_checks_have_fixed_order_and_separate_targets() -> None:
    paths = ["backend/first.py", "backend/second.py"]
    test = "tests/test_sample.py::test_case"
    assert tools.split_python_checks(paths, test) == [
        ("verify_python", {"path": paths, "tests": test}),
        ("run_lint", {"path": paths}),
        ("type_check", {"path": paths}),
        ("run_tests", {"path": test}),
    ]


def test_python_checks_require_complete_receipts_and_retain_summary() -> None:
    completed = [
        "范围内无改动，未执行 git diff --check。",
        "ruff OK: backend/first.py",
        "mypy OK: backend/first.py",
        "tests/test_sample.py::test_case: 2 passed, 1 skipped",
    ]
    text = tools.format_python_checks(completed)
    assert all(line in text for line in (completed[0], "ruff OK", "mypy OK", "2 passed, 1 skipped"))
    assert "backend/first.py" not in text and "test_sample.py" not in text
    for invalid in ([], completed[:-1], [*completed, "extra"], [*completed[:-1], " "]):
        with pytest.raises(ToolError, match="internal_error"):
            tools.format_python_checks(invalid)
    with pytest.raises(ToolError, match="internal_error"):
        tools.format_python_checks(completed, ToolError("timeout"))


@pytest.mark.parametrize("count", range(4))
@pytest.mark.parametrize("code", [None, 0, 1])
def test_python_checks_retain_first_failure_and_remaining_steps(
    count: int, code: int | None
) -> None:
    failure = ToolError("check_failed", "backend/first.py:1 F401\n" * 300, code)
    with pytest.raises(ToolError, match="check_failed") as error:
        tools.format_python_checks(["OK"] * count, failure)
    detail = error.value.detail
    assert error.value.exit_code == code
    assert len(detail) <= 4000 and detail.endswith("… [truncated]")
    assert detail.count("完成") == count
    assert detail.count("失败") == 1 and detail.count("未执行") == 3 - count
    assert "backend/first.py:1 F401" in detail


@pytest.mark.parametrize("change", ["clean", "dependency", "config", "stamp", "failure", "wrong"])
def test_type_cache_rechecks_modules_and_never_shares_results(project: Path, change: str) -> None:
    target = "tests/test_sample.py"
    dependency = project / "inputs.py"
    dependency.write_bytes(b"value = 1")
    observed: list[tuple[str, ...]] = []
    folders: list[Path] = []

    def run(root: Path, *args: str) -> tuple[int, str]:
        observed.append(args)
        if "--incremental" in args:
            directory = Path(args[3].removeprefix("--cache-dir="))
            assert directory.parent == project / ".mypy_cache"
            folders.append(directory)
            version = directory / "3.12"
            if not version.exists():
                version.mkdir()
                with closing(sqlite3.connect(version / "cache.db")) as db:
                    db.execute("CREATE TABLE files2 (path TEXT, data BLOB)")
                    db.execute(
                        "INSERT INTO files2 VALUES ('inputs.meta.ff', ?)",
                        (bytes([cache_version(), CACHE_VERSION]),),
                    )
                    db.commit()
        return (1, "") if change == "failure" and len(observed) == 1 else (0, "")

    def sandbox(
        exe: str, root: Path, verify: bool, jobs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        assert verify and len(jobs) == 1 and jobs[0]["arguments"] == {"path": target}
        replies = agent_tools._run_jobs(root, verify, jobs)
        if change == "wrong" and len(observed) == 1:
            replies[0]["reply"] = agent_tools._result("mypy OK: wrong.py")
        return replies

    def verify() -> bool:
        reply = agent_tools.call_tool("codex", project, True, "type_check", {"path": target})
        return bool(reply["success"])

    with (
        patch.object(agent_tools, "_sandbox", side_effect=sandbox),
        patch.object(tools, "_python", side_effect=run),
        patch("mypy.cache.CacheMeta") as cache,
    ):
        module = cache.read.return_value
        module.path = dependency.name
        module.size = dependency.stat().st_size
        module.hash = hash_digest(dependency.read_bytes())
        with tool_cache.tool_session():
            assert verify() == (change != "failure")
            if change == "dependency":
                info = dependency.stat()
                dependency.write_bytes(b"value = 2")
                os.utime(dependency, ns=(info.st_atime_ns, info.st_mtime_ns))
            elif change == "config":
                (project / "pyproject.toml").write_text("[tool.mypy]\nstrict=true\n")
            elif change == "stamp":
                (folders[0] / "3.12/cache.db").write_bytes(b"tampered")
            assert verify()
            assert ("--incremental" in observed[1]) == (change == "clean")
            if change == "clean":
                assert folders[0] == folders[1]
            if change in ("failure", "config", "stamp", "wrong"):
                cache.read.assert_not_called()
        assert not folders[0].exists()
        with tool_cache.tool_session():
            assert verify()
            assert folders[-1] != folders[0]
        assert not folders[-1].exists()
        assert verify()
        assert len(observed) == 4 and "--no-incremental" in observed[-1]
