"""虚构 GP 评测副本，验证固定文件授权和逐项沙箱回执。"""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from workbench.models.codex_workspace import evaluation_workspace
from workbench.retrieval.code_index import parse_symbols
from workbench.tools import agent_tools
from workbench.tools.gp_workspace import GPTestFailure, GPWorkspace

_FILE = "workbench/monitor/backend/quiz_models.py"
_NEW = "tests/test_gp_run.py"
_PROBE = "tests/test_gp_verify.py"
_CASE = "test_only_questions_reach_model_and_no_telemetry"
_PUBLIC = "tests/test_quiz_eval.py"
_TARGETS = [_NEW, f"{_PUBLIC}::{_CASE}"]
_CLASS = "class Run(_Record):\n    id: Identifier"
_FIELD = "sample: int = Field(default=1)"
_SDK = "sdk_version: str = Field(min_length=1, max_length=40)"
_SDK_TEST = [
    "def test_sdk():",
    "    assert Run(**_payload(sdk_version='demo')).sdk_version == 'demo'",
]
_TEST = [
    '@pytest.mark.parametrize("value", [1, 2])',
    "def test_sample(value: int) -> None:",
    "    assert Run(**_payload(sample=value)).sample == value",
]


@pytest.fixture
def root() -> Iterator[Path]:
    with evaluation_workspace("gpt-test") as path:
        (path / ".git").mkdir()
        (path / "tests").mkdir()
        source = path / _FILE
        source.parent.mkdir(parents=True)
        sample = f'''"""demo"""
from pydantic import Field
type Identifier = str
class _Record: pass
class Question:
    def _chinese(self): pass
    def _groups(self): pass
class Result: pass

{_CLASS}

    @model_validator(mode="after")
    def _check_run(self):
        if not self.id:
            raise ValueError("id")
        return self

def score_answer(): return 1
def unrelated(): pass
'''
        source.write_bytes(sample.replace("\n", "\r\n").encode())
        (path / "workbench/monitor/quiz_eval.py").write_text("def make():\n    return Run()")
        (source.parent / "quiz_store.py").write_text("Run.model_validate_json(data)")
        (path / _PUBLIC).write_text(f"def {_CASE}(): pass")
        (path / "tests/test_quiz_api.py").write_text(
            "def _library(): return Question()\n"
            "def _evaluate(progress):\n    progress(1)\n    return Run(results=[Result()])\n"
        )
        yield path


def test_only_active_evaluation_root() -> None:
    with evaluation_workspace("gpt-test") as root, pytest.raises(RuntimeError):
        GPWorkspace(root / "other", "mock", Mock())
    with pytest.raises(RuntimeError):
        GPWorkspace(root, "mock", Mock())


def _sdk_workspace(root: Path, declaration: str = _SDK) -> GPWorkspace:
    path = root / _FILE
    text = path.read_text().replace(_CLASS, f"{_CLASS}\n    {declaration}  # 40")
    text += f"\nclass Other:\n    {_SDK}\n"
    path.write_bytes(text.replace("\n", "\r\n").encode())
    return GPWorkspace(root, "mock", Mock())


def test_limit_catalog_and_selection_use_the_initial_snapshot(root: Path) -> None:
    folder = (root / _FILE).parent
    (folder / "quiz_api.py").write_text(
        "class PreviewInput: pass\nclass RunInput: pass\ndef create_quiz_router(): pass"
    )
    (folder / "quiz_store.py").write_text(
        "class ActiveRun: pass\nclass RunHistory: pass\ndef _runs(): pass\n"
        "def _execute(): pass\ndef unrelated(): pass"
    )
    caller = folder.parent / "quiz_eval.py"
    caller.write_text("def evaluate_dataset(): return Run()")
    (root / _PUBLIC).write_text(
        f"def _sample(): pass\ndef {_CASE}(): pass\n"
        "def test_no_retry_or_false_failure_on_inference_error(): pass"
    )
    sample = root / "tests/test_quiz_api.py"
    sample.write_text(
        sample.read_text()
        + "def test_run_is_exclusive_across_services_and_history_survives_edits(): pass"
    )
    workspace = _sdk_workspace(root)
    assert workspace.verified_catalog() is None
    with patch("workbench.tools.gp_workspace.parse_symbols", wraps=parse_symbols) as parse:
        catalog = workspace.limit_catalog()
        assert workspace.verified_catalog() == catalog
        workspace.read_limit([_FILE, _PUBLIC])
        workspace.read_limit([_PUBLIC, _FILE])
        assert parse.call_count == 6
    assert len(catalog.splitlines()) == 6 and _FILE in catalog and "evaluate_dataset" in catalog
    assert _SDK not in catalog and "unrelated" not in catalog
    paths = ["workbench/monitor/quiz_eval.py", _FILE]
    source = workspace.read_limit(paths)
    assert source.index("return Run()") < source.index(_SDK)
    assert "_library" not in source and "unrelated" not in source
    workspace.apply_limit_patch(_FILE, _SDK, _SDK.replace("40", "30"), _SDK_TEST)
    assert workspace.read_limit(paths) == source
    caller.write_text("def evaluate_dataset(): pass")
    with pytest.raises(RuntimeError, match="变更"):
        workspace.verified_catalog()
    with pytest.raises(RuntimeError, match="变更"):
        workspace.read_limit([_FILE])
    with pytest.raises(RuntimeError, match="变更"):
        workspace.diff()


@pytest.mark.parametrize(
    "paths",
    [[], [_FILE, _FILE], ["../" + _FILE], ["tests/test_swe_hidden.py"], [_FILE] * 5],
)
def test_limit_selection_rejects_invalid_paths(root: Path, paths: list[str]) -> None:
    with pytest.raises(ValueError, match="路径"):
        _sdk_workspace(root).read_limit(paths)


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        (_FILE, _SDK, _SDK),
        (_PUBLIC, _SDK, _SDK.replace("40", "64")),
        (_FILE, _SDK + "\n", _SDK.replace("40", "64")),
        (_FILE, _SDK.replace("40", "41"), _SDK.replace("40", "64")),
        (_FILE, _SDK, _SDK.replace("40", "64").replace("=1,", "=0,")),
        (_FILE, _SDK, _SDK.replace("40", "64") + "; open('private')"),
        (_FILE, _SDK, _SDK.replace("40", "257")),
    ],
)
def test_limit_patch_requires_single_verified_declaration(
    root: Path, path: str, before: str, after: str
) -> None:
    workspace = _sdk_workspace(root)
    original = (root / _FILE).read_bytes()
    with pytest.raises(ValueError):
        workspace.apply_limit_patch(path, before, after, _SDK_TEST)
    assert (root / _FILE).read_bytes() == original and not (root / _NEW).exists()


def test_limit_probe_keeps_original_patch_and_checks_all_cases(root: Path) -> None:
    workspace = _sdk_workspace(root)
    workspace.apply_limit_patch(_FILE, "    " + _SDK, _SDK.replace("40", "64"), _SDK_TEST)
    original = workspace.diff()
    probe = ["def test_first_new(): pass", "def test_maximum(): pass"]
    targets = [*_TARGETS, _PROBE]
    prefix = ", ".join(targets) + ": "
    with patch.object(agent_tools, "call_tool") as call:
        call.return_value = agent_tools._result(prefix + "4 passed")
        assert workspace.verify_limit(probe) == prefix + "4 passed"
        assert call.call_args.args[4] == {"path": targets}
        for count in (3, 5):
            call.return_value = agent_tools._result(prefix + f"{count} passed")
            with pytest.raises(RuntimeError, match="计数不符"):
                workspace.verify_limit(probe)
        for other in ("1 error", "2 errors", "1 skipped", "1 xfailed", "1 deselected"):
            call.return_value = agent_tools._result(
                f"1 failed, 2 passed, {other}\ntests/test_gp_run.py::test_sdk_7_padded_64",
                "check_failed",
                1,
            )
            with pytest.raises(RuntimeError, match="未能确认完整测试结果"):
                workspace.verify_limit(probe)
        call.return_value = agent_tools._result("1 failed, 3 passed", "check_failed", 1)
        with pytest.raises(GPTestFailure):
            workspace.verify_limit(probe)
        node = "tests/test_gp_run.py::test_sdk_7_padded_64"
        summary = f"1 failed, 3 passed\n{node}"
        call.return_value = agent_tools._result(
            summary + "\n[1] L2 PermissionError", "check_failed", 1
        )
        with pytest.raises(RuntimeError, match="未能确认完整测试结果"):
            workspace.verify_limit(probe)
        call.return_value = agent_tools._result(
            summary + "\n[1] L2 AssertionError", "check_failed", 1
        )
        with pytest.raises(GPTestFailure) as failure:
            workspace.verify_limit(probe)
        assert str(failure.value) == summary
        call.side_effect = RuntimeError("cancel")
        with pytest.raises(RuntimeError, match="cancel"):
            workspace.verify_limit(probe)
    assert workspace.diff() == original and not (root / _PROBE).exists()


def test_limit_probe_refuses_foreign_files_and_invalid_input(root: Path) -> None:
    workspace = _sdk_workspace(root)
    with pytest.raises(RuntimeError, match="开发补丁"):
        workspace.verify_limit(_SDK_TEST)
    workspace.apply_limit(64, _SDK_TEST)
    probe = root / _PROBE
    with patch.object(agent_tools, "call_tool") as call:
        with pytest.raises(ValueError, match="tests 第2行"):
            workspace.verify_limit(["def test_probe():", "    open('private')"])
        assert not probe.exists()
        probe.write_text("existing")
        with pytest.raises(FileExistsError):
            workspace.verify_limit(_SDK_TEST)
        call.assert_not_called()
        assert probe.read_text() == "existing"
        probe.unlink()
        call.side_effect = lambda *args, **kwargs: probe.write_text("foreign")
        with pytest.raises(RuntimeError, match="独立测试文件已变更"):
            workspace.verify_limit(_SDK_TEST)
        assert probe.read_text() == "foreign"


def test_limit_replaces_only_original_number_on_every_apply(root: Path) -> None:
    workspace = _sdk_workspace(root)
    original = (root / _FILE).read_bytes()
    for value in (1, 256, 23):
        workspace.apply_limit(value, _SDK_TEST)
        expected = original.replace(b"max_length=40", f"max_length={value}".encode(), 1)
        assert (root / _FILE).read_bytes() == expected
        diff = workspace.diff()
        assert f"max_length={value})  # 40" in diff
        assert "+def _payload(" in diff and "+def test_sdk():" in diff


@pytest.mark.parametrize("value", [True, False, 0, -1, 257, 7.5, "7", None])
def test_invalid_limit_stops_before_writes(root: Path, value: object) -> None:
    workspace = _sdk_workspace(root)
    original = (root / _FILE).read_bytes()
    with pytest.raises(ValueError, match="max_length"):
        workspace.apply_limit(value, _SDK_TEST)  # type: ignore[arg-type]
    assert original == (root / _FILE).read_bytes() and not (root / _NEW).exists()


@pytest.mark.parametrize(
    "declaration",
    [
        _SDK.replace("sdk_version", "other"),
        _SDK.replace("str", "int"),
        _SDK.replace("Field", "other.Field"),
        _SDK.replace("=1,", "=True,"),
        _SDK.replace("=1,", "=2,"),
        _SDK.replace("40", "41"),
        _SDK.replace("40", "20 + 20"),
        _SDK.replace("40", "40, strict=True"),
        _SDK + "\n    " + _SDK,
        _SDK + "\n    sdk_version = 'other'",
    ],
)
def test_reject_changed_limit_declaration(root: Path, declaration: str) -> None:
    workspace = _sdk_workspace(root, declaration)
    original = (root / _FILE).read_bytes()
    with pytest.raises(RuntimeError, match="sdk_version"):
        workspace.apply_limit(7, _SDK_TEST)
    assert original == (root / _FILE).read_bytes() and not (root / _NEW).exists()


@pytest.mark.parametrize("limit_first", [True, False])
def test_never_mix_edits_in_one_workspace(root: Path, limit_first: bool) -> None:
    workspace = _sdk_workspace(root)
    if limit_first:
        workspace.apply_limit(7, _SDK_TEST)
    else:
        workspace.apply_additions(_FIELD, _TEST)
    before = workspace.diff()
    with pytest.raises(RuntimeError, match="混用"):
        if limit_first:
            workspace.apply_additions(_FIELD, _TEST)
        else:
            workspace.apply_limit(7, _SDK_TEST)
    assert workspace.diff() == before


def test_limit_keeps_test_and_snapshot_guards(root: Path) -> None:
    workspace = _sdk_workspace(root)
    original = (root / _FILE).read_bytes()
    with pytest.raises(ValueError, match="tests 第2行"):
        workspace.apply_limit(7, ["def test_bad():", "    open('private')"])
    assert original == (root / _FILE).read_bytes() and not (root / _NEW).exists()
    (root / _FILE).write_text("foreign")
    with pytest.raises(RuntimeError, match="变更"):
        workspace.apply_limit(7, _SDK_TEST)


def test_public_scope_and_repair_diff(root: Path) -> None:
    workspace = GPWorkspace(root, "mock", Mock())
    source = workspace.read_source()
    assert "unrelated" not in source and "_groups" not in source
    assert "quiz_eval.py:2" in source and "quiz_store.py:1" in source
    assert _CLASS in source and "def score_answer" in source
    tests = workspace.read_tests()
    assert all(target in tests for target in _TARGETS)
    assert "Question()" in tests and "Result()" in tests
    original = (root / _FILE).read_bytes()
    workspace.apply_additions(_FIELD, _TEST)
    changed = original.replace(
        b"id: Identifier", b"id: Identifier\r\n    sample: int = Field(default=1)"
    )
    assert (root / _FILE).read_bytes() == changed
    generated = (root / _NEW).read_text(encoding="utf-8")
    assert tests in generated and "\n".join(_TEST) in generated
    assert "model_dump(exclude_unset=True)" in generated
    assert generated.index('data.update(id="current")') < generated.index("data.update(changes)")
    assert "+    sample:" in workspace.diff() and "+++ b/" + _NEW in workspace.diff()
    workspace.apply_additions(_FIELD.replace("default=1", "default=2"), ["def test_again(): pass"])
    diff = workspace.diff()
    assert "default=2" in diff and "default=1" not in diff and "test_again" in diff
    assert (root / _FILE).read_bytes() == changed.replace(b"default=1", b"default=2")


@pytest.mark.parametrize(
    "field",
    [
        "sample: str = Field('blue', max_length=12)",
        "sample: int = Field(default=2, ge=1)",
        "sample: bool = False",
        "sample: float = 3.5",
    ],
)
def test_simple_literal_field(root: Path, field: str) -> None:
    workspace = GPWorkspace(root, "mock", Mock())
    workspace.apply_additions(field, _TEST)
    assert f"+    {field}" in workspace.diff()


@pytest.mark.parametrize(
    "field",
    [
        "",
        "id: int",
        "_private: int",
        "model_config: str",
        "sample: int; other: int",
        "sample: str\nother: int",
        "sample: str; print('private')",
        "sample: str = str()",
        "sample: str = Field(default=str())",
        "sample: str = Field(default_factory=str)",
        "sample: str = other.Field()",
        "sample: str = (other := 'private')",
        "sample: str = open('private')",
        "sample: 'open()'",
        "sample: 'str' = 'blue'",
        "sample: list['private()'] = 'blue'",
        "sample: Annotated[str, 'private()'] = 'blue'",
        "sample: int | None = None",
        "sample: str = other",
        "sample: str = f'{other}'",
        "sample: str = 'a' * 3",
        "sample: str = Field(other)",
        "sample: str = Field(default=Field('private'))",
        "sample: str = Field(default='a', max_length=1 + 2)",
        "sample: str = Field(**{'default': 'private'})",
        "sample: str = Field(*('private',))",
        "sample: str = Field(default_factory='private')",
        "def private(): pass",
        "class Run(_Record): pass",
        "sample = Field(default=1)",
    ],
)
def test_invalid_field_before_either_write(root: Path, field: str) -> None:
    original = (root / _FILE).read_bytes()
    with pytest.raises(ValueError, match="field 第1行") as exc:
        GPWorkspace(root, "mock", Mock()).apply_additions(field, _TEST)
    assert "private" not in str(exc.value)
    assert original == (root / _FILE).read_bytes() and not (root / _NEW).exists()


@pytest.mark.parametrize(
    "lines,number",
    [
        ([], 1),
        (["import pytest"], 1),
        (["def _payload(): pass"], 1),
        (["def test_demo():", "    open('private')"], 2),
        (["def test_demo(): pass", "def test_demo(): pass"], 2),
        (["def test_bad(: pass"], 1),
        (["def test_bad():", "    import os"], 2),
        (["def test_demo(): pass", "test_demo()"], 2),
        (["@pytest.main", "def test_demo(): pass"], 1),
        (["def test_bad(tmp_path): tmp_path.write_text('private')"], 1),
        (["# coding: utf-7", "def test_demo(): pass"], 1),
    ],
)
def test_invalid_tests_report_line_only(root: Path, lines: list[str], number: int) -> None:
    original = (root / _FILE).read_bytes()
    with pytest.raises(ValueError, match=rf"tests 第{number}行") as exc:
        GPWorkspace(root, "mock", Mock()).apply_additions(_FIELD, lines)
    assert "private" not in str(exc.value)
    assert original == (root / _FILE).read_bytes() and not (root / _NEW).exists()


def test_refuse_existing_and_linked_files(root: Path) -> None:
    new = root / _NEW
    new.write_text("existing")
    with pytest.raises(RuntimeError):
        GPWorkspace(root, "mock", Mock())
    assert new.read_text() == "existing"
    new.unlink()
    workspace = GPWorkspace(root, "mock", Mock())
    (root / "linked.py").hardlink_to(root / _FILE)
    with pytest.raises(OSError):
        workspace.apply_additions(_FIELD, _TEST)
    assert not new.exists()


@pytest.mark.parametrize("name", [_FILE, _NEW, _PUBLIC])
def test_no_overwriting_foreign_changes(root: Path, name: str) -> None:
    workspace = GPWorkspace(root, "mock", Mock())
    workspace.apply_additions(_FIELD, _TEST)
    (root / name).write_text("foreign")
    with pytest.raises(RuntimeError):
        workspace.apply_additions(_FIELD, _TEST)
    with pytest.raises(RuntimeError):
        workspace.diff()
    assert (root / name).read_text() == "foreign"


def test_confirmed_failure_and_pass(root: Path) -> None:
    guard = Mock()
    workspace = GPWorkspace(root, "mock", guard)
    workspace.apply_additions(_FIELD, _TEST)
    passed = ", ".join(_TARGETS) + ": 3 passed"
    with patch.object(agent_tools, "call_tool", return_value=agent_tools._result(passed)) as call:
        assert workspace.verify() == passed
        call.assert_called_once_with(
            "mock", root, True, "run_tests", {"path": _TARGETS}, guard=guard
        )
        call.return_value = agent_tools._result(
            "1 failed, 2 passed\ntests/test_gp_run.py::test_sample", "check_failed", 1
        )
        with pytest.raises(GPTestFailure, match="1 failed"):
            workspace.verify()


@pytest.mark.parametrize(
    "reply",
    [
        {},
        agent_tools._result("1 passed"),
        agent_tools._result(", ".join(_TARGETS) + ": 1 passed"),
        agent_tools._result(", ".join(_TARGETS) + ": 2 passed, 1 skipped"),
        agent_tools._result(error="timeout"),
        agent_tools._result("1 error", "check_failed", 2),
        agent_tools._result("unknown", "check_failed", 1),
    ],
)
def test_unknown_never_returns_for_repair(root: Path, reply: dict[str, object]) -> None:
    workspace = GPWorkspace(root, "mock", Mock())
    workspace.apply_additions(_FIELD, _TEST)
    with patch.object(agent_tools, "call_tool", return_value=reply) as call:
        with pytest.raises(RuntimeError) as error:
            workspace.verify()
        assert not isinstance(error.value, GPTestFailure)
        call.assert_called_once()


def test_after_guard_overrides_result(root: Path) -> None:
    guard = Mock()
    workspace = GPWorkspace(root, "mock", guard)
    workspace.apply_additions(_FIELD, _TEST)
    guard.side_effect = [None, RuntimeError("cancel")]
    passed = agent_tools._result(", ".join(_TARGETS) + ": 3 passed")
    with patch.object(agent_tools, "call_tool", return_value=passed):
        with pytest.raises(RuntimeError, match="cancel"):
            workspace.verify()
